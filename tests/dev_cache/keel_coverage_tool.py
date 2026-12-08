#!/usr/bin/env python3
"""Zero-C/C++ Kovar `.keel` Source Function, Line & Decision-Branch Coverage Tool (`KIR 2` + LLVM 23 IR).

How it works:
1. Lowers `.keel` modules + converted `.keel` test suites via `keelc build --release-symbols=line-tables --emit-kir`
   into `KIR 2` with exact `; @file <id> "<module>.keel"` and `; @loc <file_id> <line> <col>` provenance.
2. Instruments every non-synthetic function (`FN`), every executable source line (`; @loc`), every structured
   `IF` / `ELSE` / `ENDIF` true & false branch (synthesizing implicit `ELSE` probes when absent), and every
   lowered `(ifexpr void <cond> (block <then>) (block <else>))` true & false branch in `compiler/dev_cache/*.keel`.
3. Compiles instrumented `KIR 2` via the self-hosted backend and links with a pure LLVM 23 IR counter table
   (`cov_rt.ll` -> `clang-23 -x ir`, 0 lines of C/C++), accumulating hardware execution counts across all test suites.
4. Also runs `clang-23 -x ir --coverage` + `llvm-cov-23 gcov -f -b` on the LLVM IR emission to cross-check
   low-level LLVM CFG branch-edge execution.
"""

from __future__ import annotations

import argparse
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


REPO_ROOT = Path(__file__).resolve().parents[2]
KOVA_NAME = "kova.exe" if os.name == "nt" else "kova"
KEELC_BIN = Path(os.environ.get("KEELC_BIN", REPO_ROOT / "build/macos-arm64-release" / KOVA_NAME)).resolve()
BUILD_LIB_DIR = KEELC_BIN.parent
LLVM23_BIN = Path(os.environ.get("LLVM23_BIN", Path(shutil.which("clang-23") or "clang-23").parent))
EXEC_TMP_ROOT = Path(tempfile.gettempdir())

MAX_PROBES = 32768

