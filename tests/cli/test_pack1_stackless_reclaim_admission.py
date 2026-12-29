"""Milestone B Pack 1 acceptance suite (`KOV-2151..2164`):
- builtin.needs_drop[T]() trivial drop elision
- stackless pressure snapshot, ready-streak maintenance fairness, combined vthread cap
- EpochDomain bounded reclamation & frame-boundary pin awareness
- AdmissionMgr / AdmissionHandle / ProviderRegistration / adaptive fallback / HTTP 503 guard
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA_BIN = Path(
    os.environ.get("KOVA_BIN", ROOT / "build" / ("kova.exe" if os.name == "nt" else "kova"))
).resolve()


def _test_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["KOVA_SOURCE_ROOT"] = str(ROOT)
    env["KEEL_SOURCE_ROOT"] = str(ROOT)
    env["KOVA_STD_DIR"] = str(ROOT / "std")
    env["KEEL_STD_DIR"] = str(ROOT / "std")
    env["KOVA_NO_CACHE"] = "1"
    return env


def _run_kova_test(rel_path: str, *extra_args: str) -> subprocess.CompletedProcess[str]:
    target = ROOT / rel_path
    return subprocess.run(
        [str(KOVA_BIN), "test", *extra_args, str(target)],
        cwd=ROOT,
        env=_test_env(),
        capture_output=True,
        encoding="utf-8",
        timeout=240,
    )


class Pack1StacklessReclaimAdmissionTests(unittest.TestCase):
    def test_kov2151_needs_drop_conformance(self) -> None:
        proc = _run_kova_test("tests/conformance/kov2151_needs_drop_test.kova")
        self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")

    def test_kov2155_ui_frame_boundary_reclaim_mem_sanitized(self) -> None:
        proc = _run_kova_test(
            "tests/conformance/kov2155_ui_frame_boundary_reclaim.kova",
            "--sanitize=mem",
        )
        self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")

    def test_kov2158_stackless_reclaim_admission_mem_sanitized(self) -> None:
        proc = _run_kova_test(
            "tests/conformance/kov2158_stackless_reclaim_admission.kova",
            "--sanitize=mem",
        )
        self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")

    def test_std_units_epoch_and_admission_pass(self) -> None:
        for rel in (
            "tests/std_units/mem/test_epoch_bounded_reclaim.kova",
            "tests/std_units/task/test_admission_adaptive.kova",
        ):
            proc = _run_kova_test(rel)
            self.assertEqual(
                proc.returncode, 0, f"{rel}\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
            )

    def test_pack1_runtime_and_http_admission_contracts(self) -> None:
        stackless_src = (ROOT / "runtime/coro/stackless.kova").read_text(encoding="utf-8")
        self.assertIn("SlPressureSnapshot", stackless_src)
        self.assertIn("kova_sl_pressure_snapshot", stackless_src)

        http_src = (ROOT / "std/http/server.kova").read_text(encoding="utf-8")
        self.assertIn("serve_with_admission", http_src)
        self.assertIn("Retry-After", http_src)
        self.assertIn("AdmissionHandle", http_src)

        admission_src = (ROOT / "std/task/admission.kova").read_text(encoding="utf-8")
        for sym in (
            "pub struct AdmissionHandle",
            "pub struct AdmissionMgr",
            "pub struct LocalPermit",
            "pub struct ProviderRegistration",
            "pub fn register_provider",
            "pub fn snapshot",
        ):
            self.assertIn(sym, admission_src)


if __name__ == "__main__":
    unittest.main()
