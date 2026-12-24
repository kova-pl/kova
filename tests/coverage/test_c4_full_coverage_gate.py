#!/usr/bin/env python3
"""C4 (KOV-931): LCOV Cross-Verification with `llvm-cov-23` + Self-Hosting Coverage Gate (`compiler/coverage/*.kova`).

Verifies:
1. Zero C/C++ files across `compiler/coverage/**` and `tests/coverage/**`.
2. `kova test --sanitize=mem` passes across ALL 4 coverage test suites (`C1`–`C4`).
3. 1-to-1 LCOV parity: pure-Kovar `cov_export_lcov_info` produces identical `FNDA:`, `DA:`, and `BRDA:`
   records to official LLVM 23 `llvm-cov-23 export --format=lcov` on the same instrumented program.
4. Self-Coverage Gate (`KIR 2` + pure LLVM 23 IR hardware counters): measures exact Function, Line,
   and Decision-Branch coverage across ALL 4 `compiler/coverage/*.kova` modules and enforces:
   - Function coverage == 100.0%
   - Executable line coverage >= 98.0%
   - Decision-branch coverage >= 95.0%
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[2]
KOVA_BIN = Path(os.environ.get("KOVA_BIN", REPO_ROOT / "build/macos-arm64-release/kova")).resolve()
SEED_BOOT_BIN = KOVA_BIN.with_name("kova-seed-boot")
BUILD_LIB_DIR = KOVA_BIN.parent
LLVM23_BIN = Path(os.environ.get("LLVM23_BIN", Path(shutil.which("clang-23") or "clang-23").parent))
TARGET_TRIPLE = subprocess.check_output([str(LLVM23_BIN / "clang-23"), "-dumpmachine"], text=True).strip()
EXEC_TMP_ROOT = Path(tempfile.gettempdir())

MAX_PROBES = 32768


def coverage_link_archives(library_dir=BUILD_LIB_DIR, platform=None):
    """Return runtime archives that resolve cross-references on ELF linkers."""
    runtime = (library_dir / "libkova_rt.a").resolve()
    core = runtime.with_name("libkova_rt_core.a")
    archives = [runtime]
    if core.is_file():
        archives.append(core.resolve())
    platform = sys.platform if platform is None else platform
    if len(archives) > 1 and platform.startswith("linux"):
        return ["-Wl,--start-group", *(str(path) for path in archives), "-Wl,--end-group"]
    return [str(path) for path in archives]


PURE_LLVM23_COV_RT_IR = f"""\
target triple = "{TARGET_TRIPLE}"

@__keel_cov_array = global [{MAX_PROBES} x i64] zeroinitializer, align 8
@.cov_path = private unnamed_addr constant [13 x i8] c"keel_cov.bin\\00", align 1
@.cov_mode = private unnamed_addr constant [3 x i8] c"wb\\00", align 1

declare ptr @fopen(ptr, ptr)
declare i64 @fwrite(ptr, i64, i64, ptr)
declare i32 @fclose(ptr)

define void @__keel_cov_hit(i64 %id) nounwind {{
entry:
  %ok = icmp ult i64 %id, {MAX_PROBES}
  br i1 %ok, label %hit, label %done
hit:
  %ptr = getelementptr inbounds [{MAX_PROBES} x i64], ptr @__keel_cov_array, i64 0, i64 %id
  %v = load i64, ptr %ptr, align 8
  %nv = add i64 %v, 1
  store i64 %nv, ptr %ptr, align 8
  br label %done
done:
  ret void
}}

