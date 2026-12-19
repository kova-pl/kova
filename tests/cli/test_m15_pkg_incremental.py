"""M15 Track 2: Package-level incremental frontend & PIR reuse tests.

Verifies:
- Package-level incremental PIR patching hits on single- and multi-package
  private edits (including line-shifting edits and generic/trait-impl workloads)
- Byte-identical Release outputs vs cold builds (`KEEL_NO_CACHE=1`) and
  preserved noop fastpath after patched builds
- Fail-closed invalidation & diagnostic parity vs `KEEL_NO_CACHE=1` on:
  * public signature & struct layout changes
  * removed trait implementations
  * cross-package inferred effect changes (@pure / @no_alloc / @no_suspend)
  * cross-package borrow-across-suspend violations
  * cross-package callback capability contract changes (@scoped)
  * corrupt, truncated, wrong-version, and checksum-mismatched `.kprf` files
- Preservation of `KEEL_FRONTEND_CACHE=0`, `KEEL_NO_CACHE=1`, `KOVA_KPIR_REPLAY=1`
"""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class PackageIncrementalPirTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.cache = self.root / "global-cache"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("KEEL_", "KOVA_"))}
        if "KEEL_BACKEND_RSP" in os.environ:
            self.env["KEEL_BACKEND_RSP"] = os.environ["KEEL_BACKEND_RSP"]
        self.env.update(
            KEEL_CGU_CACHE="1",
            KEEL_GLOBAL_CACHE_DIR=str(self.cache),
            KEEL_SOURCE_ROOT=str(ROOT),
            KEEL_INSTALLED_ROOT=str(ROOT),
            KEEL_STD_DIR=str(ROOT / "std"),
            KOVA_STD_DIR=str(ROOT / "std"),
            KOVA_CACHE_GC_INTERVAL_SECONDS="disabled",
        )

    def _make_project(self, name: str, files: dict[str, str]) -> Path:
        proj = self.root / name
        src = proj / "src"
        src.mkdir(parents=True, exist_ok=True)
        (proj / "mod.kova").write_text(f'Mod {{ name: "{name}", paths: ["src"] }}\n')
        for rel, text in files.items():
            target = src / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
        return proj

    def _build_json(self, proj: Path, out: Path, *extra_args: str, **env_overrides: str):
        env = dict(self.env)
        env.update(env_overrides)
        res = subprocess.run(
            [KOVA, "build", proj, "--timings", "--format=json", *extra_args, "-o", out],
            cwd=self.root, text=True, capture_output=True, timeout=120, env=env,
        )
        self.assertEqual(res.returncode, 0, f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}")
        timings = json.loads(res.stdout.splitlines()[-1])
        return timings, res.stderr

    def _run_bin(self, binary: Path, expected_rc: int | None = None, expected_stdout: str | None = None):
        res = subprocess.run([binary], cwd=binary.parent, text=True, capture_output=True, timeout=15)
        if expected_rc is not None:
            self.assertEqual(res.returncode, expected_rc, res.stdout + res.stderr)
        if expected_stdout is not None:
            self.assertEqual(res.stdout.strip(), expected_stdout, res.stdout + res.stderr)
        return res

    def _assert_rejected_parity(self, proj: Path, *extra_args: str, expected_code: str | None = None):
        binary = proj / ("rejected.exe" if os.name == "nt" else "rejected")

        def run_diag(extra_env: dict[str, str]):
            binary.unlink(missing_ok=True)
            env = dict(self.env, KEEL_NOOP_FASTPATH="0")
            env.update(extra_env)
            res = subprocess.run(
                [KOVA, "build", proj, "--opt=0", "--format=json", *extra_args, "-o", binary],
                cwd=self.root, text=True, capture_output=True, timeout=120, env=env,
            )
            self.assertEqual(res.returncode, 1, f"expected compile error\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}")
            self.assertFalse(binary.exists())
            parsed = json.loads(res.stdout.splitlines()[0])
            diags = parsed["diagnostics"]
            self.assertTrue(diags, res.stdout)
            return diags

        warm = run_diag({})
        cold = run_diag({"KEEL_NO_CACHE": "1"})
        self.assertEqual(warm, cold)
        if expected_code is not None:
            codes = [d.get("code", "") for d in warm]
            self.assertIn(expected_code, codes, warm)
        return warm

    def test_single_and_multi_package_private_edit_hits_and_byte_parity(self):
        proj = self._make_project("multi_priv", {
            "pkg_a/pkg_a.kova": """package app.pkg_a
fn helper_a() -> i64 { return 10 }
pub fn compute_a(x: i64) -> i64 { return x + helper_a() }
""",
            "pkg_b/pkg_b.kova": """package app.pkg_b
trait Step { fn step(self, x: i64) -> i64 }
fn apply[T: Step](op: T, x: i64) -> i64 { return op.step(x) }
struct Mul { k: i64 }
impl Step for Mul { fn step(self, x: i64) -> i64 { return x * self.k } }
fn helper_b() -> i64 { return 3 }
pub fn compute_b(x: i64) -> i64 {
    let m = Mul { k: 2 }
    return apply(m, x) + helper_b()
}
""",
            "pkg_c/pkg_c.kova": """package app.pkg_c
import pkg_a.{compute_a}
import pkg_b.{compute_b}
pub fn combine(x: i64) -> i64 { return compute_a(x) + compute_b(x) }
""",
            "main.kova": """package app.main
import pkg_c.{combine}
pub fn main() -> i64 { return combine(5) }
""",
        })
        out = proj / "app"
        # 1. Cold Release build
        t_cold, _ = self._build_json(proj, out, "--release")
        self.assertFalse(t_cold.get("noop_fastpath", False))
        self._run_bin(out, expected_rc=28)  # (5+10) + (5*2+3) = 15 + 13 = 28

        # 2. Noop hit right after cold
        t_noop1, _ = self._build_json(proj, out, "--release")
        self.assertTrue(t_noop1.get("noop_fastpath", False), t_noop1)

        # 3. Single-package private edit with line shift in pkg_b
        pkg_b = proj / "src" / "pkg_b" / "pkg_b.kova"
        pkg_b.write_text(pkg_b.read_text().replace("return 3 }", "\n    return 9\n}"))
        t_patch1, _ = self._build_json(proj, out, "--release")
        self.assertFalse(t_patch1.get("noop_fastpath", False))
        self.assertGreater(t_patch1.get("frontend_package_hits", 0), 0, t_patch1)
        self.assertEqual(t_patch1.get("frontend_patch_hits", 0), 1, t_patch1)
        self.assertEqual(t_patch1.get("frontend_invalidations", 0), 0, t_patch1)
        self._run_bin(out, expected_rc=34)  # 15 + (10+9) = 34

        # 4. Noop hit right after patched build
        t_noop2, _ = self._build_json(proj, out, "--release")
        self.assertTrue(t_noop2.get("noop_fastpath", False), t_noop2)

        # 5. Simultaneous two-package private edit (pkg_a + pkg_b)
        pkg_a = proj / "src" / "pkg_a" / "pkg_a.kova"
        pkg_a.write_text(pkg_a.read_text().replace("return 10 }", "return 20 }"))
        pkg_b.write_text(pkg_b.read_text().replace("return 9", "return 4"))
        t_patch2, _ = self._build_json(proj, out, "--release")
        self.assertGreater(t_patch2.get("frontend_package_hits", 0), 0, t_patch2)
        self.assertEqual(t_patch2.get("frontend_patch_hits", 0), 2, t_patch2)
        self.assertEqual(t_patch2.get("frontend_invalidations", 0), 0, t_patch2)
        patched_bytes = out.read_bytes()
        self._run_bin(out, expected_rc=39)  # (5+20) + (10+4) = 25 + 14 = 39

        # 6. Byte-identical Release output vs KEEL_NO_CACHE=1 to the same output path
        self._build_json(proj, out, "--release", KEEL_NO_CACHE="1")
        self.assertEqual(patched_bytes, out.read_bytes(), "patched Release binary differs from cold KEEL_NO_CACHE=1 build")

    def test_workload_c_private_edit_reuses_packages_and_matches_cold(self):
        from scripts.bench_m13_workload import generate, private_edit, expected_output
        proj = self.root / "case_c"
        proj.mkdir()
        leaf = generate(proj, "C", "kova")
        entry = proj / "src" / "main.kova"
        out = proj / "out_c"

        # Cold + private edit in Release
        t_cold, _ = self._build_json(entry, out, "--release")
        out_before = self._run_bin(out, expected_rc=0).stdout.strip()
        self.assertEqual(out_before, str(expected_output("C")))
        private_edit(leaf)
        t_priv, _ = self._build_json(entry, out, "--release")
        self.assertGreaterEqual(t_priv.get("frontend_package_hits", 0), 12, t_priv)
        self.assertEqual(t_priv.get("frontend_patch_hits", 0), 1, t_priv)
        self.assertEqual(t_priv.get("frontend_invalidations", 0), 0, t_priv)
        patched_bytes = out.read_bytes()
        out_after = self._run_bin(out, expected_rc=0).stdout.strip()
        self.assertEqual(out_after, str(expected_output("C") + 2))

        # Byte-identical vs KEEL_NO_CACHE=1
        self._build_json(entry, out, "--release", KEEL_NO_CACHE="1")
        self.assertEqual(patched_bytes, out.read_bytes())

    def test_cross_package_inferred_effect_change_invalidates_unchanged_caller(self):
        """Private edit adding IO into a private helper called by an unannotated pub fn
        must invalidate and fail closed with exact diagnostic parity vs KEEL_NO_CACHE=1."""
        proj = self._make_project("effect_inv", {
            "provider.kova": """package eff.provider
fn internal(x: i64) -> i64 { return x + 1 }
pub fn step(x: i64) -> i64 { return internal(x) }
""",
            "caller.kova": """package eff.caller
import provider.{step}
pub fn run_caller(x: i64) -> i64 { return step(x) }
""",
            "main.kova": """package eff.main
import caller.{run_caller}
pub fn main() -> i64 { return run_caller(41) }
""",
        })
        out = proj / "app"
        self._build_json(proj, out, "--opt=0", KEEL_NOOP_FASTPATH="0")
        self._run_bin(out, expected_rc=42)

        # Private body change ONLY (public signature of `step` unchanged):
        # `internal` now calls a suspending/IO extern -> `E0238` must fail with exact parity!
        (proj / "src" / "provider.kova").write_text("""package eff.provider
extern "C" fn keel_coro_yield()
fn internal(x: i64) -> i64 {
    unsafe { keel_coro_yield() }
    return x + 1
}
pub fn step(x: i64) -> i64 { return internal(x) }
""")
        self._assert_rejected_parity(proj, expected_code="E0238")

    def test_cross_package_borrow_across_suspend_invalidation(self):
        """Private edit introducing suspension into a previously non-suspending `@io` callee
        must reject an unchanged caller holding a slice borrow across the call (E0912)."""
        proj = self._make_project("suspend_borrow_inv", {
            "provider.kova": """package susp.provider
@io
fn inner() -> i64 { return 1 }
@io
pub fn work() -> i64 { return inner() }
""",
            "caller.kova": """package susp.caller
import provider.{work}
@io
pub fn use_slice() -> i64 {
    let values: [3]i64 = [0, 41, 2]
    let view = values[1..3]
    let y = work()
    return view[0] + y
}
""",
            "main.kova": """package susp.main
import caller.{use_slice}
@io
pub fn main() -> i64 { return use_slice() }
""",
        })
        out = proj / "app"
        self._build_json(proj, out, "--opt=0", KEEL_NOOP_FASTPATH="0")
        self._run_bin(out, expected_rc=42)

        # Private body edit introduces suspension into `inner()` -> `work()` now suspends!
        # Public signature of `work()` is 100% unchanged, yet unchanged `caller.kova` MUST fail with E0912!
        (proj / "src" / "provider.kova").write_text("""package susp.provider
extern "C" fn keel_coro_yield()
@io
fn inner() -> i64 {
    unsafe { keel_coro_yield() }
    return 1
}
@io
pub fn work() -> i64 { return inner() }
""")
        self._assert_rejected_parity(proj, expected_code="E0912")

    def test_public_signature_and_struct_layout_invalidation(self):
        proj = self._make_project("abi_inv", {
            "types.kova": """package abi.types
pub struct Pair { pub a: i64, pub b: i64 }
pub fn make_pair(x: i64) -> Pair { return Pair { a: x, b: x + 1 } }
""",
            "main.kova": """package abi.main
import types.{Pair, make_pair}
pub fn main() -> i64 {
    let p: Pair = make_pair(10)
    return p.a + p.b
}
""",
        })
        out = proj / "app"
        self._build_json(proj, out, "--opt=0", KEEL_NOOP_FASTPATH="0")
        self._run_bin(out, expected_rc=21)

        # Layout edit: reorder / add field -> must invalidate & recompile main cleanly
        (proj / "src" / "types.kova").write_text("""package abi.types
pub struct Pair { pub pad: i64, pub b: i64, pub a: i64 }
pub fn make_pair(x: i64) -> Pair { return Pair { pad: 99, b: x + 2, a: x + 3 } }
""")
        t_layout, _ = self._build_json(proj, out, "--opt=0", KEEL_NOOP_FASTPATH="0")
        self.assertEqual(t_layout.get("frontend_patch_hits", 0), 0, t_layout)
        self._run_bin(out, expected_rc=25)

        # Incompatible public signature change -> must fail closed with exact diagnostic parity
        (proj / "src" / "types.kova").write_text("""package abi.types
pub struct Pair { pub pad: i64, pub b: i64, pub a: i64 }
pub fn make_pair(x: i64, y: i64) -> Pair { return Pair { pad: 99, b: y, a: x } }
""")
        self._assert_rejected_parity(proj)

    def test_removed_trait_impl_invalidates_unchanged_caller(self):
        proj = self._make_project("trait_inv", {
            "api.kova": """package tr.api
pub trait Metric { fn score(self) -> i64 }
pub struct Item { pub n: i64 }
impl Metric for Item { fn score(self) -> i64 { return self.n + 5 } }
""",
            "main.kova": """package tr.main
import api.{Metric, Item}
fn measure[T: Metric](v: T) -> i64 { return v.score() }
pub fn main() -> i64 { return measure(Item { n: 7 }) }
""",
        })
        out = proj / "app"
        self._build_json(proj, out, "--opt=0", KEEL_NOOP_FASTPATH="0")
        self._run_bin(out, expected_rc=12)

        # Remove impl Metric for Item -> unchanged main.kova must fail with exact parity
        (proj / "src" / "api.kova").write_text("""package tr.api
pub trait Metric { fn score(self) -> i64 }
pub struct Item { pub n: i64 }
""")
        self._assert_rejected_parity(proj)

    def test_cross_package_scoped_callback_contract_invalidation(self):
        """Removing `@scoped` from an imported callback parameter must invalidate and reject
        an unchanged caller forwarding a `@scoped` callback."""
        proj = self._make_project("scoped_cb_inv", {
            "provider.kova": """package cb.provider
@scoped(action)
@io
pub fn apply(n: i64, action: fn(i64) -> i64) -> i64 { return action(n) }
""",
            "caller.kova": """package cb.caller
import provider.{apply}
@scoped(action)
@io
pub fn twice(action: fn(i64) -> i64) -> i64 {
    let n = apply(40, action)
    return apply(n, action)
}
""",
            "main.kova": """package cb.main
import caller.{twice}
@io
pub fn main() -> i64 { return twice(|x| { return x + 1 }) }
""",
        })
        out = proj / "app"
        self._build_json(proj, out, "--opt=0", KEEL_NOOP_FASTPATH="0")
        self._run_bin(out, expected_rc=42)

        # Remove `@scoped(action)` from provider.apply -> unchanged caller.twice must fail closed!
        (proj / "src" / "provider.kova").write_text("""package cb.provider
@io
pub fn apply(n: i64, action: fn(i64) -> i64) -> i64 { return action(n) }
""")
        self._assert_rejected_parity(proj)

    def test_corrupt_truncated_and_wrong_version_kprf_fails_closed_and_recovers(self):
        proj = self._make_project("corrupt_kprf", {
            "lib.kova": """package corr.lib
fn inner() -> i64 { return 11 }
pub fn value() -> i64 { return inner() }
""",
            "main.kova": """package corr.main
import lib.{value}
pub fn main() -> i64 { return value() }
""",
        })
        out = proj / "app"
        self._build_json(proj, out, "--release", KEEL_NOOP_FASTPATH="0")
        self._run_bin(out, expected_rc=11)
        kprf_files = list(proj.rglob("*.kprf"))
        self.assertEqual(len(kprf_files), 1, f"expected 1 .kprf file, found {kprf_files}")
        kprf = kprf_files[0]
        good_bytes = kprf.read_bytes()

        # Case 1: Truncated .kprf
        kprf.write_bytes(good_bytes[:20])
        t_trunc, _ = self._build_json(proj, out, "--release", KEEL_NOOP_FASTPATH="0")
        self.assertGreaterEqual(t_trunc.get("frontend_invalidations", 0), 1, t_trunc)
        self._run_bin(out, expected_rc=11)

        # Case 2: Wrong version (byte 4..6 in header)
        bad_ver = bytearray(kprf.read_bytes())
        bad_ver[4] = 99
        kprf.write_bytes(bytes(bad_ver))
        t_ver, _ = self._build_json(proj, out, "--release", KEEL_NOOP_FASTPATH="0")
        self.assertGreaterEqual(t_ver.get("frontend_invalidations", 0), 1, t_ver)
        self._run_bin(out, expected_rc=11)

        # Case 3: Flipped byte inside payload (checksum mismatch)
        bad_sum = bytearray(kprf.read_bytes())
        bad_sum[-1] ^= 0xFF
        kprf.write_bytes(bytes(bad_sum))
        t_sum, _ = self._build_json(proj, out, "--release", KEEL_NOOP_FASTPATH="0")
        self.assertGreaterEqual(t_sum.get("frontend_invalidations", 0), 1, t_sum)
        self._run_bin(out, expected_rc=11)

        # Case 4: Cache recovered cleanly — subsequent private edit hits!
        lib = proj / "src" / "lib.kova"
        lib.write_text(lib.read_text().replace("return 11 }", "return 29 }"))
        t_rec, _ = self._build_json(proj, out, "--release", KEEL_NOOP_FASTPATH="0")
        self.assertGreater(t_rec.get("frontend_package_hits", 0), 0, t_rec)
        self.assertEqual(t_rec.get("frontend_patch_hits", 0), 1, t_rec)
        self.assertEqual(t_rec.get("frontend_invalidations", 0), 0, t_rec)
        self._run_bin(out, expected_rc=29)

    def test_env_overrides_frontend_cache_zero_no_cache_and_kpir_replay(self):
        proj = self._make_project("env_flags", {
            "lib.kova": """package flags.lib
fn inner() -> i64 { return 17 }
pub fn value() -> i64 { return inner() }
""",
            "main.kova": """package flags.main
import lib.{value}
pub fn main() -> i64 { return value() }
""",
        })
        out = proj / "app"
        # KEEL_FRONTEND_CACHE=0 should not create or hit .kprf
        t_off, _ = self._build_json(proj, out, "--release", KEEL_NOOP_FASTPATH="0", KEEL_FRONTEND_CACHE="0")
        self.assertEqual(t_off.get("frontend_package_hits", 0), 0, t_off)
        self.assertEqual(t_off.get("frontend_patch_hits", 0), 0, t_off)
        self.assertEqual(list(proj.rglob("*.kprf")), [])
        self._run_bin(out, expected_rc=17)

        # KOVA_KPIR_REPLAY=1 bypasses PIR frontend cache and preserves KPIR replay
        t_rep1, _ = self._build_json(proj, out, "--opt=0", KEEL_NOOP_FASTPATH="0", KOVA_KPIR_REPLAY="1")
        self.assertEqual(list(proj.rglob("*.kprf")), [])
        self._run_bin(out, expected_rc=17)
        t_rep2, _ = self._build_json(proj, out, "--opt=0", KEEL_NOOP_FASTPATH="0", KOVA_KPIR_REPLAY="1")
        self.assertEqual(t_rep2.get("frontend_patch_hits", 0), 0, t_rep2)
        self._run_bin(out, expected_rc=17)


if __name__ == "__main__":
    unittest.main()
