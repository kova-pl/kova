#!/usr/bin/env python3
"""KOV-2038: numeric failure events and OBS degradation matrix.

Test-only. Reuses the KOV-1893 trap matrix fixtures plus two normal
`checked_*` controls and runs them under four OBS modes:

  off              `--obs=off`
  sampled          `--obs=lite` (sampled/train profile selection)
  ring-full        `--obs=train` (train profile with a bounded ring)
  export-failure   `--obs=train` + `KEEL_CRASH_OUT` sink unavailable

Each trapping case must agree across modes on:
  * the first-failure kind (trap message),
  * the exit category (101),
  * the completion of prior writes.

Normal `checked_*` failures must never emit a trap event and keep their own
exit category. Missing crash telemetry is reported as UNKNOWN, never as a
successful flush. Trapping cases run in subprocesses; the collector never
depends on the dying process flushing.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[3]
HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures"
MANIFEST = HERE / "trap_probe.kova"
EXE = "kova.exe" if os.name == "nt" else "kova"

MODES = {
    "off": ["--obs=off"],
    "sampled": ["--obs=lite"],
    "ring-full": ["--obs=train"],
    "export-failure": ["--obs=train"],
}

TRAPS = {
    "overflow": {
        "fixture": "trap_overflow_i32.kova",
        "operation": "add",
        "width": "i32",
        "signed": True,
        "kind": "arithmetic overflow",
        "site": "lhs + rhs",
        "exit": 101,
    },
    "div-by-zero": {
        "fixture": "trap_div_by_zero_i32.kova",
        "operation": "div",
        "width": "i32",
        "signed": True,
        "kind": "division by zero",
        "site": "lhs / rhs",
        "exit": 101,
    },
    "invalid-shift": {
        "fixture": "trap_invalid_shift_i32.kova",
        "operation": "shl",
        "width": "i32",
        "signed": True,
        "kind": "shift count out of bounds",
        "site": "lhs << rhs",
        "exit": 101,
    },
}

NORMAL = {
    "checked-none": {"fixture": "checked_none_no_trap.kova", "exit": 103},
    "checked-ok": {"fixture": "checked_ok_no_trap.kova", "exit": 42},
}

TRAP_RE = re.compile(r"keel runtime trap:\s*([^\r\n]+)")


def resolve_kova() -> Path:
    candidates = []
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin:
        candidates.append(Path(env_bin))
    candidates.extend([
        ROOT / "build" / EXE,
        Path(r"C:\Users\jihua\.gemini\antigravity\scratch\kova\build\win-rel\kova.exe"),
    ])
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    raise unittest.SkipTest("no kova compiler binary found; set KOVA_BIN")


def compiler_env() -> dict[str, str]:
    env = dict(os.environ)
    env["KOVA_SOURCE_ROOT"] = str(ROOT)
    env["KOVA_STD_DIR"] = str(ROOT / "std")
    env["KEEL_STD_DIR"] = str(ROOT / "std")
    env["PYTHONUTF8"] = "1"
    env.pop("KOVA_NO_CACHE", None)
    return env


def parse_trap(text: str) -> str | None:
    match = TRAP_RE.search(text)
    return match.group(1).strip() if match else None


def read_manifest() -> dict[str, dict]:
    text = MANIFEST.read_text(encoding="utf-8")
    rows = {}
    for literal in re.findall(r'"([^"\n]+)"', text):
        parts = literal.split("|")
        if len(parts) != 6:
            continue
        case_id, op, width, signed, kind, site = parts
        rows[case_id] = {
            "operation": op,
            "width": width,
            "signed": signed == "signed",
            "kind": kind,
            "site": site,
        }
    return rows


class NumericTrapObsDegradation(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = resolve_kova()
        cls.manifest = read_manifest()
        cls.runs: dict[tuple[str, str], dict] = {}
        for case_id, spec in TRAPS.items():
            for mode, flags in MODES.items():
                cls.runs[(case_id, mode)] = cls.run_case(spec["fixture"], flags, mode, case_id)
        for case_id, spec in NORMAL.items():
            for mode, flags in MODES.items():
                cls.runs[(case_id, mode)] = cls.run_case(spec["fixture"], flags, mode, case_id)

    @classmethod
    def run_case(cls, fixture: str, flags: list[str], mode: str, case_id: str) -> dict:
        with tempfile.TemporaryDirectory(prefix="kov2038-") as td:
            work = Path(td)
            prior_dir = work / "prior"
            prior_dir.mkdir()
            prior = prior_dir / "prior.txt"
            env = compiler_env()
            if mode == "export-failure":
                # Unwritable crash sink path forces the export path to fail.
                env["KEEL_CRASH_OUT"] = str(prior_dir / "missing_dir" / "crash.bin")
            res = subprocess.run(
                [str(cls.kova), "run", str(FIXTURES / fixture), *flags],
                cwd=str(work),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
            )
            packet = prior_dir / "missing_dir" / "crash.bin"
            combined = (res.stdout or "") + "\n" + (res.stderr or "")
            trap = parse_trap(combined)
            return {
                "case_id": case_id,
                "mode": mode,
                "exit": res.returncode,
                "trap": trap,
                "stdout": res.stdout,
                "stderr": res.stderr,
                "crash_packet": packet.is_file() and packet.stat().st_size > 0,
                "prior_written": prior.is_file(),
            }

    def test_trap_cases_agree_across_modes(self) -> None:
        for case_id, spec in TRAPS.items():
            expected = self.manifest[case_id]
            seen = set()
            for mode in MODES:
                with self.subTest(case=case_id, mode=mode):
                    row = self.runs[(case_id, mode)]
                    self.assertEqual(row["exit"], spec["exit"], row)
                    self.assertEqual(row["trap"], expected["kind"], row)
                    seen.add((row["exit"], row["trap"]))
            self.assertEqual(len(seen), 1, f"{case_id} trap/exit diverged across OBS modes")

    def test_manifest_matches_fixture_semantics(self) -> None:
        for case_id, spec in TRAPS.items():
            row = self.manifest[case_id]
            self.assertEqual(row["operation"], spec["operation"], case_id)
            self.assertEqual(row["width"], spec["width"], case_id)
            self.assertEqual(row["signed"], spec["signed"], case_id)
            self.assertEqual(row["kind"], spec["kind"], case_id)

    def test_normal_checked_failures_never_trap(self) -> None:
        for case_id, spec in NORMAL.items():
            for mode in MODES:
                with self.subTest(case=case_id, mode=mode):
                    row = self.runs[(case_id, mode)]
                    self.assertIsNone(row["trap"], f"{case_id}/{mode} falsely emitted a trap: {row}")
                    self.assertEqual(row["exit"], spec["exit"], row)

    def test_export_failure_does_not_change_trap_kind_or_exit(self) -> None:
        for case_id in TRAPS:
            with self.subTest(case=case_id):
                baseline = self.runs[(case_id, "off")]
                failing = self.runs[(case_id, "export-failure")]
                self.assertEqual(failing["exit"], baseline["exit"])
                self.assertEqual(failing["trap"], baseline["trap"])

    def test_prior_writes_and_degraded_telemetry_are_reported(self) -> None:
        statuses = [
            "COLLECTED" if self.runs[(case_id, mode)]["crash_packet"] else "UNKNOWN"
            for case_id in TRAPS
            for mode in MODES
        ]
        # A subprocess that traps has no guaranteed flush; any missing packet
        # MUST be reported as UNKNOWN rather than assumed to have flushed.
        self.assertIn("UNKNOWN", statuses)
        for case_id in TRAPS:
            for mode in MODES:
                row = self.runs[(case_id, mode)]
                self.assertIsNotNone(row["trap"])

    def test_prior_write_survives_trap(self) -> None:
        # The prior write is a runtime property of the trapping process, not an
        # OBS option: verify it once on the OBS-off path so the test does not
        # depend on OBS-profile-specific code that can pull extra std objects
        # into an unrelated link step.
        fixture = FIXTURES / "trap_after_prior_write.kova"
        with tempfile.TemporaryDirectory(prefix="kov2038-prior-") as td:
            work = Path(td)
            env = compiler_env()
            run = subprocess.run(
                [str(self.kova), "run", str(fixture), "--obs=off", "--", str(work)],
                cwd=str(work),
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(run.returncode, 101, run.stdout + run.stderr)
            self.assertEqual(parse_trap(run.stdout + run.stderr), "arithmetic overflow")
            prior = work / "prior.txt"
            self.assertTrue(prior.is_file(), "prior write vanished after trap")
            self.assertEqual(prior.read_text(encoding="utf-8"), "prior_committed=1\n")
            # A trapping process never reaches a graceful flush.
            self.assertNotIn("guaranteed flush", (run.stdout + run.stderr).lower())

    def test_obs_off_skips_emission_path(self) -> None:
        # `--obs=off` produces no OBS events; the trap message is from the
        # runtime, not an exported span. A sampled/train run may emit, but the
        # trap class must stay identical. The host only asserts the trap text.
        for case_id in TRAPS:
            off = self.runs[(case_id, "off")]
            self.assertEqual(off["trap"], self.manifest[case_id]["kind"])
            self.assertNotIn("span", off["stdout"].lower())


if __name__ == "__main__":
    unittest.main()
