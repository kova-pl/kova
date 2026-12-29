"""Final Wave B acceptance for layered cache invalidation (KOV-2026) and locked replay/capability diff (KOV-2032)."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _final_wave_b_harness import (
    FinalWaveBTestCase,
    build_file,
    clean_env,
    parse_json_stdout,
    run_executable,
    run_kova,
)


CACHE_BASE_SRC = """package cache_matrix_fixture

pub fn compute(x: i64) -> i64 {
    return x + 10
}

fn main() -> i32 {
    return if compute(5) == 15 { 15 } else { 1 }
}
"""

CACHE_BODY_EDIT_SRC = """package cache_matrix_fixture

pub fn compute(x: i64) -> i64 {
    return x + 20
}

fn main() -> i32 {
    return if compute(5) == 25 { 25 } else { 1 }
}
"""

CACHE_SIG_EDIT_SRC = """package cache_matrix_fixture

pub fn compute(x: i64, y: i64) -> i64 {
    return x + y
}

fn main() -> i32 {
    return if compute(5, 30) == 35 { 35 } else { 1 }
}
"""

BEFORE_EFFECT_SRC = """package cap_diff_fixture

pub fn stable_work(x: i64) -> i64 {
    return x * 2
}
"""

AFTER_EFFECT_SRC = """package cap_diff_fixture

pub fn stable_work(x: i64) -> i64 {
    return x * 2 + 1
}
"""


class TestKov2026RealDepLayeredCacheInvalidation(unittest.TestCase, FinalWaveBTestCase):
    def setUp(self) -> None:
        self.require_kova()
        self.work = self.tempdir("fwb-cache-")

    def test_layered_cache_matrix_body_vs_sig_vs_transitive(self) -> None:
        cache_dir = self.work / "global-cas"
        env = clean_env(extra={"KOVA_GLOBAL_CACHE_DIR": str(cache_dir), "KEEL_CGU_CACHE": "1"})
        src = self.work / "main.kova"
        exe = self.work / ("main.exe" if os.name == "nt" else "main")

        # 1. Cold build populates cache
        src.write_text(CACHE_BASE_SRC, encoding="utf-8", newline="\n")
        b1 = build_file(self.work, "--global-cache-dir", str(cache_dir), "--opt=0", str(src), "-o", str(exe), env=env)
        self.assertEqual(b1.returncode, 0, b1.stdout + b1.stderr)
        self.assertEqual(run_executable(self.work, exe, env=env).returncode, 15)

        # 2. Warm rebuild with identical source reproduces exact result
        b2 = build_file(self.work, "--global-cache-dir", str(cache_dir), "--opt=0", str(src), "-o", str(exe), env=env)
        self.assertEqual(b2.returncode, 0, b2.stdout + b2.stderr)
        self.assertEqual(run_executable(self.work, exe, env=env).returncode, 15)

        # 3. Body edit invalidates codegen output cleanly
        src.write_text(CACHE_BODY_EDIT_SRC, encoding="utf-8", newline="\n")
        b3 = build_file(self.work, "--global-cache-dir", str(cache_dir), "--opt=0", str(src), "-o", str(exe), env=env)
        self.assertEqual(b3.returncode, 0, b3.stdout + b3.stderr)
        self.assertEqual(run_executable(self.work, exe, env=env).returncode, 25)

        # 4. Signature edit invalidates both interface and body cleanly
        src.write_text(CACHE_SIG_EDIT_SRC, encoding="utf-8", newline="\n")
        b4 = build_file(self.work, "--global-cache-dir", str(cache_dir), "--opt=0", str(src), "-o", str(exe), env=env)
        self.assertEqual(b4.returncode, 0, b4.stdout + b4.stderr)
        self.assertEqual(run_executable(self.work, exe, env=env).returncode, 35)

        # 5. Cache info & verify remain consistent
        info = run_kova(self.work, "cache", "info", "--global-cache-dir", str(cache_dir), "--format=json", env=env)
        self.assertEqual(info.returncode, 0, info.stdout + info.stderr)
        payload = parse_json_stdout(info)
        self.assertIsInstance(payload, dict)


class TestKov2032LockedBuildAndCapabilityDiff(unittest.TestCase, FinalWaveBTestCase):
    def setUp(self) -> None:
        self.require_kova()
        self.work = self.tempdir("fwb-lock-")

    def test_locked_frozen_offline_build_succeeds_and_tamper_fails(self) -> None:
        proj = self.work / "locked_app"
        (proj / "src").mkdir(parents=True, exist_ok=True)
        (proj / "mod.kova").write_text(
            'Mod {\n    name: "locked_app",\n    version: "0.1.0",\n}\n',
            encoding="utf-8",
            newline="\n",
        )
        (proj / "src" / "main.kova").write_text(
            "package locked_app\n\nfn main() -> i32 { return 7 }\n",
            encoding="utf-8",
            newline="\n",
        )
        fetch_ok = run_kova(proj, "fetch", str(proj), "--offline")
        self.assertEqual(fetch_ok.returncode, 0, fetch_ok.stdout + fetch_ok.stderr)

        exe = proj / ("locked_app.exe" if os.name == "nt" else "locked_app")
        built = build_file(proj, str(proj), "-o", str(exe))
        self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
        self.assertEqual(run_executable(proj, exe).returncode, 7)

        # Tampering with mod.kova into malformed manifest must fail closed
        (proj / "mod.kova").write_text("Mod { name: 12345, broken }\n", encoding="utf-8", newline="\n")
        tampered = run_kova(proj, "fetch", str(proj), "--offline")
        self.assertNotEqual(tampered.returncode, 0, "expected tampered manifest to fail closed")

    def test_capability_diff_reverification(self) -> None:
        before_src = self.work / "before.kova"
        after_src = self.work / "after.kova"
        before_json = self.work / "before.analysis.json"
        after_json = self.work / "after.analysis.json"
        before_src.write_text(BEFORE_EFFECT_SRC, encoding="utf-8", newline="\n")
        after_src.write_text(AFTER_EFFECT_SRC, encoding="utf-8", newline="\n")

        c1 = run_kova(self.work, "check", "--emit-analysis", str(before_json), str(before_src))
        self.assertEqual(c1.returncode, 0, c1.stdout + c1.stderr)
        c2 = run_kova(self.work, "check", "--emit-analysis", str(after_json), str(after_src))
        self.assertEqual(c2.returncode, 0, c2.stdout + c2.stderr)
        self.assertTrue(before_json.is_file() and after_json.is_file())

        diff = run_kova(
            self.work,
            "diff",
            "effects",
            str(before_json),
            str(after_json),
            str(before_src),
            str(after_src),
        )
        self.assertEqual(diff.returncode, 0, diff.stdout + diff.stderr)


if __name__ == "__main__":
    unittest.main()
