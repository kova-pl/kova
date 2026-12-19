"""Regression tests for corrupt cached BPIR recovery in `kova_query_build`."""

import os
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()


def _clean_env(cache_dir: Path, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("KEEL_", "KOVA_"))}
    env.update(
        KOVA_CACHE_DIR=str(cache_dir),
        KEEL_GLOBAL_CACHE_DIR=str(cache_dir),
        KEEL_SOURCE_ROOT=str(ROOT),
        KEEL_INSTALLED_ROOT=str(ROOT),
        KEEL_STD_DIR=str(ROOT / "std"),
        KOVA_STD_DIR=str(ROOT / "std"),
        KOVA_CACHE_GC_INTERVAL_SECONDS="disabled",
        KOVA_ZERO_KIR="1",
        KOVA_ZERO_KIR_TRACE="1",
    )
    env.update(extra)
    return env


def _parse_trace(stderr: str) -> dict[str, str]:
    for line in stderr.splitlines():
        if line.startswith("[zero-kir] "):
            out: dict[str, str] = {}
            for tok in line[len("[zero-kir] "):].split():
                if "=" in tok:
                    k, v = tok.split("=", 1)
                    out[k] = v
            return out
    return {}


def _assert_valid_cbpir(test_case: unittest.TestCase, blob: bytes) -> None:
    test_case.assertGreaterEqual(len(blob), 64)
    magic, version = struct.unpack_from("<4sH", blob, 0)
    test_case.assertEqual(magic, b"CBPR")
    test_case.assertEqual(version, 1)