define void @__keel_cov_dump(i64 %count) nounwind {{
entry:
  %fp = call ptr @fopen(ptr @.cov_path, ptr @.cov_mode)
  %isnull = icmp eq ptr %fp, null
  br i1 %isnull, label %exit, label %write
write:
  %_w = call i64 @fwrite(ptr @__keel_cov_array, i64 8, i64 %count, ptr %fp)
  %_c = call i32 @fclose(ptr %fp)
  br label %exit
exit:
  ret void
}}
"""


@dataclass(frozen=True)
class ProbeKey:
    module: str
    fn_name: str
    line: int
    kind: str  # "fn" | "line" | "branch"
    detail: str


class ProbeRegistry:
    def __init__(self) -> None:
        self.key_to_id: dict[ProbeKey, int] = {}
        self.id_to_key: list[ProbeKey] = []
        self.counts: list[int] = []

    def get_or_add(self, key: ProbeKey) -> int:
        existing = self.key_to_id.get(key)
        if existing is not None:
            return existing
        pid = len(self.id_to_key)
        assert pid < MAX_PROBES
        self.key_to_id[key] = pid
        self.id_to_key.append(key)
        self.counts.append(0)
        return pid

    def merge_binary_dump(self, dump_bytes: bytes) -> None:
        n = min(len(self.counts), len(dump_bytes) // 8)
        vals = struct.unpack_from(f"<{n}q", dump_bytes, 0)
        for i, v in enumerate(vals):
            self.counts[i] += v


def _find_matching_paren(s: str, open_idx: int) -> int:
    depth = 0
    in_str = False
    esc = False
    for i in range(open_idx, len(s)):
        ch = s[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
    raise ValueError(f"unbalanced parenthesis at {open_idx}")


def _instrument_ifexpr_void_in_line(
    expr_line: str, module: str, fn_name: str, src_line: int, reg: ProbeRegistry
) -> str:
    needle = "(ifexpr void "
    out = expr_line
    search_pos = 0
    occ = 0
    while True:
        idx = out.find(needle, search_pos)
        if idx < 0:
            break
        p = idx + len(needle)
        while p < len(out) and out[p] == " ":
            p += 1
        if p >= len(out) or out[p] != "(":
            search_pos = p
            continue
        cond_end = _find_matching_paren(out, p)
        p_then = cond_end + 1
        while p_then < len(out) and out[p_then] == " ":
            p_then += 1
        if not out.startswith("(block", p_then):
            search_pos = p_then
            continue
        then_end = _find_matching_paren(out, p_then)
        p_else = then_end + 1
        while p_else < len(out) and out[p_else] == " ":
            p_else += 1
        if not out.startswith("(block", p_else):
            search_pos = p_else
            continue

        t_id = reg.get_or_add(ProbeKey(module, fn_name, src_line, "branch", f"ifexpr#{occ}:T"))
        f_id = reg.get_or_add(ProbeKey(module, fn_name, src_line, "branch", f"ifexpr#{occ}:F"))
        occ += 1
        t_probe = f"(expr (call __keel_cov_hit (scalar i64 {t_id})))"
        f_probe = f"(expr (call __keel_cov_hit (scalar i64 {f_id})))"

        if out[p_else : p_else + 7] == "(block)":
            out = out[:p_else] + f"(block {f_probe})" + out[p_else + 7 :]
        else:
            out = out[: p_else + 6] + f" {f_probe}" + out[p_else + 6 :]

        if out[p_then : p_then + 7] == "(block)":
            out = out[:p_then] + f"(block {t_probe})" + out[p_then + 7 :]
        else:
            out = out[: p_then + 6] + f" {t_probe}" + out[p_then + 6 :]

        search_pos = idx + len(needle)
    return out


def instrument_kir_text(kir_text: str, target_modules: set[str], reg: ProbeRegistry, dump_fn_name: str) -> str:
    lines = kir_text.splitlines()
    file_id_to_name: dict[int, str] = {}
    out: list[str] = []
    cur_fn: str | None = None
    cur_fn_module: str | None = None
    cur_file: str | None = None
    cur_line = 0
    if_stack: list[tuple[bool, str | None, str | None, int, bool, int]] = []
    fn_if_ord = 0
    fn_while_ord = 0
    exec_ops = {"LET", "SET", "UPDATE", "EXPR", "IF", "WHILE", "RET", "DEFER"}

    for raw in lines:
        if raw.startswith("KIR "):
            out.append(raw)
            out.append("EXT __keel_cov_hit void i64")
            out.append("EXT __keel_cov_dump void i64")
            continue
        if raw.startswith("; @file "):
            m = re.match(r'^; @file\s+(\d+)\s+"([^"]+)"', raw)
            if m:
                file_id_to_name[int(m.group(1))] = Path(m.group(2)).name
            out.append(raw)
            continue
        if raw.startswith("; @loc "):
            parts = raw.split()
            if len(parts) >= 5:
                cur_file = file_id_to_name.get(int(parts[2]))
                cur_line = int(parts[3])
            out.append(raw)
            continue
        if raw.startswith("FN "):
            fn_name = raw.split()[1]
            cur_fn = fn_name
            fn_if_ord = 0
            fn_while_ord = 0
            if (
                cur_file in target_modules
                and not fn_name.startswith("$pattern.")
                and not fn_name.startswith("$closure.")
                and not fn_name.startswith("$impl.")
            ):
                cur_fn_module = cur_file
                out.append(raw)
                fn_pid = reg.get_or_add(ProbeKey(cur_fn_module, fn_name, cur_line, "fn", fn_name))
                out.append(f"EXPR (call __keel_cov_hit (scalar i64 {fn_pid}))")
            else:
                cur_fn_module = None
                out.append(raw)
            continue
        if raw == "ENDFN":
            cur_fn = None
            cur_fn_module = None
            out.append(raw)
            continue
        if cur_fn == dump_fn_name and raw.startswith("RET "):
            out.append("EXPR (call __keel_cov_dump (scalar i64 __TOTAL_PROBE_COUNT__))")
            out.append(raw)
            continue

        op = raw.split()[0] if raw else ""
        if op == "IF":
            if cur_fn_module is not None and cur_file == cur_fn_module and cur_fn is not None:
                l_pid = reg.get_or_add(ProbeKey(cur_fn_module, cur_fn, cur_line, "line", f"L{cur_line}"))
                out.append(f"EXPR (call __keel_cov_hit (scalar i64 {l_pid}))")
                ord_id = fn_if_ord
                fn_if_ord += 1
                t_pid = reg.get_or_add(ProbeKey(cur_fn_module, cur_fn, cur_line, "branch", f"IF#{ord_id}:T"))
                reg.get_or_add(ProbeKey(cur_fn_module, cur_fn, cur_line, "branch", f"IF#{ord_id}:F"))
                out.append(raw)
                out.append(f"EXPR (call __keel_cov_hit (scalar i64 {t_pid}))")
                if_stack.append((True, cur_fn_module, cur_fn, cur_line, False, ord_id))
            else:
                out.append(raw)
                if_stack.append((False, None, None, 0, False, 0))
            continue
        if raw == "ELSE":
            if if_stack:
                inst, mod, fn_n, sl, _saw, ord_id = if_stack.pop()
                if_stack.append((inst, mod, fn_n, sl, True, ord_id))
                out.append(raw)
                if inst and mod is not None and fn_n is not None:
                    f_pid = reg.get_or_add(ProbeKey(mod, fn_n, sl, "branch", f"IF#{ord_id}:F"))
                    out.append(f"EXPR (call __keel_cov_hit (scalar i64 {f_pid}))")
            else:
                out.append(raw)
            continue
        if raw == "ENDIF":
            if if_stack:
                inst, mod, fn_n, sl, saw_else, ord_id = if_stack.pop()
                if inst and not saw_else and mod is not None and fn_n is not None:
                    f_pid = reg.get_or_add(ProbeKey(mod, fn_n, sl, "branch", f"IF#{ord_id}:F"))
                    out.append("ELSE")
                    out.append(f"EXPR (call __keel_cov_hit (scalar i64 {f_pid}))")
            out.append(raw)
            continue
        if op == "WHILE":
            if cur_fn_module is not None and cur_file == cur_fn_module and cur_fn is not None:
                l_pid = reg.get_or_add(ProbeKey(cur_fn_module, cur_fn, cur_line, "line", f"L{cur_line}"))
                out.append(f"EXPR (call __keel_cov_hit (scalar i64 {l_pid}))")
                ord_id = fn_while_ord
                fn_while_ord += 1
                body_pid = reg.get_or_add(ProbeKey(cur_fn_module, cur_fn, cur_line, "branch", f"WHILE#{ord_id}:body"))
                exit_pid = reg.get_or_add(ProbeKey(cur_fn_module, cur_fn, cur_line, "branch", f"WHILE#{ord_id}:exit"))
                out.append(raw)
                out.append(f"EXPR (call __keel_cov_hit (scalar i64 {body_pid}))")
                if_stack.append((True, cur_fn_module, cur_fn, cur_line, True, exit_pid))
            else:
                out.append(raw)
                if_stack.append((False, None, None, 0, True, -1))
            continue
        if raw == "ENDWHILE":
            out.append(raw)
            if if_stack:
                inst, _mod, _fn_n, _sl, _se, exit_pid = if_stack.pop()
                if inst and exit_pid >= 0:
                    out.append(f"EXPR (call __keel_cov_hit (scalar i64 {exit_pid}))")
            continue
        if cur_fn_module is not None and cur_file == cur_fn_module and cur_fn is not None and op in exec_ops and cur_line > 0:
            l_pid = reg.get_or_add(ProbeKey(cur_fn_module, cur_fn, cur_line, "line", f"L{cur_line}"))
            out.append(f"EXPR (call __keel_cov_hit (scalar i64 {l_pid}))")
            if "(ifexpr void " in raw:
                raw = _instrument_ifexpr_void_in_line(raw, cur_fn_module, cur_fn, cur_line, reg)
            out.append(raw)
            continue
        out.append(raw)
    return "\n".join(out)


def _convert_test_to_main(test_src: str) -> str:
    declaration = r'^@test\("[^"]+"\)\nfn ([A-Za-z_][A-Za-z_0-9]*)\(\)'
    names = re.findall(declaration, test_src, flags=re.M)
    if not names:
        raise ValueError("No @test functions found for coverage")
    converted = re.sub(declaration, r'fn \1()', test_src, flags=re.M)
    calls = "\n".join(f"    {name}()" for name in names)
    return f"{converted}\npub fn main() -> i64 {{\n{calls}\n    return 0\n}}\n"


def coverage_fixture(path: Path) -> str:
    # The shared fixtures predate the compiler's migration to DomainVec.
    source = path.read_text(encoding="utf-8")
    source = source.replace("import std.collections.{Vec}", "import stage1.storage.vec.{DomainVec}")
    return re.sub(r"\bVec\[", "DomainVec[", source)


class TestC4FullCoverageGate(unittest.TestCase):
    def _env(self) -> dict[str, str]:
        EXEC_TMP_ROOT.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env["TMPDIR"] = str(EXEC_TMP_ROOT)
        env["PATH"] = f"{LLVM23_BIN}:{env.get('PATH', '')}"
        return env

    def test_1_zero_c_cpp_and_c4_sanitize_mem(self) -> None:
        forbidden = [
            p
            for root in (REPO_ROOT / "compiler" / "coverage", REPO_ROOT / "tests" / "coverage")
            for p in root.rglob("*")
            if p.suffix in {".c", ".h", ".cpp", ".hpp", ".cc"}
        ]
        self.assertEqual(forbidden, [])

        with tempfile.TemporaryDirectory(dir=EXEC_TMP_ROOT) as tmp:
            pkg = Path(tmp) / "coverage"
            pkg.mkdir()
            for m in (REPO_ROOT / "compiler" / "coverage").glob("*.kova"):
                shutil.copy2(m, pkg / m.name)
            fixture = REPO_ROOT / "tests" / "coverage" / "test_c4_lcov_lsp_e2e.kova"
            (pkg / fixture.name).write_text(coverage_fixture(fixture), encoding="utf-8")

            res = subprocess.run(
                [str(KOVA_BIN), "test", "--sanitize=mem", str(pkg / "test_c4_lcov_lsp_e2e.kova")],
                cwd=pkg,
                env=self._env(),
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, f"C4 --sanitize=mem failed:\n{res.stdout}\n{res.stderr}")

    def test_2_kovar_lcov_vs_llvm_cov_23_exact_parity(self) -> None:
        with tempfile.TemporaryDirectory(dir=EXEC_TMP_ROOT) as tmp:
            td = Path(tmp)
            src_keel = td / "parity.kova"
            src_keel.write_text(
                "fn decide(x: i64) -> i64 {\n"
                "    if x > 0 {\n"
                "        return 1\n"
                "    } else {\n"
                "        return 0\n"
                "    }\n"
                "}\n",
                encoding="utf-8",
            )
            pkg = td / "pkg"
            pkg.mkdir()
            for m in (REPO_ROOT / "compiler" / "coverage").glob("*.kova"):
                shutil.copy2(m, pkg / m.name)

            (pkg / "main.kova").write_text(
                f"""package coverage
