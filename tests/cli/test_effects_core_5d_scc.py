#!/usr/bin/env python3
"""End-to-end conformance suite for 5D Core Effects & Whole-Call-Graph SCCs:
- KOV-1854: 5D effect independence, pairwise combinations, and non-silencing relaxation
- KOV-1856: Multi-file mutual recursion & diamond SCC convergence, source-reordering,
            cold vs. incremental cache parity, and clean removal of sole I/O source
- KOV-1855: Purity vs. local mutation, mut-param mutation (ownership-orthogonal),
            global writes, external I/O, and non-implication of @no_alloc / @no_panic / determinism
- KOV-1857: Allocation effects (empty containers, growth, Buf/interp formatting, error payloads,
            capturing closures), first-allocating call-site location, and static @no_alloc vs.
            runtime allocation counters & @budget
- KOV-1858: Suspension effects (direct, transitive wrappers, Mutex/with_lock, lock-held callbacks)
            vs. same-signature non-suspending controls, first suspending path, and honest
            distinction between language suspension and blocking OS/FFI calls
- KOV-1859: @no_panic exact coverage & file:line locations, recoverable Result/? non-trap
            semantics, no certificate bypass, and explicit blind-spot verification
"""

from __future__ import annotations

import itertools
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
COVERAGE_DOC = ROOT / "docs" / "architecture" / "effects-5d-coverage.md"


def find_kova_bin() -> str:
    if len(sys.argv) > 1 and not sys.argv[1].startswith("-") and Path(sys.argv[1]).is_file():
        return str(Path(sys.argv[1]).resolve())
    env_bin = os.environ.get("KOVA_BIN") or os.environ.get("KOVA")
    if env_bin and Path(env_bin).is_file():
        return str(Path(env_bin).resolve())
    exe = "kova.exe" if os.name == "nt" else "kova"
    for rel in (
        f"build/local-dev/{exe}",
        f"build/{exe}",
        f"build/macos-arm64-release/{exe}",
        f"build/linux-x64-release/{exe}",
    ):
        cand = ROOT / rel
        if cand.is_file():
            return str(cand.resolve())
    raise RuntimeError("kova compiler binary not found; set KOVA_BIN or pass compiler path")


KOVA = ""