class R25BpirRecoveryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="r25-bpir-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.cache = self.root / "cache"
        self.cache.mkdir()

    def _make_multipkg_project(self) -> Path:
        proj = self.root / "multipkg"
        (proj / "src" / "pkg0").mkdir(parents=True)
        (proj / "src" / "pkg1").mkdir(parents=True)

        (proj / "mod.kova").write_text(
            'Mod {\n'
            '    name: "multipkg",\n'
            '    version: "0.1.0",\n'
            '    paths: ["src", "mod.kova"],\n'
            '}\n',
            encoding="utf-8",
        )
        (proj / "src" / "pkg0" / "pkg0.kova").write_text(
            "package bench.pkg0\n"
            "fn priv_secret() -> i64 { let base: i64 = 10; return base }\n"
            "pub fn compute0() -> i64 {\n"
            "    let a: i64 = 10\n"
            "    return a + priv_secret() + extra0_bias()\n"
            "}\n",
            encoding="utf-8",
        )
        (proj / "src" / "pkg0" / "extra.kova").write_text(
            "package bench.pkg0\n"
            "pub fn extra0_bias() -> i64 { return 5 }\n",
            encoding="utf-8",
        )
        (proj / "src" / "pkg1" / "pkg1.kova").write_text(
            "package bench.pkg1\n"
            "pub fn compute1() -> i64 { let k: i64 = 5; return k * 2 + 7 }\n",
            encoding="utf-8",
        )
        (proj / "src" / "main.kova").write_text(
            "package bench.app\n"
            "import pkg0\n"
            "import pkg1\n"
            "fn main() -> i64 {\n"
            "    return compute0() + compute1()\n"
            "}\n",
            encoding="utf-8",
        )
        return proj

    def _find_pkg_bpir(self, pkg_prefix: str) -> tuple[Path, Path]:
        matches = sorted(self.cache.rglob(f"{pkg_prefix}-*.bpir"))
        self.assertEqual(len(matches), 1, f"expected 1 .bpir for {pkg_prefix}, found {matches}")
        bpir_path = matches[0]
        sidecar_path = bpir_path.with_suffix(".exports")
        self.assertTrue(sidecar_path.exists(), f"missing sidecar for {bpir_path}")
        return bpir_path, sidecar_path

    def _run_kova(self, args: list[str], env: dict[str, str], timeout: int = 90) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(KOVA), *args],
            cwd=self.root,
            env=env,
            text=True,
            capture_output=True,
            timeout=timeout,
        )

    def _assert_recovery_cycle(self, prune_value: str) -> None:
        proj = self._make_multipkg_project()
        env = _clean_env(self.cache, KOVA_PRUNE_REACHABLE=prune_value)

        # 1. Cold build populates both .bpir and .exports sidecars for all 3 packages.
        out_cold = self.root / f"app_cold_p{prune_value}"
        cold = self._run_kova(["build", str(proj), "-o", str(out_cold)], env)
        self.assertEqual(cold.returncode, 0, cold.stdout + cold.stderr)
        t_cold = _parse_trace(cold.stderr)
        self.assertEqual(int(t_cold["recomputed"]), 3, cold.stderr)
        self.assertEqual(int(t_cold["green"]), 0, cold.stderr)
        self.assertEqual(subprocess.run([str(out_cold)], capture_output=True, timeout=15).returncode, 42)

        pkg0_bpir, pkg0_sidecar = self._find_pkg_bpir("bench_pkg0")
        orig_bpir = pkg0_bpir.read_bytes()
        orig_sidecar = pkg0_sidecar.read_bytes()
        _assert_valid_cbpir(self, orig_bpir)

        # 2. Truncate dependency .bpir while leaving .exports sidecar untouched.
        # Build to a distinct output path so top-level no-op manifest cannot short-circuit.
        pkg0_bpir.write_bytes(orig_bpir[:16])
        self.assertEqual(pkg0_sidecar.read_bytes(), orig_sidecar)

        out_trunc = self.root / f"app_trunc_p{prune_value}"
        rec_trunc = self._run_kova(["build", str(proj), "-o", str(out_trunc)], env)
        self.assertEqual(rec_trunc.returncode, 0, rec_trunc.stdout + rec_trunc.stderr)
        t_trunc = _parse_trace(rec_trunc.stderr)
        self.assertEqual(int(t_trunc["recomputed"]), 1, rec_trunc.stderr)
        self.assertEqual(int(t_trunc["green"]), 2, rec_trunc.stderr)
        self.assertEqual(subprocess.run([str(out_trunc)], capture_output=True, timeout=15).returncode, 42)

        repaired_after_trunc = pkg0_bpir.read_bytes()
        _assert_valid_cbpir(self, repaired_after_trunc)
        self.assertEqual(len(repaired_after_trunc), len(orig_bpir))

        # 3. Same-length tamper of payload byte (header/alignment stay valid -> hits FNV64 digest check).
        tampered = bytearray(repaired_after_trunc)
        tampered[-1] ^= 0xFF
        tampered_bytes = bytes(tampered)
        self.assertEqual(len(tampered_bytes), len(repaired_after_trunc))
        self.assertNotEqual(tampered_bytes, repaired_after_trunc)
        pkg0_bpir.write_bytes(tampered_bytes)
        self.assertEqual(pkg0_sidecar.read_bytes(), orig_sidecar)

        out_tamper = self.root / f"app_tamper_p{prune_value}"
        rec_tamper = self._run_kova(["build", str(proj), "-o", str(out_tamper)], env)
        self.assertEqual(rec_tamper.returncode, 0, rec_tamper.stdout + rec_tamper.stderr)
        t_tamper = _parse_trace(rec_tamper.stderr)
        self.assertEqual(int(t_tamper["recomputed"]), 1, rec_tamper.stderr)
        self.assertEqual(int(t_tamper["green"]), 2, rec_tamper.stderr)
        self.assertEqual(subprocess.run([str(out_tamper)], capture_output=True, timeout=15).returncode, 42)

        repaired_after_tamper = pkg0_bpir.read_bytes()
        _assert_valid_cbpir(self, repaired_after_tamper)
        self.assertNotEqual(repaired_after_tamper, tampered_bytes)

        # 4. Subsequent normal build (with manifest fastpath disabled and distinct output path)
        # must hydrate all 3 packages GREEN from the repaired cache without recomputing.
        out_warm = self.root / f"app_warm_p{prune_value}"
        warm = self._run_kova(
            ["build", str(proj), "-o", str(out_warm)],
            {**env, "KEEL_NOOP_FASTPATH": "0"},
        )
        self.assertEqual(warm.returncode, 0, warm.stdout + warm.stderr)
        t_warm = _parse_trace(warm.stderr)
        self.assertEqual(int(t_warm["recomputed"]), 0, warm.stderr)
        self.assertEqual(int(t_warm["green"]), 3, warm.stderr)
        self.assertEqual(subprocess.run([str(out_warm)], capture_output=True, timeout=15).returncode, 42)

    def test_prune_disabled_truncation_tamper_and_warm_reuse(self):
        self._assert_recovery_cycle("0")

    def test_prune_enabled_truncation_tamper_and_warm_reuse(self):
        self._assert_recovery_cycle("1")

    def test_pure_check_preserves_lazy_bpir_and_emit_cbpir_recovers(self):
        proj = self._make_multipkg_project()
        env = _clean_env(self.cache, KOVA_PRUNE_REACHABLE="0")

        # 1. Cold build populates .bpir and .exports caches.
        out_cold = self.root / "app_check_cold"
        cold = self._run_kova(["build", str(proj), "-o", str(out_cold)], env)
        self.assertEqual(cold.returncode, 0, cold.stdout + cold.stderr)

        pkg0_bpir, pkg0_sidecar = self._find_pkg_bpir("bench_pkg0")
        app_bpir, app_sidecar = self._find_pkg_bpir("bench_app")
        orig_pkg0 = pkg0_bpir.read_bytes()
        orig_pkg0_sidecar = pkg0_sidecar.read_bytes()
        orig_app = app_bpir.read_bytes()
        orig_app_sidecar = app_sidecar.read_bytes()

        # 2. Tamper bench.pkg0 .bpir while keeping .exports intact.
        # Pure `kova check` does not need artifacts, so lazy_bpir remains true and
        # all packages stay GREEN without eagerly reading or rewriting .bpir.
        tampered_pkg0 = bytearray(orig_pkg0)
        tampered_pkg0[-1] ^= 0xFF
        pkg0_bpir.write_bytes(bytes(tampered_pkg0))
        self.assertEqual(pkg0_sidecar.read_bytes(), orig_pkg0_sidecar)

        pure_chk = self._run_kova(["check", str(proj)], env)
        self.assertEqual(pure_chk.returncode, 0, pure_chk.stdout + pure_chk.stderr)
        t_chk = _parse_trace(pure_chk.stderr)
        self.assertEqual(t_chk.get("cmd"), "check", pure_chk.stderr)
        self.assertEqual(int(t_chk["recomputed"]), 0, pure_chk.stderr)
        self.assertEqual(int(t_chk["green"]), 3, pure_chk.stderr)
        self.assertEqual(pkg0_bpir.read_bytes(), bytes(tampered_pkg0))

        # 3. `kova check --emit-cbpir` needs artifacts (lazy_bpir = false), so it detects
        # the corrupt dependency .bpir, recovers via cold recompile, and emits valid CBPIR.
        cbpir_out1 = self.root / "recovered_dep.cbpir"
        emit1 = self._run_kova(["check", str(proj), "--emit-cbpir", str(cbpir_out1)], env)
        self.assertEqual(emit1.returncode, 0, emit1.stdout + emit1.stderr)
        t_emit1 = _parse_trace(emit1.stderr)
        self.assertEqual(int(t_emit1["recomputed"]), 1, emit1.stderr)
        self.assertEqual(int(t_emit1["green"]), 2, emit1.stderr)
        blob1 = cbpir_out1.read_bytes()
        _assert_valid_cbpir(self, blob1)
        self.assertNotEqual(pkg0_bpir.read_bytes(), bytes(tampered_pkg0))

        # 4. Truncate entry package .bpir (bench.app) while keeping sidecar intact,
        # and verify `kova check --emit-cbpir` recovers and emits byte-identical CBPIR.
        app_bpir.write_bytes(orig_app[:16])
        self.assertEqual(app_sidecar.read_bytes(), orig_app_sidecar)

        cbpir_out2 = self.root / "recovered_entry.cbpir"
        emit2 = self._run_kova(["check", str(proj), "--emit-cbpir", str(cbpir_out2)], env)
        self.assertEqual(emit2.returncode, 0, emit2.stdout + emit2.stderr)
        t_emit2 = _parse_trace(emit2.stderr)
        self.assertEqual(int(t_emit2["recomputed"]), 1, emit2.stderr)
        self.assertEqual(int(t_emit2["green"]), 2, emit2.stderr)
        blob2 = cbpir_out2.read_bytes()
        _assert_valid_cbpir(self, blob2)
        self.assertEqual(blob1, blob2)

        # 5. Subsequent `--emit-cbpir` hits the repaired cache cleanly.
        cbpir_out3 = self.root / "warm.cbpir"
        emit3 = self._run_kova(["check", str(proj), "--emit-cbpir", str(cbpir_out3)], env)
        self.assertEqual(emit3.returncode, 0, emit3.stdout + emit3.stderr)
        t_emit3 = _parse_trace(emit3.stderr)
        self.assertEqual(int(t_emit3["recomputed"]), 0, emit3.stderr)
        self.assertEqual(int(t_emit3["green"]), 3, emit3.stderr)
        self.assertEqual(blob1, cbpir_out3.read_bytes())


if __name__ == "__main__":
    unittest.main()