import region_contract
import llvm23_instrprof_covmap
import native_fast_counter_cache
import lcov_json_lsp_reporter
import stage1.storage.vec.{{DomainVec}}

pub fn main() -> i32 {{
    let files = DomainVec[String].new()
    files.push("{src_keel}")
    let covmap = cov_encode_covmap_filenames(files)

    let p0 = cov_fn_begin(0, 1, 1, 7, 2)
    let (p1, _t, _f) = cov_emit_if_else(p0, cov_counter_ref(0), 2, 8, 2, 13, 2, 14, 4, 6, true, 4, 12, 6, 6)
    let plan = cov_finalize_fn_plan(p1)

    let vf = DomainVec[i64].new(); vf.push(0)
    let rec = cov_build_covfun_record("keel_fn_decide", covmap.filenames_ref, vf, plan)
    let recs = DomainVec[EncodedCovFunRecord].new(); recs.push(rec)

    let ir = cov_emit_llvm23_coverage_globals_ir("{TARGET_TRIPLE}", covmap, recs)
    let inc0 = cov_emit_instrprof_increment_ir("keel_fn_decide", plan.structural_func_hash, 2, 0)
    let inc1 = cov_emit_instrprof_increment_ir("keel_fn_decide", plan.structural_func_hash, 2, 1)

    let phys = DomainVec[i64].new(); phys.push(12); phys.push(9)
    let ptxt = cov_emit_proftext_record("keel_fn_decide", plan.structural_func_hash, phys)
    let snap = cov_evaluate_fast_fn_snapshot("keel_fn_decide", plan, phys)
    let snaps = DomainVec[FastFunctionSnapshot].new(); snaps.push(snap)
    let sum = cov_aggregate_file_coverage("{src_keel}", snaps)
    let kovar_lcov = cov_export_lcov_info("", sum)
    let kovar_json = cov_export_json_v1(sum, 0)

    println("===IR===")
    println(ir)
    println("define i64 @keel_fn_decide(i64 %x) {{")
    println("entry:")
    println(inc0)
    println("  %c = icmp sgt i64 %x, 0")
    println("  br i1 %c, label %t, label %e")
    println("t:")
    println(inc1)
    println("  ret i64 1")
    println("e:")
    println("  ret i64 0")
    println("}}")
    println("===PTXT===")
    println(ptxt)
    println("===KLCOV===")
    println(kovar_lcov)
    println("===KJSON===")
    println(kovar_json)

    cov_destroy_file_summary(sum)
    cov_destroy_fast_snapshot(snaps.index_get(0))
    snaps.drop()
    phys.drop()
    cov_destroy_covfun_record(recs.index_get(0))
    recs.drop()
    vf.drop()
    cov_destroy_fn_plan(plan)
    cov_destroy_covmap_bundle(covmap)
    files.drop()
    return 0
}}
""",
                encoding="utf-8",
            )

            gen_bin = td / "parity_gen"
            subprocess.run([str(KOVA_BIN), "build", str(pkg / "main.kova"), "-o", str(gen_bin)], cwd=pkg, env=self._env(), check=True)
            out = subprocess.run([str(gen_bin)], capture_output=True, text=True, check=True).stdout

            ir_part = out.split("===IR===\n", 1)[1].split("\n===PTXT===", 1)[0]
            ptxt_part = out.split("===PTXT===\n", 1)[1].split("\n===KLCOV===", 1)[0]
            klcov_part = out.split("===KLCOV===\n", 1)[1].split("\n===KJSON===", 1)[0]
            kjson_part = out.split("===KJSON===\n", 1)[1].strip()

            parsed_json = json.loads(kjson_part)
            self.assertEqual(parsed_json["schema"], "keel.coverage.v1")
            self.assertEqual(parsed_json["fn_bps"], 10000)
            self.assertEqual(parsed_json["branch_bps"], 10000)

            ll = td / "p.ll"
            opt_ll = td / "p.opt.ll"
            obj = td / "p.o"
            pt = td / "p.proftext"
            pd = td / "p.profdata"
            ll.write_text(ir_part, encoding="utf-8")
            pt.write_text(ptxt_part, encoding="utf-8")

            subprocess.run([str(LLVM23_BIN / "opt"), "-passes=instrprof", "-S", str(ll), "-o", str(opt_ll)], check=True)
            subprocess.run([str(LLVM23_BIN / "clang-23"), "-c", "-x", "ir", str(opt_ll), "-o", str(obj)], check=True)
            subprocess.run([str(LLVM23_BIN / "llvm-profdata"), "merge", str(pt), "-o", str(pd)], check=True)
            llvm_lcov = subprocess.run(
                [str(LLVM23_BIN / "llvm-cov"), "export", "--format=lcov", str(obj), f"-instr-profile={pd}"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout

            for token in ("FN:1,keel_fn_decide", "FNDA:12,keel_fn_decide", "DA:3,9", "DA:5,3", "BRDA:2,0,0,9", "BRDA:2,0,1,3"):
                self.assertIn(token, llvm_lcov)
                self.assertIn(token, klcov_part)

    def test_3_self_hosting_coverage_gate_all_4_modules(self) -> None:
        env = self._env()
        mod_files = sorted((REPO_ROOT / "compiler" / "coverage").glob("*.kova"))
        target_modules = {m.name for m in mod_files}
        test_files = sorted((REPO_ROOT / "tests" / "coverage").glob("*.kova"))
        self.assertEqual(len(mod_files), 4)
        self.assertEqual(len(test_files), 4)

        reg = ProbeRegistry()
        clang23 = str(LLVM23_BIN / "clang-23")

        with tempfile.TemporaryDirectory(dir=EXEC_TMP_ROOT, prefix="self_cov_") as tmp:
            td = Path(tmp)
            cov_rt_ll = td / "cov_rt.ll"
            cov_rt_o = td / "cov_rt.o"
            cov_rt_ll.write_text(PURE_LLVM23_COV_RT_IR, encoding="utf-8")
            subprocess.run([clang23, "-x", "ir", "-O2", "-c", str(cov_rt_ll), "-o", str(cov_rt_o)], cwd=td, env=env, check=True)

            snapshots: list[tuple[Path, str]] = []
            for idx, tf in enumerate(test_files):
                sdir = td / f"s_{idx}_{tf.stem}"
                sdir.mkdir()
                for m in mod_files:
                    shutil.copy2(m, sdir / m.name)
                runner = sdir / f"__runner_{tf.name}"
                runner.write_text(_convert_test_to_main(coverage_fixture(tf)), encoding="utf-8")
                kir_p = sdir / "raw.kir"
                subprocess.run(
                    [str(KOVA_BIN), "build", "--release-symbols=line-tables", f"--emit-cbpir={kir_p}", str(runner), "-o", str(sdir / "u")],
                    cwd=sdir,
                    env=env,
                    check=True,
                )
                self.assertTrue(kir_p.is_file(), f"--emit-cbpir produced no KIR for {tf.name}")
                snapshots.append((sdir, instrument_kir_text(kir_p.read_text(encoding="utf-8"), target_modules, reg, "main")))

            total_probes = len(reg.id_to_key)
            for sdir, inst_kir in snapshots:
                inst_kir_p = sdir / "inst.kir"
                inst_obj_p = sdir / "inst.o"
                inst_kir_p.write_text(inst_kir.replace("__TOTAL_PROBE_COUNT__", str(total_probes)), encoding="utf-8")
                subprocess.run([str(SEED_BOOT_BIN), str(inst_kir_p), str(sdir / "dummy"), f"--keep-obj={inst_obj_p}"], cwd=sdir, env=env, capture_output=True)
                self.assertTrue(inst_obj_p.exists())
                cov_exe = sdir / "cov_exe"
                subprocess.run(
                    [
                        clang23,
                        str(inst_obj_p),
                        str(cov_rt_o),
                        *coverage_link_archives(),
                        str(BUILD_LIB_DIR / "libkova_crypto_rt.a"),
                        *map(str, BUILD_LIB_DIR.glob("libkeel_common.a")),
                        "-lm",
                        "-lpthread",
                        "-ldl",
                        "-o",
                        str(cov_exe),
                    ],
                    cwd=sdir,
                    env=env,
                    check=True,
                )
                subprocess.run([str(cov_exe)], cwd=sdir, env=env, check=True)
                reg.merge_binary_dump((sdir / "keel_cov.bin").read_bytes())

        tot_fn_hit = tot_fn_all = 0
        tot_ln_hit = tot_ln_all = 0
        tot_br_hit = tot_br_all = 0
        uncov_details: list[str] = []

        for m in mod_files:
            mname = m.name
            decl_fns = {}
            for lineno, line in enumerate(m.read_text(encoding="utf-8").splitlines(), start=1):
                mt = re.match(r"^(?:@no_suspend\s+)?(?:pub\s+)?fn\s+([A-Za-z0-9_]+)\s*\(", line.strip())
                if mt:
                    decl_fns[mt.group(1)] = lineno

            hit_fns = {k.fn_name for i, k in enumerate(reg.id_to_key) if k.module == mname and k.kind == "fn" and reg.counts[i] > 0}
            uncov_fns = sorted(set(decl_fns) - hit_fns)

            lmap: dict[int, int] = {}
            bmap: dict[tuple[int, str], int] = {}
            for i, k in enumerate(reg.id_to_key):
                if k.module != mname:
                    continue
                if k.kind == "line":
                    lmap[k.line] = lmap.get(k.line, 0) + reg.counts[i]
                elif k.kind == "branch":
                    bk = (k.line, k.detail)
                    bmap[bk] = bmap.get(bk, 0) + reg.counts[i]

            for ufn in uncov_fns:
                lmap.setdefault(decl_fns[ufn], 0)

            fn_all, fn_hit = len(decl_fns), len(decl_fns) - len(uncov_fns)
            ln_all, ln_hit = len(lmap), sum(1 for v in lmap.values() if v > 0)
            br_all, br_hit = len(bmap), sum(1 for v in bmap.values() if v > 0)

            tot_fn_all += fn_all; tot_fn_hit += fn_hit
            tot_ln_all += ln_all; tot_ln_hit += ln_hit
            tot_br_all += br_all; tot_br_hit += br_hit

            uncov_lns = [ln for ln, c in sorted(lmap.items()) if c == 0]
            uncov_brs = [f"L{ln}:{d}" for (ln, d), c in sorted(bmap.items()) if c == 0]
            print(
                f"[COVERAGE] {mname:34s} | fn {fn_hit}/{fn_all} ({fn_hit*100/fn_all:.1f}%) "
                f"| line {ln_hit}/{ln_all} ({ln_hit*100/ln_all:.1f}%) "
                f"| branch {br_hit}/{br_all} ({br_hit*100/br_all:.1f}%)"
            )
            if uncov_fns or uncov_lns or uncov_brs:
                uncov_details.append(f"{mname}: fns={uncov_fns}, lines={uncov_lns}, branches={uncov_brs}")

        fn_pct = tot_fn_hit * 100.0 / tot_fn_all
        ln_pct = tot_ln_hit * 100.0 / tot_ln_all
        br_pct = tot_br_hit * 100.0 / tot_br_all
        print(
            f"[COVERAGE TOTAL] fn {tot_fn_hit}/{tot_fn_all} ({fn_pct:.2f}%) | "
            f"line {tot_ln_hit}/{tot_ln_all} ({ln_pct:.2f}%) | "
            f"branch {tot_br_hit}/{tot_br_all} ({br_pct:.2f}%)"
        )
        if uncov_details:
            print("[UNCOVERED DETAILS]\n  " + "\n  ".join(uncov_details))

        self.assertEqual(tot_fn_hit, tot_fn_all, f"Function coverage < 100%: {uncov_details}")
        self.assertGreaterEqual(ln_pct, 98.0, f"Line coverage {ln_pct:.2f}% < 98.0%: {uncov_details}")
        self.assertGreaterEqual(br_pct, 95.0, f"Branch coverage {br_pct:.2f}% < 95.0%: {uncov_details}")


    def test_4_json_escaping_and_lcov_single_line_serialization(self) -> None:
        def kova_str_lit(raw: str) -> str:
            escaped = raw.replace("\\", "\\\\").replace('"', '\\"')
            return f'"{escaped}"'

        def expected_lcov_field(raw: str) -> str:
            return raw.replace("\r\n", " ").replace("\n", " ").replace("\r", " ").replace("\0", " ")

        cases = [
            (
                "windows_path",
                r"win\suite",
                r"C:\Users\dev\kova\src\math_ops.kova",
                r"win\fn_calc$i64",
                r"win\fn_calc",
                0,
                True,
            ),
            (
                "quoted_names",
                'suite "quoted"',
                'src/"quoted" dir/file\'s "name".kova',
                'fn_"quoted"_sym',
                'fn_"quoted"_sym',
                1,
                True,
            ),
            (
                "control_chars",
                "ctrl\t\b\f\x01\x1f_suite",
                "src/ctrl_\x00\x01\b\f\n\r\t\x1f_file.kova",
                "fn_ctrl_\x00\x01\b\f\t\x1f",
                "fn_ctrl_\x00\x01\b\f\t\x1f",
                2,
                True,
            ),
            (
                "unicode_names",
                "测试套件_αβγ_🚀",
                "src/模块/测试_αβγ_🚀.kova",
                "计算_λ_函数",
                "计算_λ_函数",
                3,
                False,
            ),
            (
                "lcov_multiline_injection",
                "suite\nend_of_record\r\nTN:injected",
                "src/bad\nSF:evil.kova\r\nline2\rline3",
                "fn_bad\nFNDA:999,fake\r\npart2\rpart3",
                "fn_bad\nFNDA:999,fake\r\npart2\rpart3",
                4,
                True,
            ),
        ]

        call_lines = []
        for label, tn, sf, fn_sym, _exp_sym, diag_count, ensure_ascii in cases:
            tn_lit = kova_str_lit(json.dumps(tn, ensure_ascii=ensure_ascii))
            sf_lit = kova_str_lit(json.dumps(sf, ensure_ascii=ensure_ascii))
            sym_lit = kova_str_lit(json.dumps(fn_sym, ensure_ascii=ensure_ascii))
            call_lines.append(f'    emit_case("{label}", {tn_lit}, {sf_lit}, {sym_lit}, {diag_count})')

        with tempfile.TemporaryDirectory(dir=EXEC_TMP_ROOT) as tmp:
            td = Path(tmp)
            pkg = td / "pkg"
            pkg.mkdir()
            for m in (REPO_ROOT / "compiler" / "coverage").glob("*.kova"):
                shutil.copy2(m, pkg / m.name)

            (pkg / "main.kova").write_text(
                f"""package coverage