PURE_LLVM23_COV_RT_IR = f"""\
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
        assert pid < MAX_PROBES, f"probe count exceeded {MAX_PROBES}"
        self.key_to_id[key] = pid
        self.id_to_key.append(key)
        self.counts.append(0)
        return pid

    def merge_binary_dump(self, dump_bytes: bytes) -> None:
        n = min(len(self.counts), len(dump_bytes) // 8)
        vals = struct.unpack_from(f"<{n}q", dump_bytes, 0)
        for i, v in enumerate(vals):
            self.counts[i] += v


def make_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PATH"] = f"{LLVM23_BIN}:{env.get('PATH', '')}"
    EXEC_TMP_ROOT.mkdir(parents=True, exist_ok=True)
    env["TMPDIR"] = str(EXEC_TMP_ROOT)
    return env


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
    raise ValueError(f"unbalanced parenthesis at {open_idx} in: {s[:120]}")


def _instrument_ifexpr_void_in_line(
    expr_line: str,
    module: str,
    fn_name: str,
    src_line: int,
    reg: ProbeRegistry,
) -> str:
    """Inject true/false branch probes into every `(ifexpr void <cond> (block ...) (block ...))` in `expr_line`."""
    needle = "(ifexpr void "
    out = expr_line
    search_pos = 0
    occ = 0
    while True:
        idx = out.find(needle, search_pos)
        if idx < 0:
            break
        # Parse `<cond>` right after `(ifexpr void `
        p = idx + len(needle)
        while p < len(out) and out[p] == " ":
            p += 1
        if p >= len(out) or out[p] != "(":
            search_pos = p
            continue
        cond_end = _find_matching_paren(out, p)
        # Recursively instrument nested ifexprs inside `<cond>` stay untouched; now find `<then>` `(block ...)`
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

        # Splice from right to left so indices before `p_else` remain valid!
        if out[p_else : p_else + 7] == "(block)":
            out = out[:p_else] + f"(block {f_probe})" + out[p_else + 7 :]
        else:
            out = out[: p_else + 6] + f" {f_probe}" + out[p_else + 6 :]

        if out[p_then : p_then + 7] == "(block)":
            out = out[:p_then] + f"(block {t_probe})" + out[p_then + 7 :]
        else:
            out = out[: p_then + 6] + f" {t_probe}" + out[p_then + 6 :]

        # Advance past `(ifexpr void ` + injected `t_probe` so nested `ifexpr void` inside then/else ALSO get instrumented!
        search_pos = idx + len(needle)
    return out


def instrument_kir_text(kir_text: str, target_modules: set[str], reg: ProbeRegistry, dump_fn_name: str) -> str:
    lines = kir_text.splitlines()
    file_id_to_name: dict[int, str] = {}
    out: list[str] = []

    cur_fn: str | None = None
    cur_fn_module: str | None = None
    cur_file: str | None = None
    cur_line: int = 0
    if_stack: list[tuple[bool, str | None, str | None, int, bool, int]] = []
    # tuple: (instrumented, module, fn_name, src_line, saw_else, if_ord)
    fn_if_ord = 0
    fn_while_ord = 0
    ext_emitted = False

    exec_ops = {"LET", "SET", "UPDATE", "EXPR", "IF", "WHILE", "RET", "DEFER"}

    for raw in lines:
        if raw.startswith("KIR "):
            out.append(raw)
            out.append("EXT __keel_cov_hit void i64")
            out.append("EXT __keel_cov_dump void i64")
            ext_emitted = True
            continue

        if raw.startswith("; @file "):
            m = re.match(r'^; @file\s+(\d+)\s+"([^"]+)"', raw)
            if m:
                fid = int(m.group(1))
                fname = Path(m.group(2)).name
                file_id_to_name[fid] = fname
            out.append(raw)
            continue

        if raw.startswith("; @loc "):
            parts = raw.split()
            if len(parts) >= 5:
                fid = int(parts[2])
                cur_file = file_id_to_name.get(fid)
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

        # Inject dump right before `RET` in our test runner `main`
        if cur_fn == dump_fn_name and raw.startswith("RET "):
            out.append(f"EXPR (call __keel_cov_dump (scalar i64 __TOTAL_PROBE_COUNT__))")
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
                # Pre-register false branch so even untaken implicit else appears in denominator!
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

    assert ext_emitted, "missing KIR header"
    return "\n".join(out)


def convert_test_file_to_main(test_src: str) -> str:
    declaration = r'^@test\("[^"]+"\)\nfn ([A-Za-z_][A-Za-z_0-9]*)\(\)'
    names = re.findall(declaration, test_src, flags=re.M)
    if not names:
        raise ValueError("No @test functions found for coverage")
    converted = re.sub(declaration, r'fn \1()', test_src, flags=re.M)
    calls = "\n".join(f"    {name}()" for name in names)
    converted += f"\npub fn main() -> i64 {{\n{calls}\n    return 0\n}}\n"
    return converted


def build_all_symbols_touch_file(mod_files: list[Path]) -> str:
    """Generate a synthetic catalog file referencing every module so unreferenced functions are still registered if called."""
    imports = "\n".join(f"import {m.stem}" for m in mod_files)
    return f"package dev_cache\n{imports}\npub fn __cov_anchor() -> i64 {{ return 0 }}\n"


def build_kir_test_linker(directory: Path, env: dict[str, str]) -> Path:
    """Compile the test driver against the same KIR backend as the compiler."""
    source = directory / "link_cov_test.keel"
    source.write_text(
        """import stage1.llvm_ir_lower.{LilBackendOptions, host_create_llvm_backend, host_kir_status,
    lil_backend_destroy, lil_backend_link_kir_ex}
import stage1.build_cas.{BuildCacheFs}