def base_env(*, cache_dir: Path | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env["KOVA_STD_DIR"] = str(ROOT / "std")
    env["KOVA_SOURCE_ROOT"] = str(ROOT)
    env["PYTHONUTF8"] = "1"
    if cache_dir is None:
        env["KOVA_NO_CACHE"] = "1"
        env["KOVA_FRONTEND_CACHE"] = "0"
    else:
        env["KOVA_NO_CACHE"] = "0"
        env["KOVA_FRONTEND_CACHE"] = "1"
        env["KOVA_CACHE_DIR"] = str(cache_dir)
        env["KOVA_GLOBAL_CACHE_DIR"] = str(cache_dir)
    return env


def run_cmd(
    args: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=str(cwd or ROOT),
        env=env or base_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def extract_diagnostics(res: subprocess.CompletedProcess[str]) -> list[dict]:
    raw = res.stdout.strip()
    if not raw.startswith("{"):
        raise AssertionError(
            f"expected JSON diagnostics on stdout (rc={res.returncode}):\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        )
    data = json.loads(raw)
    if "diagnostics" in data:
        return [d for d in data["diagnostics"] if d.get("severity", "error") == "error"]
    out: list[dict] = []
    for tgt in data.get("targets", []):
        for d in tgt.get("diagnostics", []):
            if d.get("severity", "error") == "error":
                out.append(d)
    return out


def check_json(code: str, name: str = "probe.kova") -> tuple[subprocess.CompletedProcess[str], list[dict]]:
    with tempfile.TemporaryDirectory(prefix="kova_5d_chk_") as tmp:
        src = Path(tmp) / name
        src.write_text(code, encoding="utf-8")
        res = run_cmd([KOVA, "check", str(src), "--format=json"], cwd=Path(tmp))
        return res, extract_diagnostics(res)


def build_and_run(code: str, name: str = "probe_run.kova") -> tuple[subprocess.CompletedProcess[str], subprocess.CompletedProcess[str]]:
    with tempfile.TemporaryDirectory(prefix="kova_5d_run_") as tmp:
        root = Path(tmp)
        src = root / name
        src.write_text(code, encoding="utf-8")
        exe = root / ("prog.exe" if os.name == "nt" else "prog")
        bld = run_cmd([KOVA, "build", str(src), "-o", str(exe)], cwd=root)
        if bld.returncode != 0:
            return bld, bld
        exe_res = run_cmd([str(exe)], cwd=root)
        return bld, exe_res


def line_of(code: str, needle: str) -> int:
    for idx, line in enumerate(code.splitlines(), start=1):
        if needle in line:
            return idx
    raise AssertionError(f"needle {needle!r} not found in code")


class TestEffectsCore5dScc(unittest.TestCase):
    # ── [P1 · 23] KOV-1854: 5D Independence & Pairwise Composition ────────────

    def test_kov1854_five_dimensions_individual_positive_and_negative(self) -> None:
        preamble = """package dim5
let mut GLOBAL_STATE: i64 = 0
@pure
@no_alloc
@no_panic
extern "C" fn kova_coro_yield() -> void
@io
fn io_leaf() -> i64 { return 1 }
"""
        # Each tuple: (dim_name, offending_stmt, own_ann, own_code, allowed_other_anns)
        # Note: `@pure = NO_IO ∩ NO_GLOBAL_MUT`, so IO violates both `@no_io` and `@pure`,
        # while `global_write` violates `@pure` but is ALLOWED under `@no_io`.
        dims = [
            (
                "io",
                "let _io = io_leaf()",
                "@no_io",
                "E0238",
                ["@no_alloc", "@no_suspend", "@no_panic"],
            ),
            (
                "global_write",
                "GLOBAL_STATE = GLOBAL_STATE + 1",
                "@pure",
                "E0209",
                ["@no_io", "@no_alloc", "@no_suspend", "@no_panic"],
            ),
            (
                "alloc",
                'let _s = "a" + "b"',
                "@no_alloc",
                "E0219",
                ["@no_io", "@pure", "@no_suspend", "@no_panic"],
            ),
            (
                "suspend",
                "unsafe { kova_coro_yield() }",
                "@no_suspend",
                "E0971",
                ["@no_io", "@pure", "@no_alloc", "@no_panic"],
            ),
            (
                "panic",
                'builtin.panic("boom")',
                "@no_panic",
                "E0239",
                ["@no_io", "@pure", "@no_alloc", "@no_suspend"],
            ),
        ]
        for name, stmt, own_ann, own_code, other_anns in dims:
            with self.subTest(dim=name, mode="positive_other_dims"):
                anns = "\n".join(other_anns)
                code = f"{preamble}\n{anns}\nfn ok_{name}() -> i64 {{\n    {stmt}\n    return 0\n}}\n"
                res, diags = check_json(code)
                self.assertEqual(res.returncode, 0, f"{name} should pass under {other_anns}: {diags}\n{res.stderr}")
                self.assertEqual(diags, [])

            with self.subTest(dim=name, mode="negative_own_dim"):
                code = f"{preamble}\n{own_ann}\nfn bad_{name}() -> i64 {{\n    {stmt}\n    return 0\n}}\n"
                res, diags = check_json(code)
                self.assertEqual(res.returncode, 1, f"{name} should fail under {own_ann}")
                self.assertEqual([d["code"] for d in diags], [own_code], diags)
                self.assertEqual(diags[0]["line"], line_of(code, stmt), diags)

    def test_kov1854_pairwise_combinations_and_relaxation_never_silences_other_dim(self) -> None:
        preamble = """package dim5_pairs
let mut GLOBAL_STATE: i64 = 0
@pure
@no_alloc
@no_panic
extern "C" fn kova_coro_yield() -> void
@io
fn io_leaf() -> i64 { return 1 }
"""
        dims = [
            ("io", "@no_io", "E0238", "let _io = io_leaf()"),
            ("global_write", "@pure", "E0209", "GLOBAL_STATE = GLOBAL_STATE + 1"),
            ("alloc", "@no_alloc", "E0219", 'let _s = "a" + "b"'),
            ("suspend", "@no_suspend", "E0971", "unsafe { kova_coro_yield() }"),
            ("panic", "@no_panic", "E0239", "trap()"),
        ]
        for (n1, ann1, code1, stmt1), (n2, ann2, code2, stmt2) in itertools.combinations(dims, 2):
            with self.subTest(pair=f"{n1}+{n2}"):
                body = f"    {stmt1}\n    {stmt2}\n    return 0"
                # 1. Both annotations present -> both independent diagnostics fire!
                both_code = f"{preamble}\n{ann1}\n{ann2}\nfn both() -> i64 {{\n{body}\n}}\n"
                res_both, diags_both = check_json(both_code)
                self.assertEqual(res_both.returncode, 1, diags_both)
                codes_both = {d["code"] for d in diags_both}
                self.assertIn(code1, codes_both, diags_both)
                self.assertIn(code2, codes_both, diags_both)

                # 2. Relax dim 1 (drop ann1) -> dim 2 MUST still fire!
                relax1_code = f"{preamble}\n{ann2}\nfn keep_{n2}() -> i64 {{\n{body}\n}}\n"
                res_r1, diags_r1 = check_json(relax1_code)
                self.assertEqual(res_r1.returncode, 1, diags_r1)
                self.assertEqual({d["code"] for d in diags_r1}, {code2}, diags_r1)

                # 3. Relax dim 2 (drop ann2) -> dim 1 MUST still fire!
                relax2_code = f"{preamble}\n{ann1}\nfn keep_{n1}() -> i64 {{\n{body}\n}}\n"
                res_r2, diags_r2 = check_json(relax2_code)
                self.assertEqual(res_r2.returncode, 1, diags_r2)
                self.assertEqual({d["code"] for d in diags_r2}, {code1}, diags_r2)

    # ── [P1 · 24] KOV-1856: Recursive Call-Graph SCC Convergence ──────────────

    def test_kov1856_cross_module_scc_diamond_reorder_cold_vs_incremental(self) -> None:
        # Multi-file package with mutual recursion (a <-> b <-> c) AND a diamond
        # (entry -> left_branch -> node_a, entry -> right_branch -> node_b).
        def build_workspace(root: Path, *, with_io: bool, reversed_order: bool) -> None:
            src = root / "src"
            src.mkdir(parents=True, exist_ok=True)
            (root / "mod.kova").write_text(
                'Mod {name: "scc_conv", version: "0.1.0", paths: ["src"]}\n',
                encoding="utf-8",
            )
            io_stmt = '    if n == 1 { println("cycle-io-source") }\n' if with_io else ""
            mod_a = """package scc_conv
pub fn left_branch(n: i64) -> i64 {
    return node_a(n)
}
pub fn node_a(n: i64) -> i64 {
    if n <= 0 { return 0 }
    return node_b(n - 1) + 1
}
"""
            mod_b = f"""package scc_conv
pub fn right_branch(n: i64) -> i64 {{
    return node_b(n)
}}
pub fn node_b(n: i64) -> i64 {{
    if n <= 0 {{ return 0 }}
{io_stmt}    return node_c(n - 1) + 1
}}
"""
            mod_c = """package scc_conv
pub fn node_c(n: i64) -> i64 {
    if n <= 0 { return 0 }
    return node_a(n - 1) + 1
}
"""
            entry_fn = """@no_io
pub fn diamond_entry(n: i64) -> i64 {
    return left_branch(n) + right_branch(n)
}
"""
            main_fn = """fn main() -> i64 {
    return 0
}
"""
            if reversed_order:
                (src / "z_mod_c.kova").write_text(mod_c, encoding="utf-8")
                (src / "y_mod_b.kova").write_text(mod_b, encoding="utf-8")
                (src / "x_mod_a.kova").write_text(mod_a, encoding="utf-8")
                (src / "main.kova").write_text("package scc_conv\n" + main_fn + entry_fn, encoding="utf-8")
            else:
                (src / "a_mod.kova").write_text(mod_a, encoding="utf-8")
                (src / "b_mod.kova").write_text(mod_b, encoding="utf-8")
                (src / "c_mod.kova").write_text(mod_c, encoding="utf-8")
                (src / "main.kova").write_text("package scc_conv\n" + entry_fn + main_fn, encoding="utf-8")

        def inferred_io_map(root: Path, *, cache_dir: Path | None) -> dict[str, bool]:
            out_json = root / "analysis.json"
            res = run_cmd(
                [KOVA, "check", str(root), f"--emit-analysis={out_json}"],
                cwd=root,
                env=base_env(cache_dir=cache_dir),
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            data = json.loads(out_json.read_text(encoding="utf-8"))
            summary: dict[str, bool] = {}
            for fn in data.get("functions", []):
                name = fn.get("name", "")
                if name in {"left_branch", "right_branch", "node_a", "node_b", "node_c"}:
                    effs = set(fn.get("inferred_effects", []))
                    summary[name] = ("io" in effs) or bool(fn.get("may_io", False))
            return summary

        with tempfile.TemporaryDirectory(prefix="kova_scc_cold_ord1_") as t1, \
             tempfile.TemporaryDirectory(prefix="kova_scc_cold_ord2_") as t2, \
             tempfile.TemporaryDirectory(prefix="kova_scc_inc_") as t3:
            r1, r2, r3 = Path(t1), Path(t2), Path(t3)
            cache_dir = r3 / "cache"

            # 1. With sole I/O inside SCC: cold order 1, cold reversed order 2, and incremental build
            build_workspace(r1, with_io=True, reversed_order=False)
            build_workspace(r2, with_io=True, reversed_order=True)
            build_workspace(r3, with_io=True, reversed_order=False)

            res_c1 = run_cmd([KOVA, "check", str(r1), "--format=json"], cwd=r1, env=base_env())
            res_c2 = run_cmd([KOVA, "check", str(r2), "--format=json"], cwd=r2, env=base_env())
            res_inc_dirty = run_cmd([KOVA, "check", str(r3), "--format=json"], cwd=r3, env=base_env(cache_dir=cache_dir))

            for label, res in (("cold_ord1", res_c1), ("cold_ord2", res_c2), ("inc_dirty", res_inc_dirty)):
                self.assertEqual(res.returncode, 1, f"{label}: expected E0238:\n{res.stdout}\n{res.stderr}")
                diags = extract_diagnostics(res)
                self.assertEqual([d["code"] for d in diags], ["E0238"], f"{label}: {diags}")
                msg = diags[0]["message"]
                self.assertIn("diamond_entry -> left_branch -> node_a -> node_b -> println", msg, f"{label}: {msg}")

            # 2. Remove sole I/O source in-place under incremental cache -> must clear stale effect!
            build_workspace(r1, with_io=False, reversed_order=False)
            build_workspace(r2, with_io=False, reversed_order=True)
            build_workspace(r3, with_io=False, reversed_order=False)

            res_clean_c1 = run_cmd([KOVA, "check", str(r1), "--format=json"], cwd=r1, env=base_env())
            res_clean_c2 = run_cmd([KOVA, "check", str(r2), "--format=json"], cwd=r2, env=base_env())
            res_clean_inc = run_cmd([KOVA, "check", str(r3), "--format=json"], cwd=r3, env=base_env(cache_dir=cache_dir))

            for label, res in (("clean_cold1", res_clean_c1), ("clean_cold2", res_clean_c2), ("clean_inc", res_clean_inc)):
                self.assertEqual(res.returncode, 0, f"{label}: stale effect remained!\n{res.stdout}\n{res.stderr}")
                self.assertEqual(extract_diagnostics(res), [], label)

            # 3. Cold order 1, cold reversed order 2, and incremental build produce identical inferred summaries
            map_c1 = inferred_io_map(r1, cache_dir=None)
            map_c2 = inferred_io_map(r2, cache_dir=None)
            map_inc = inferred_io_map(r3, cache_dir=cache_dir)
            self.assertEqual(map_c1, map_c2, (map_c1, map_c2))
            self.assertEqual(map_c1, map_inc, (map_c1, map_inc))
            self.assertTrue(all(v is False for v in map_inc.values()), map_inc)

            # 4. Also verify incremental `kova build` (with populated cache) transitions clean -> dirty -> clean
            out_bin = r3 / ("scc_app.exe" if os.name == "nt" else "scc_app")
            b1 = run_cmd([KOVA, "build", str(r3), "-o", str(out_bin)], cwd=r3, env=base_env(cache_dir=cache_dir))
            self.assertEqual(b1.returncode, 0, b1.stdout + b1.stderr)
            # Re-introduce sole I/O source -> incremental build MUST reject E0238
            build_workspace(r3, with_io=True, reversed_order=False)
            b2 = run_cmd([KOVA, "build", str(r3), "-o", str(out_bin)], cwd=r3, env=base_env(cache_dir=cache_dir))
            self.assertNotEqual(b2.returncode, 0, b2.stdout + b2.stderr)
            self.assertIn("E0238", b2.stdout + b2.stderr)
            # Remove sole I/O source again -> incremental build MUST succeed again (zero sticky effect!)
            build_workspace(r3, with_io=False, reversed_order=False)
            b3 = run_cmd([KOVA, "build", str(r3), "-o", str(out_bin)], cwd=r3, env=base_env(cache_dir=cache_dir))
            self.assertEqual(b3.returncode, 0, b3.stdout + b3.stderr)

        # 5. Cross-package provider SCC -> consumer `@no_io` via incremental cache (dirty -> clean)
        with tempfile.TemporaryDirectory(prefix="kova_scc_xpkg_") as tx:
            root = Path(tx)
            src = root / "src"
            src.mkdir()
            (root / "mod.kova").write_text('Mod {name: "xpkg_scc", version: "0.1.0", paths: ["src"]}\n', encoding="utf-8")
            prov = src / "provider.kova"
            cons = src / "main.kova"
            cons.write_text(
                """package xpkg_scc
import provider.{cycle_entry}
@no_io
pub fn call_provider(n: i64) -> i64 {
    return cycle_entry(n)
}
fn main() -> i64 { return 0 }
""",
                encoding="utf-8",
            )
            prov_dirty = """package provider
pub fn cycle_entry(n: i64) -> i64 {
    if n <= 0 { return 0 }
    return cycle_peer(n - 1) + 1
}
fn cycle_peer(n: i64) -> i64 {
    if n == 1 { println("xpkg-io") }
    return cycle_entry(n - 1)
}
"""
            prov_clean = """package provider
pub fn cycle_entry(n: i64) -> i64 {
    if n <= 0 { return 0 }
    return cycle_peer(n - 1) + 1
}
fn cycle_peer(n: i64) -> i64 {
    if n <= 0 { return 0 }
    return cycle_entry(n - 1)
}
"""
            xcache = root / "cache"
            prov.write_text(prov_dirty, encoding="utf-8")
            r_dirty = run_cmd([KOVA, "check", str(root), "--format=json"], cwd=root, env=base_env(cache_dir=xcache))
            self.assertEqual(r_dirty.returncode, 1, r_dirty.stdout + r_dirty.stderr)
            xdiags = extract_diagnostics(r_dirty)
            self.assertEqual([d["code"] for d in xdiags], ["E0238"], xdiags)
            self.assertIn("call_provider -> cycle_entry", xdiags[0]["message"], xdiags)

            prov.write_text(prov_clean, encoding="utf-8")
            r_clean = run_cmd([KOVA, "check", str(root), "--format=json"], cwd=root, env=base_env(cache_dir=xcache))
            self.assertEqual(r_clean.returncode, 0, r_clean.stdout + r_clean.stderr)
            self.assertEqual(extract_diagnostics(r_clean), [])

    # ── [P1 · 25] KOV-1855: Purity, Global Mutation, and Parameter Mutation ───

    def test_kov1855_four_ways_and_pure_non_implications(self) -> None:
        # 1. Way 1 (local mutation) + Way 2 (mut parameter mutation) + non-implications
        #    (@pure allows heap allocation, panic/assert, and non-I/O pointer address observation).
        positive_code = """package pure_demo
import std.collections.{Vec}

struct Accum { total: i64 }

@pure
fn way1_local_mut(n: i64) -> i64 {
    let mut sum: i64 = 0
    let mut i: i64 = 1
    while i <= n {
        sum = sum + i
        i += 1
    }
    return sum
}

@pure
fn way2_mut_param(mut acc: Accum, n: i64) -> i64 {
    let mut i: i64 = 1
    while i <= n {
        acc.total = acc.total + i
        i += 1
    }
    return acc.total
}

@pure
fn pure_can_allocate(n: i64) -> String {
    let mut v = Vec[i64].new()
    v.push(n)
    return f"sum={v.len()}"
}

@pure
fn pure_can_panic(n: i64) -> i64 {
    assert(n >= 0)
    return n * 2
}

@pure
fn pure_not_determinism_proof(x: i64) -> usize {
    let local_slot: i64 = x
    return unsafe { builtin.addr(builtin.stack_addr(local_slot)) }
}

fn main() -> i64 {
    assert_eq(way1_local_mut(5), 15)
    let mut a = Accum { total: 0 }
    assert_eq(way2_mut_param(mut a, 5), 15)
    assert_eq(a.total, 15)
    let s = pure_can_allocate(42)
    assert_eq(s, "sum=1")
    assert_eq(pure_can_panic(21), 42)
    let _addr = pure_not_determinism_proof(7)
    return 0
}
"""
        bld, exe = build_and_run(positive_code)
        self.assertEqual(bld.returncode, 0, bld.stdout + bld.stderr)
        self.assertEqual(exe.returncode, 0, exe.stdout + exe.stderr)

        # 2. Way 3 (global write) -> rejected by `@pure` (`E0209`), allowed by `@no_io`!
        way3_pure = """package pure_demo
let mut GLOBAL_TOTAL: i64 = 0
@pure
fn way3_global_write(n: i64) -> i64 {
    GLOBAL_TOTAL = GLOBAL_TOTAL + n
    return GLOBAL_TOTAL
}
"""
        res_g, diags_g = check_json(way3_pure)
        self.assertEqual(res_g.returncode, 1, diags_g)
        self.assertEqual([d["code"] for d in diags_g], ["E0209"], diags_g)
        self.assertEqual(diags_g[0]["line"], line_of(way3_pure, "GLOBAL_TOTAL = GLOBAL_TOTAL + n"), diags_g)

        way3_no_io = way3_pure.replace("@pure", "@no_io")
        res_g_ok, diags_g_ok = check_json(way3_no_io)
        self.assertEqual(res_g_ok.returncode, 0, diags_g_ok)

        # 3. Way 4 (external I/O) -> rejected by `@pure` (`E0209`) AND `@no_io` (`E0238`)!
        way4_io = """package pure_demo
@pure
@no_io
fn way4_external_io(n: i64) -> i64 {
    println("trace")
    return n
}
"""
        res_io, diags_io = check_json(way4_io)
        self.assertEqual(res_io.returncode, 1, diags_io)
        self.assertEqual({d["code"] for d in diags_io}, {"E0209", "E0238"}, diags_io)
        expected_line = line_of(way4_io, 'println("trace")')
        for dg in diags_io:
            self.assertEqual(dg["line"], expected_line, diags_io)

        # 4. Ownership/mutability of parameters is decided independently of `@pure` (`E0203`, not `E0209`).
        immutable_param_mut = """package pure_demo
struct Accum { total: i64 }
@pure
fn bad_immut_param(acc: Accum) -> i64 {
    acc.total = acc.total + 1
    return acc.total
}
"""
        res_own, diags_own = check_json(immutable_param_mut)
        self.assertEqual(res_own.returncode, 1, diags_own)
        self.assertNotIn("E0209", {d["code"] for d in diags_own}, diags_own)
        self.assertIn("E0203", {d["code"] for d in diags_own}, diags_own)

    # ── [P1 · 26] KOV-1857: Allocation Effects & Implicit Allocation Paths ────

    def test_kov1857_alloc_paths_first_site_and_static_vs_runtime_budget(self) -> None:
        # 1. Empty containers, static error payloads, and non-escaping capturing closures PASS `@no_alloc`
        #    and observe 0 allocations at runtime via `std.mem.audit`.
        ok_code = """package alloc_ok
import std.collections.{Vec}
import std.fmt.{Buf}
import std.mem.audit.{audit_reset, audit_set_enabled, audit_snapshot}

@no_alloc
fn empty_buf_ctor() -> Buf {
    return Buf.new()
}

@no_alloc
fn empty_and_local_closure(k: i64) -> Result[i64, String] {
    let v = Vec[i64].new()
    let add = |x: i64| -> i64 { return x + k }
    if k < 0 { return Err("negative input") }
    return Ok(add(v.len()))
}

fn main() -> i64 {
    audit_set_enabled(true)
    audit_reset()
    let b = empty_buf_ctor()
    let r = empty_and_local_closure(42) catch { -1 }
    let snap = audit_snapshot()
    audit_set_enabled(false)
    assert_eq(b.len(), 0)
    assert_eq(r, 42)
    assert_eq(snap.alloc_count, 0)
    return 0
}
"""
        bld, exe = build_and_run(ok_code)
        self.assertEqual(bld.returncode, 0, bld.stdout + bld.stderr)
        self.assertEqual(exe.returncode, 0, exe.stdout + exe.stderr)

        # 2. Implicit & explicit allocating paths rejected statically with `E0219` at exact first site:
        neg_cases = [
            (
                "vec_push",
                """import std.collections.{Vec}
@no_alloc
fn bad(mut v: Vec[i64]) -> void {
    let n = v.len()
    v.push(n)
}
""",
                "v.push(n)",
                "Vec.push",
            ),
            (
                "string_growth_plus_eq",
                """@no_alloc
fn bad(mut s: String) -> String {
    s += "!"
    return s
}
""",
                's += "!"',
                "string concatenation (+=)",
            ),
            (
                "vec_with_capacity",
                """import std.collections.{Vec}
@no_alloc
fn bad() -> Vec[i64] {
    return Vec[i64].with_capacity(8)
}
""",
                "Vec[i64].with_capacity(8)",
                "Vec.with_capacity",
            ),
            (
                "buf_push_str",
                """import std.fmt.{Buf}
@no_alloc
fn bad(mut b: Buf) -> void {
    b.push_str("hello")
}
""",
                'b.push_str("hello")',
                "Buf.push_str",
            ),
            (
                "buf_finish",
                """import std.fmt.{Buf}
@no_alloc
fn bad(b: Buf) -> String {
    return b.finish()
}
""",
                "b.finish()",
                "Buf.finish",
            ),
            (
                "formatted_err_payload",
                """@no_alloc
fn bad(code: i64) -> Result[i64, String] {
    if code < 0 {
        return Err(f"bad={code}")
    }
    return Ok(code)
}
""",
                'Err(f"bad={code}")',
                "string interpolation",
            ),
            (
                "escaping_capturing_closure",
                """@no_alloc
fn bad(k: i64) -> fn(i64) -> i64 {
    return move |x: i64| -> i64 { return x + k }
}
""",
                "move |x: i64|",
                "escaping closure capture",
            ),
        ]
        for label, code, needle, expect_sub in neg_cases:
            with self.subTest(alloc_case=label):
                res, diags = check_json(code)
                self.assertEqual(res.returncode, 1, f"{label}: expected E0219")
                self.assertEqual([d["code"] for d in diags], ["E0219"], diags)
                self.assertEqual(diags[0]["line"], line_of(code, needle), diags)
                self.assertIn(expect_sub, diags[0]["message"], diags)

        # 3. First potentially allocating call site MUST win over later allocating sites!
        multi_call_then_concat = """import std.collections.{Vec}
@no_alloc
fn bad(mut v: Vec[i64]) -> String {
    let n = v.len()
    v.push(n)
    return "a" + "b"
}
"""
        res_m1, diags_m1 = check_json(multi_call_then_concat)
        self.assertEqual(res_m1.returncode, 1, diags_m1)
        self.assertEqual([d["code"] for d in diags_m1], ["E0219"], diags_m1)
        self.assertEqual(diags_m1[0]["line"], line_of(multi_call_then_concat, "v.push(n)"), diags_m1)
        self.assertIn("Vec.push", diags_m1[0]["message"], diags_m1)

        multi_interp_then_concat = """@no_alloc
fn bad(n: i64) -> String {
    let a = f"x={n}"
    let b = "a" + "b"
    return b
}
"""
        res_m2, diags_m2 = check_json(multi_interp_then_concat)
        self.assertEqual(res_m2.returncode, 1, diags_m2)
        self.assertEqual([d["code"] for d in diags_m2], ["E0219"], diags_m2)
        self.assertEqual(diags_m2[0]["line"], line_of(multi_interp_then_concat, 'f"x={n}"'), diags_m2)
        self.assertIn("string interpolation", diags_m2[0]["message"], diags_m2)

        # 4. Zero-alloc runtime run NEVER satisfies static `@no_alloc`, AND static `@no_alloc`
        #    is cleanly separate from runtime `@budget(max_heap_allocs: N)`!
        runtime_zero_but_not_static = """package alloc_vs_budget
import std.collections.{Vec}
import std.mem.audit.{audit_reset, audit_set_enabled, audit_snapshot}

fn maybe_push(mut v: Vec[i64], do_push: bool) -> void {
    if do_push { v.push(99) }
}

@budget(max_heap_allocs: 2)
fn budgeted_concat(flag: bool) -> String {
    if flag { return "a" + "b" }
    return "ok"
}

fn main() -> i64 {
    let mut v = Vec[i64].with_capacity(8)
    audit_set_enabled(true)
    audit_reset()
    maybe_push(mut v, false)
    v.push(1)
    let _s = budgeted_concat(false)
    let snap = audit_snapshot()
    audit_set_enabled(false)
    assert_eq(snap.alloc_count, 0)
    return 0
}
"""
        bld_rt, exe_rt = build_and_run(runtime_zero_but_not_static)
        self.assertEqual(bld_rt.returncode, 0, bld_rt.stdout + bld_rt.stderr)
        self.assertEqual(exe_rt.returncode, 0, exe_rt.stdout + exe_rt.stderr)

        # Adding `@no_alloc` to `maybe_push` or `budgeted_concat` MUST fail statically (`E0219`),
        # even though the runtime run above recorded 0 allocations!
        static_reject_conditional = """import std.collections.{Vec}
@no_alloc
fn maybe_push(mut v: Vec[i64], do_push: bool) -> void {
    if do_push {
        v.push(99)
    }
}
"""
        res_cond, diags_cond = check_json(static_reject_conditional)
        self.assertEqual(res_cond.returncode, 1, diags_cond)
        self.assertEqual([d["code"] for d in diags_cond], ["E0219"], diags_cond)
        self.assertEqual(diags_cond[0]["line"], line_of(static_reject_conditional, "v.push(99)"), diags_cond)

        # Runtime `@budget(max_heap_allocs: 2)` traps when a 3rd dynamic allocation occurs at runtime!
        budget_trap_code = """package budget_rt_trap
@budget(max_heap_allocs: 2)
fn dynamic_allocs(n: i64) -> i64 {
    let mut i: i64 = 0
    while i < n {
        let _s = "a" + "b"
        i += 1
    }
    return i
}
fn main() -> i64 {
    let _ = dynamic_allocs(3)
    return 0
}
"""
        bld_bt, exe_bt = build_and_run(budget_trap_code)
        self.assertEqual(bld_bt.returncode, 0, bld_bt.stdout + bld_bt.stderr)
        self.assertNotEqual(exe_bt.returncode, 0, "expected runtime @budget trap on 3rd allocation")

    # ── [P1 · 27] KOV-1858: Suspension Effects & Implicit Waits ───────────────

    def test_kov1858_suspend_chains_lock_callbacks_controls_and_blocking_ffi(self) -> None:
        # 1. Direct suspend, wrapper chain, Mutex.with_lock, and lock-held callback violation:
        #    all rejected with `E0971` pointing to the FIRST suspending path & exact line!
        first_path_code = """package susp_first
fn wait_first() -> i64 { return select { tick_ns(0) => 1 } }
fn wait_second() -> i64 { return select { tick_ns(0) => 2 } }
fn clean_step(x: i64) -> i64 { return x + 1 }

@no_suspend
fn bad_call_before_direct(x: i64) -> i64 {
    let c = clean_step(x)
    let a = wait_first()
    let b = select { tick_ns(0) => 3 }
    return c + a + b
}

@no_suspend
fn bad_two_calls(x: i64) -> i64 {
    let c = clean_step(x)
    let a = wait_first()
    let b = wait_second()
    return c + a + b
}
"""
        res_fp, diags_fp = check_json(first_path_code)
        self.assertEqual(res_fp.returncode, 1, diags_fp)
        self.assertEqual(len(diags_fp), 2, diags_fp)
        by_line = {d["line"]: d for d in diags_fp}
        line_call_before = line_of(first_path_code, "let a = wait_first()")
        self.assertIn(line_call_before, by_line, diags_fp)
        self.assertEqual(by_line[line_call_before]["code"], "E0971")
        self.assertIn("bad_call_before_direct -> wait_first -> select", by_line[line_call_before]["message"])
        # Second function also points to its `wait_first()` line, not `wait_second()`!
        other_diag = next(d for d in diags_fp if d["line"] != line_call_before)
        self.assertEqual(other_diag["code"], "E0971")
        self.assertIn("bad_two_calls -> wait_first -> select", other_diag["message"])

        # 2. Cooperative Mutex.lock / Mutex.with_lock & direct `yield()` inside `@no_suspend` rejected with `E0971`.
        mutex_code = """package susp_mutex
import std.sync.{Mutex}
@no_suspend
fn bad_mutex(m: Mutex[i64]) -> i64 {
    return m.with_lock[i64](|mut v| {
        v = v + 1
        return v
    })
}
@no_suspend
fn bad_mutex_lock(m: Mutex[i64]) -> void {
    let _g = m.lock()
}
@no_suspend
fn bad_yield() -> void {
    yield()
}
"""
        res_mx, diags_mx = check_json(mutex_code)
        self.assertEqual(res_mx.returncode, 1, diags_mx)
        self.assertEqual([d["code"] for d in diags_mx], ["E0971", "E0971", "E0971"], diags_mx)
        self.assertEqual(
            {d["line"] for d in diags_mx},
            {
                line_of(mutex_code, "m.with_lock"),
                line_of(mutex_code, "m.lock()"),
                line_of(mutex_code, "    yield()"),
            },
            diags_mx,
        )

        # 3. Lock-held callback contract vs. non-suspending same-signature control:
        lock_cb_bad = """package susp_lock_cb
fn spin_with_lock(x: i64, cb: @no_suspend fn(i64) -> i64) -> i64 {
    return cb(x)
}
fn runtime_wait(v: i64) -> i64 { return select { tick_ns(0) => v + 1 } }
fn bad_caller() -> i64 {
    return spin_with_lock(1, |v| runtime_wait(v))
}
"""
        res_lcb, diags_lcb = check_json(lock_cb_bad)
        self.assertEqual(res_lcb.returncode, 1, diags_lcb)
        self.assertIn("E0971", {d["code"] for d in diags_lcb}, diags_lcb)

        lock_cb_control = """package susp_lock_ctrl
@no_suspend
fn spin_with_lock(x: i64, cb: @no_suspend fn(i64) -> i64) -> i64 {
    return cb(x)
}
@no_suspend
fn sync_control(v: i64) -> i64 { return v + 1 }
@no_suspend
fn ok_caller() -> i64 {
    return spin_with_lock(41, |v| sync_control(v))
}
fn main() -> i64 {
    assert_eq(ok_caller(), 42)
    return 0
}
"""
        bld_ctrl, exe_ctrl = build_and_run(lock_cb_control)
        self.assertEqual(bld_ctrl.returncode, 0, bld_ctrl.stdout + bld_ctrl.stderr)
        self.assertEqual(exe_ctrl.returncode, 0, exe_ctrl.stdout + exe_ctrl.stderr)

        # 4. Honest boundary: blocking OS/C FFI (`read`, `usleep`) is NOT language-level
        #    cooperative suspension (passes `@no_suspend`), while still rejected by `@no_io` / `@pure`!
        blocking_ffi_ok_ns = """package susp_ffi
extern "C" fn read(fd: i32, buf: *mut u8, n: usize) -> isize
@no_suspend
fn blocking_os_read(p: *mut u8) -> isize {
    return unsafe { read(0, p, 1) }
}
"""
        res_ffi_ns, diags_ffi_ns = check_json(blocking_ffi_ok_ns)
        self.assertEqual(res_ffi_ns.returncode, 0, diags_ffi_ns)

        blocking_ffi_bad_io = blocking_ffi_ok_ns.replace("@no_suspend", "@no_suspend\n@no_io")
        res_ffi_io, diags_ffi_io = check_json(blocking_ffi_bad_io)
        self.assertEqual(res_ffi_io.returncode, 1, diags_ffi_io)
        self.assertEqual([d["code"] for d in diags_ffi_io], ["E0238"], diags_ffi_io)

    # ── [P1 · 28] KOV-1859: Panic Coverage, Locations & Honest Blind Spots ────

    def test_kov1859_panic_coverage_exact_lines_recoverable_and_blind_spots(self) -> None:
        # 1. Every supported `@no_panic` source emits `E0239` with exact file:line location!
        supported_cases = [
            (
                "builtin_panic",
                """@no_panic
fn bad(x: i64) -> i64 {
    let y = x + 1
    if y < 0 {
        builtin.panic("negative")
    }
    return y
}
""",
                'builtin.panic("negative")',
                "builtin.panic",
            ),
            (
                "trap",
                """@no_panic
fn bad(x: i64) -> i64 {
    if x == 0 {
        trap()
    }
    return x
}
""",
                "trap()",
                "trap",
            ),
            (
                "builtin_unreachable",
                """@no_panic
fn bad(x: i64) -> i64 {
    if x < 0 {
        builtin.unreachable()
    }
    return x
}
""",
                "builtin.unreachable()",
                "builtin.unreachable",
            ),
            (
                "vec_index_get",
                """import std.collections.{Vec}
@no_panic
fn bad(v: Vec[i64], i: i64) -> i64 {
    let n = v.len()
    return v.index_get(i) + n
}
""",
                "v.index_get(i)",
                "assert_msg",
            ),
            (
                "manual_option_unwrap_helper",
                """fn unwrap_opt(o: Option[i64]) -> i64 {
    return match o {
        Some(v) => v,
        None => { builtin.panic("unwrap None"); return 0 },
    }
}
@no_panic
fn bad(o: Option[i64]) -> i64 {
    return unwrap_opt(o)
}
""",
                "return unwrap_opt(o)",
                "bad -> unwrap_opt -> builtin.panic",
            ),
            (
                "manual_result_unwrap_helper",
                """fn unwrap_res(r: Result[i64, String]) -> i64 {
    return r catch {
        trap()
        0
    }
}
@no_panic
fn bad(r: Result[i64, String]) -> i64 {
    return unwrap_res(r)
}
""",
                "return unwrap_res(r)",
                "bad -> unwrap_res -> trap",
            ),
            (
                "unknown_ffi",
                """extern "C" fn opaque_foreign(x: i64) -> i64
@no_panic
fn bad(x: i64) -> i64 {
    return unsafe { opaque_foreign(x) }
}
""",
                "opaque_foreign(x)",
                "opaque_foreign",
            ),
            (
                "dishonest_abort_extern",
                """@no_panic
extern "C" fn abort() -> void
@no_panic
fn bad() -> void {
    unsafe { abort() }
}
""",
                "unsafe { abort() }",
                "abort",
            ),
        ]
        for label, code, needle, expect_sub in supported_cases:
            with self.subTest(panic_case=label):
                res, diags = check_json(code)
                self.assertEqual(res.returncode, 1, f"{label}: expected E0239")
                self.assertEqual([d["code"] for d in diags], ["E0239"], diags)
                self.assertTrue(diags[0].get("file", "").endswith(".kova"), diags)
                self.assertEqual(diags[0]["line"], line_of(code, needle), diags)
                self.assertIn(expect_sub, diags[0]["message"], diags)

        # 2. Dishonest `@no_panic` on Kova callee NEVER skips checking (both callee and caller fail!).
        dishonest_kova = """@no_panic
fn certified_liar() -> i64 {
    trap()
    return 0
}
@no_panic
fn caller() -> i64 {
    return certified_liar()
}
"""
        res_liar, diags_liar = check_json(dishonest_kova)
        self.assertEqual(res_liar.returncode, 1, diags_liar)
        self.assertEqual([d["code"] for d in diags_liar], ["E0239", "E0239"], diags_liar)
        self.assertEqual(
            {d["line"] for d in diags_liar},
            {line_of(dishonest_kova, "trap()"), line_of(dishonest_kova, "return certified_liar()")},
            diags_liar,
        )

        # 3. Recoverable `Result`/`?`/`catch`/`Option`/`??`/`Vec.get` are NEVER treated as traps!
        recoverable_ok = """package panic_recoverable
import std.collections.{Vec}

@no_panic
fn parse_pos(x: i64) -> Result[i64, String] {
    if x <= 0 { return Err("non-positive") }
    return Ok(x)
}

@no_panic
fn compute(x: i64, v: Vec[i64]) -> Result[i64, String] {
    let p = parse_pos(x)?
    let fallback = v.get_copy(0) ?? 0
    return Ok(p + fallback)
}

fn main() -> i64 {
    let v = Vec[i64].new()
    let ok = compute(42, v) catch { -1 }
    let err = compute(0, v) catch { -7 }
    assert_eq(ok, 42)
    assert_eq(err, -7)
    return 0
}
"""
        bld_rec, exe_rec = build_and_run(recoverable_ok)
        self.assertEqual(bld_rec.returncode, 0, bld_rec.stdout + bld_rec.stderr)
        self.assertEqual(exe_rec.returncode, 0, exe_rec.stdout + exe_rec.stderr)

        # 4. Honest blind-spot verification: variable div-by-zero (`a / b`, `a % b`) and raw
        #    slice/array indexing (`xs[i]`) are currently unmodeled by `@no_panic` (documented
        #    explicitly in `docs/architecture/effects-5d-coverage.md`!).
        blind_spot_code = """package panic_blind_spots
@no_panic
fn unmodeled_div(a: i64, b: i64) -> i64 {
    return (a / b) + (a % b)
}
@no_panic
fn unmodeled_slice_index(xs: []i64, i: i64) -> i64 {
    return xs[i]
}
"""
        res_bs, diags_bs = check_json(blind_spot_code)
        self.assertEqual(
            res_bs.returncode,
            0,
            f"if div-by-zero / raw slice indexing are now modeled by @no_panic, update coverage table too: {diags_bs}",
        )
        self.assertTrue(COVERAGE_DOC.is_file(), f"missing coverage doc: {COVERAGE_DOC}")
        doc_text = COVERAGE_DOC.read_text(encoding="utf-8")
        self.assertIn("BLIND SPOT", doc_text)
        self.assertIn("Integer division / remainder", doc_text)
        self.assertIn("Raw slice / array indexing", doc_text)
        self.assertIn("Blocking OS/C FFI", doc_text)

    # ── Review Regressions: Cycle Back-Edge, Imported & Extern Suspend First-Site ──

    def test_review_regressions_cycle_backedge_imported_and_extern_suspend(self) -> None:
        # Regression 1a: Benign mutual-recursion back-edge earlier than real violating call
        # must NEVER clobber first violating site or truncate call chain across all 5 dims!
        backedge_cases = [
            (
                "io",
                "@no_io",
                "E0238",
                'fn leaf() -> i64 { println("real-io"); return 1 }',
                "entry -> leaf -> println",
            ),
            (
                "pure",
                "@pure",
                "E0209",
                "let mut G: i64 = 0\nfn leaf() -> i64 { G = G + 1; return G }",
                "entry -> leaf -> mutable global `G`",
            ),
            (
                "alloc",
                "@no_alloc",
                "E0219",
                'fn leaf() -> i64 { let _s = "a" + "b"; return 1 }',
                "entry -> leaf -> string concatenation (+)",
            ),
            (
                "panic",
                "@no_panic",
                "E0239",
                "fn leaf() -> i64 { trap(); return 1 }",
                "entry -> leaf -> trap",
            ),
            (
                "suspend",
                "@no_suspend",
                "E0971",
                "fn leaf() -> i64 { return select { tick_ns(0) => 1 } }",
                "entry -> leaf -> select",
            ),
        ]
        for label, ann, code_id, leaf_decl, expected_chain in backedge_cases:
            with self.subTest(backedge_dim=label):
                src = f"""package backedge_{label}
fn helper_back(n: i64) -> i64 {{
    if n <= 0 {{ return 0 }}
    return entry(n - 1)
}}
{leaf_decl}
{ann}
fn entry(n: i64) -> i64 {{
    let a = helper_back(n)
    let b = leaf()
    return a + b
}}
"""
                res, diags = check_json(src)
                self.assertEqual(res.returncode, 1, f"{label}: {diags}")
                self.assertEqual([d["code"] for d in diags], [code_id], f"{label}: {diags}")
                self.assertEqual(diags[0]["line"], line_of(src, "let b = leaf()"), f"{label}: {diags}")
                self.assertIn(expected_chain, diags[0]["message"], f"{label}: {diags}")

        # Regression 1b: Cycle back-edge in earlier block + real call + later direct violation
        src_mixed = """package backedge_mixed
fn helper_back(n: i64) -> i64 {
    if n <= 0 { return 0 }
    return entry(n - 1)
}
fn io_leaf() -> i64 {
    println("leaf-io")
    return 1
}
@no_io
fn entry(n: i64) -> i64 {
    while n > 100 {
        let _ = helper_back(n - 1)
        break
    }
    let b = io_leaf()
    println("direct-io")
    return b
}
"""
        res_mx, diags_mx = check_json(src_mixed)
        self.assertEqual(res_mx.returncode, 1, diags_mx)
        self.assertEqual([d["code"] for d in diags_mx], ["E0238"], diags_mx)
        self.assertEqual(diags_mx[0]["line"], line_of(src_mixed, "let b = io_leaf()"), diags_mx)
        self.assertIn("entry -> io_leaf -> println", diags_mx[0]["message"], diags_mx)

        # Regression 2: Imported suspending callee before later direct `yield()` MUST report
        # the earlier imported call site (not the later `yield()`!).
        with tempfile.TemporaryDirectory(prefix="kova_imp_susp_first_") as tmp:
            root = Path(tmp)
            src_dir = root / "src"
            src_dir.mkdir()
            (root / "mod.kova").write_text('Mod {name: "imp_susp", version: "0.1.0", paths: ["src"]}\n', encoding="utf-8")
            (src_dir / "prov.kova").write_text(
                """package prov
pub fn ext_wait() -> i64 { return select { tick_ns(0) => 1 } }
""",
                encoding="utf-8",
            )
            main_src = """package imp_susp
import prov.{ext_wait}
@no_suspend
pub fn bad() -> i64 {
    let a = ext_wait()
    yield()
    return a
}
fn main() -> i64 { return 0 }
"""
            (src_dir / "main.kova").write_text(main_src, encoding="utf-8")
            r_imp = run_cmd([KOVA, "check", str(root), "--format=json"], cwd=root, env=base_env())
            self.assertEqual(r_imp.returncode, 1, r_imp.stdout + r_imp.stderr)
            imp_diags = extract_diagnostics(r_imp)
            self.assertEqual([d["code"] for d in imp_diags], ["E0971"], imp_diags)
            self.assertEqual(imp_diags[0]["line"], line_of(main_src, "let a = ext_wait()"), imp_diags)
            self.assertIn("bad -> ext_wait", imp_diags[0]["message"], imp_diags)

        # Regression 3: Suspending `extern "C"` call before later direct `yield()` MUST report
        # the earlier extern call site (not the later `yield()`!).
        ext_susp_src = """package ext_susp_first
@pure
@no_alloc
@no_panic
extern "C" fn kova_coro_yield() -> void
@no_suspend
fn bad() -> void {
    unsafe { kova_coro_yield() }
    yield()
}
"""
        res_ext, diags_ext = check_json(ext_susp_src)
        self.assertEqual(res_ext.returncode, 1, diags_ext)
        self.assertEqual([d["code"] for d in diags_ext], ["E0971"], diags_ext)
        self.assertEqual(diags_ext[0]["line"], line_of(ext_susp_src, "unsafe { kova_coro_yield() }"), diags_ext)
        self.assertIn("bad -> kova_coro_yield", diags_ext[0]["message"], diags_ext)


if __name__ == "__main__":
    KOVA = find_kova_bin()
    unittest.main(argv=[sys.argv[0]])