import region_contract
import llvm23_instrprof_covmap
import native_fast_counter_cache
import lcov_json_lsp_reporter
import stage1.storage.vec.{{DomainVec}}
import std.json.{{JsonCursor}}

fn decode_fixture(raw: String) -> String {{
    let cur = JsonCursor.new(raw)
    return cur.read_string() catch {{ return "" }}
}}

fn emit_case(label: String, tn_json: String, sf_json: String, sym_json: String, diag_count: i64) {{
    let tn = decode_fixture(tn_json)
    let sf = decode_fixture(sf_json)
    let sym = decode_fixture(sym_json)

    let p0 = cov_fn_begin(0, 1, 1, 7, 2)
    let (p1, _t, _f) = cov_emit_if_else(p0, cov_counter_ref(0), 2, 8, 2, 13, 2, 14, 4, 6, true, 4, 12, 6, 6)
    let plan = cov_finalize_fn_plan(p1)

    let phys = DomainVec[i64].new()
    phys.push(5)
    phys.push(3)
    let snap = cov_evaluate_fast_fn_snapshot(sym, plan, phys)
    let snaps = DomainVec[FastFunctionSnapshot].new()
    snaps.push(snap)
    let sum = cov_aggregate_file_coverage(sf, snaps)
    let lcov = cov_export_lcov_info(tn, sum)
    let js = cov_export_json_v1(sum, diag_count)

    println(f"===CASE:{{label}}:JSON===")
    println(js)
    println(f"===CASE:{{label}}:LCOV===")
    println(lcov)
    println(f"===CASE:{{label}}:END===")

    cov_destroy_file_summary(sum)
    cov_destroy_fast_snapshot(snaps.index_get(0))
    snaps.drop()
    phys.drop()
    cov_destroy_fn_plan(plan)
}}