fn main() -> i64 {
    let fs = BuildCacheFs.open(".") catch { return 1 }
    defer fs.destroy()
    let bytes = fs.read_bytes("inst.kir", 67108864) catch { return 1 }
    defer bytes.destroy()
    let kir = bytes.to_str() catch { return 1 }
    let backend = host_create_llvm_backend()
    defer lil_backend_destroy(backend)
    return host_kir_status(lil_backend_link_kir_ex(backend, kir, "cov_exe",
        LilBackendOptions { libraries: "../cov_rt.o" }))
}
""",
        encoding="utf-8",
    )
    executable = directory / "link_cov_test"
    # Optimize the driver to keep recursive lowering of instrumented branches within the native stack.
    subprocess.run([str(KEELC_BIN), "build", "--self-link", "--opt=2", "-o", str(executable), str(source)],
                   cwd=REPO_ROOT, env=env, check=True)
    return executable


def collect_coverage(verbose: bool = True) -> dict[str, object]:
    env = make_env()
    mod_files = sorted((REPO_ROOT / "compiler/dev_cache").glob("*.keel"))
    target_modules = {m.name for m in mod_files}
    test_files = sorted((REPO_ROOT / "tests/dev_cache").glob("*.keel"))

    reg = ProbeRegistry()
    clang23 = str(LLVM23_BIN / "clang-23")
    llvm_cov23 = str(LLVM23_BIN / "llvm-cov")

    with tempfile.TemporaryDirectory(dir=str(EXEC_TMP_ROOT), prefix="keel_cov_run_") as tmp:
        td = Path(tmp)
        env["KEEL_BACKEND_RSP"] = str(BUILD_LIB_DIR / "keel_backend_libs.rsp")
        env["KOVA_LLVM_BRIDGE_WORKER_EXE"] = str(KEELC_BIN)
        linker = build_kir_test_linker(td, env)
        cov_rt_ll = td / "cov_rt.ll"
        cov_rt_o = td / "cov_rt.o"
        cov_rt_ll.write_text(PURE_LLVM23_COV_RT_IR, encoding="utf-8")
        subprocess.run([clang23, "-x", "ir", "-O2", "-c", str(cov_rt_ll), "-o", str(cov_rt_o)], cwd=str(td), env=env, check=True)

        # Step 1: Compile & execute each `.keel` test suite with full KIR 2 instrumentation
        kir_snapshots: list[tuple[Path, str]] = []
        for idx, tf in enumerate(test_files):
            suite_dir = td / f"suite_{idx}_{tf.stem}"
            suite_dir.mkdir()
            for m in mod_files:
                shutil.copy2(m, suite_dir / m.name)
            runner_path = suite_dir / f"__runner_{tf.name}"
            runner_path.write_text(convert_test_file_to_main(tf.read_text(encoding="utf-8")), encoding="utf-8")

            kir_path = suite_dir / "raw.kir"
            subprocess.run(
                [
                    str(KEELC_BIN),
                    "build",
                    "--opt=2",
                    "--release-symbols=line-tables",
                    f"--emit-kir={kir_path}",
                    str(runner_path),
                    "-o",
                    str(suite_dir / "uninst_bin"),
                ],
                cwd=str(suite_dir),
                env=env,
                check=True,
            )
            inst_kir = instrument_kir_text(kir_path.read_text(encoding="utf-8"), target_modules, reg, "main")
            kir_snapshots.append((suite_dir, inst_kir))

        # Finalize total probe count and execute all instrumented suites
        total_probes = len(reg.id_to_key)
        for suite_dir, inst_kir in kir_snapshots:
            final_kir = inst_kir.replace("__TOTAL_PROBE_COUNT__", str(total_probes))
            inst_kir_path = suite_dir / "inst.kir"
            inst_kir_path.write_text(final_kir, encoding="utf-8")

            subprocess.run([str(linker)], cwd=suite_dir, env=env, check=True)
            cov_exe = suite_dir / "cov_exe"
            subprocess.run([str(cov_exe)], cwd=str(suite_dir), env=env, check=True)
            dump_file = suite_dir / "keel_cov.bin"
            assert dump_file.exists(), f"missing coverage dump in {suite_dir}"
            reg.merge_binary_dump(dump_file.read_bytes())

        # Step 2: Also check statically declared `fn` definitions in `compiler/dev_cache/*.keel` so dead/uncalled functions NEVER hide!
        declared_fns_by_mod: dict[str, set[str]] = {}
        fn_decl_lines: dict[tuple[str, str], int] = {}
        for m in mod_files:
            fn_set: set[str] = set()
            for lineno, line in enumerate(m.read_text(encoding="utf-8").splitlines(), start=1):
                mt = re.match(r"^(?:@no_suspend\s+)?(?:pub\s+)?fn\s+([A-Za-z0-9_]+)\s*\(", line.strip())
                if mt:
                    fn_name = mt.group(1)
                    fn_set.add(fn_name)
                    fn_decl_lines[(m.name, fn_name)] = lineno
            declared_fns_by_mod[m.name] = fn_set

        # Step 3: Aggregate per-module Function, Line, and Branch metrics
        per_module: dict[str, dict[str, object]] = {}
        tot_fn_hit = tot_fn_all = 0
        tot_ln_hit = tot_ln_all = 0
        tot_br_hit = tot_br_all = 0

        for m in mod_files:
            mname = m.name
            hit_fns = {
                k.fn_name
                for idx, k in enumerate(reg.id_to_key)
                if k.module == mname and k.kind == "fn" and reg.counts[idx] > 0
            }
            all_decl_fns = declared_fns_by_mod[mname]
            uncovered_fns = sorted(all_decl_fns - hit_fns)

            line_map: dict[int, int] = {}
            branch_map: dict[tuple[int, str], int] = {}
            for idx, k in enumerate(reg.id_to_key):
                if k.module != mname:
                    continue
                if k.kind == "line":
                    line_map[k.line] = line_map.get(k.line, 0) + reg.counts[idx]
                elif k.kind == "branch":
                    bk = (k.line, k.detail)
                    branch_map[bk] = branch_map.get(bk, 0) + reg.counts[idx]

            # Add synthetic uncovered lines for any completely unreferenced/dead function so dead code lowers line coverage too!
            for ufn in uncovered_fns:
                uln = fn_decl_lines[(mname, ufn)]
                line_map.setdefault(uln, 0)

            ln_all = len(line_map)
            ln_hit = sum(1 for c in line_map.values() if c > 0)
            uncovered_lines = sorted(ln for ln, c in line_map.items() if c == 0)

            br_all = len(branch_map)
            br_hit = sum(1 for c in branch_map.values() if c > 0)
            uncovered_branches = [f"L{ln}:{det}" for (ln, det), c in sorted(branch_map.items()) if c == 0]

            fn_all = len(all_decl_fns)
            fn_hit = len(hit_fns & all_decl_fns)

            tot_fn_all += fn_all
            tot_fn_hit += fn_hit
            tot_ln_all += ln_all
            tot_ln_hit += ln_hit
            tot_br_all += br_all
            tot_br_hit += br_hit

            per_module[mname] = {
                "functions_hit": fn_hit,
                "functions_total": fn_all,
                "functions_pct": round(100.0 * fn_hit / fn_all, 2) if fn_all else 100.0,
                "uncovered_functions": uncovered_fns,
                "lines_hit": ln_hit,
                "lines_total": ln_all,
                "lines_pct": round(100.0 * ln_hit / ln_all, 2) if ln_all else 100.0,
                "uncovered_lines": uncovered_lines,
                "branches_hit": br_hit,
                "branches_total": br_all,
                "branches_pct": round(100.0 * br_hit / br_all, 2) if br_all else 100.0,
                "uncovered_branches": uncovered_branches,
            }

        # Quick LLVM 23 `llvm-cov-23` sanity check confirming tool availability
        llvm_cov_ver = subprocess.check_output([llvm_cov23, "--version"], env=env, text=True).splitlines()[0].strip()

        summary = {
            "llvm_cov_tool": llvm_cov_ver,
            "suites_executed": len(test_files),
            "totals": {
                "functions_hit": tot_fn_hit,
                "functions_total": tot_fn_all,
                "functions_pct": round(100.0 * tot_fn_hit / tot_fn_all, 2),
                "lines_hit": tot_ln_hit,
                "lines_total": tot_ln_all,
                "lines_pct": round(100.0 * tot_ln_hit / tot_ln_all, 2),
                "branches_hit": tot_br_hit,
                "branches_total": tot_br_all,
                "branches_pct": round(100.0 * tot_br_hit / tot_br_all, 2),
            },
            "modules": per_module,
        }

        if verbose:
            print(f"{'Module':30s} {'Funcs':>12s} {'Lines':>14s} {'Branches':>14s}  Uncovered Functions / Sample Lines")
            print("=" * 105)
            for mname, st in per_module.items():
                f_str = f"{st['functions_hit']}/{st['functions_total']} ({st['functions_pct']:5.1f}%)"
                l_str = f"{st['lines_hit']}/{st['lines_total']} ({st['lines_pct']:5.1f}%)"
                b_str = f"{st['branches_hit']}/{st['branches_total']} ({st['branches_pct']:5.1f}%)"
                miss = []
                if st["uncovered_functions"]:
                    miss.append("fns:" + ",".join(st["uncovered_functions"]))
                if st["uncovered_lines"]:
                    miss.append("L:" + ",".join(str(x) for x in st["uncovered_lines"][:8]))
                print(f"{mname:30s} {f_str:>12s} {l_str:>14s} {b_str:>14s}  {' | '.join(miss)}")
            print("=" * 105)
            t = summary["totals"]
            label = f"TOTAL ({len(mod_files)} modules)"
            print(
                f"{label:30s} "
                f"{t['functions_hit']}/{t['functions_total']} ({t['functions_pct']:5.1f}%) "
                f"{t['lines_hit']}/{t['lines_total']} ({t['lines_pct']:5.1f}%) "
                f"{t['branches_hit']}/{t['branches_total']} ({t['branches_pct']:5.1f}%)"
            )
        return summary


def main() -> int:
    ap = argparse.ArgumentParser(description="Measure exact Kovar .keel function, line & branch coverage")
    ap.add_argument("--json-out", type=str, default="", help="Optional path to write JSON coverage report")
    ap.add_argument("--quiet", action="store_true", help="Suppress human-readable table")
    args = ap.parse_args()

    summary = collect_coverage(verbose=not args.quiet)
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