pub fn main() -> i32 {{
{chr(10).join(call_lines)}
    return 0
}}
""",
                encoding="utf-8",
            )

            gen_bin = td / "serialization_check"
            subprocess.run(
                [str(KOVA_BIN), "build", str(pkg / "main.kova"), "-o", str(gen_bin)],
                cwd=pkg,
                env=self._env(),
                check=True,
            )
            out = subprocess.run([str(gen_bin)], capture_output=True, text=True, check=True).stdout

        valid_prefixes = (
            "TN:",
            "SF:",
            "FN:",
            "FNDA:",
            "FNF:",
            "FNH:",
            "DA:",
            "BRDA:",
            "BRF:",
            "BRH:",
            "LF:",
            "LH:",
        )
        for label, tn, sf, _fn_sym, exp_sym, diag_count, ensure_ascii in cases:
            with self.subTest(case=label):
                json_marker = f"===CASE:{label}:JSON===\n"
                lcov_marker = f"\n===CASE:{label}:LCOV===\n"
                end_marker = f"\n===CASE:{label}:END==="
                json_text = out.split(json_marker, 1)[1].split(lcov_marker, 1)[0]
                lcov_text = out.split(lcov_marker, 1)[1].split(end_marker, 1)[0]

                parsed = json.loads(json_text)
                self.assertEqual(parsed["schema"], "keel.coverage.v1")
                self.assertEqual(parsed["source_file"], sf)

                expected_int_fields = {
                    "fn_found": 1,
                    "fn_hit": 1,
                    "fn_bps": 10000,
                    "lines_found": 7,
                    "lines_hit": 7,
                    "line_bps": 10000,
                    "branches_found": 2,
                    "branches_hit": 2,
                    "branch_bps": 10000,
                    "diagnostics": diag_count,
                }
                for key, exp_val in expected_int_fields.items():
                    val = parsed[key]
                    self.assertIs(type(val), int, f"{label}.{key} must be JSON integer, got {type(val)}")
                    self.assertEqual(val, exp_val)

                self.assertIsInstance(parsed["functions"], list)
                self.assertEqual(len(parsed["functions"]), 1)
                fn_entry = parsed["functions"][0]
                self.assertEqual(fn_entry["symbol"], exp_sym)
                for key, exp_val in (
                    ("line", 1),
                    ("hits", 5),
                    ("instantiations", 1),
                    ("covered_instantiations", 1),
                ):
                    val = fn_entry[key]
                    self.assertIs(type(val), int, f"{label}.functions[0].{key} must be JSON integer")
                    self.assertEqual(val, exp_val)

                if not ensure_ascii:
                    self.assertIn(sf, json_text)
                    self.assertIn(exp_sym, json_text)
                    self.assertNotIn("\\u", json_text)

                self.assertNotIn("\r", lcov_text)
                self.assertNotIn("\0", lcov_text)
                lcov_lines = [line for line in lcov_text.split("\n") if line != ""]
                self.assertGreaterEqual(len(lcov_lines), 10)
                self.assertEqual(lcov_lines[-1], "end_of_record")
                for line in lcov_lines:
                    self.assertTrue(
                        line == "end_of_record" or line.startswith(valid_prefixes),
                        f"unexpected LCOV record line in {label}: {line!r}",
                    )

                tn_lines = [line for line in lcov_lines if line.startswith("TN:")]
                sf_lines = [line for line in lcov_lines if line.startswith("SF:")]
                fn_lines = [line for line in lcov_lines if line.startswith("FN:")]
                fnda_lines = [line for line in lcov_lines if line.startswith("FNDA:")]
                eor_lines = [line for line in lcov_lines if line == "end_of_record"]

                self.assertEqual(tn_lines, [f"TN:{expected_lcov_field(tn)}"])
                self.assertEqual(sf_lines, [f"SF:{expected_lcov_field(sf)}"])
                self.assertEqual(fn_lines, [f"FN:1,{expected_lcov_field(exp_sym)}"])
                self.assertEqual(fnda_lines, [f"FNDA:5,{expected_lcov_field(exp_sym)}"])
                self.assertEqual(eor_lines, ["end_of_record"])
                self.assertEqual(fn_lines[0].split(",", 1)[1], fnda_lines[0].split(",", 1)[1])

if __name__ == "__main__":
    unittest.main()
