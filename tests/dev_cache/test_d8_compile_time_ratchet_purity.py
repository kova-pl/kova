#!/usr/bin/env python3
"""D8 (KOV-922): Compile-Time `wire_ratchet.lock` & `@cache_invariant` Static Purity Verification."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))
from tests.stage_smoke_sources import stage_smoke_sources

KOVA_BIN = Path(os.environ.get("KOVA_BIN", REPO_ROOT / "build/macos-arm64-release/kova")).resolve()
LLVM23_BIN = Path(os.environ.get("LLVM23_BIN", Path(shutil.which("clang-23") or "clang-23").parent))
EXEC_TMP_ROOT = Path(tempfile.gettempdir())


def make_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PATH"] = f"{LLVM23_BIN}:{env.get('PATH', '')}"
    EXEC_TMP_ROOT.mkdir(parents=True, exist_ok=True)
    env["TMPDIR"] = str(EXEC_TMP_ROOT)
    return env


class TestD8RatchetAndPurity(unittest.TestCase):
    def test_kova_d8_suite_passes_with_mem_sanitizer(self) -> None:
        env = make_env()
        with tempfile.TemporaryDirectory(dir=str(EXEC_TMP_ROOT), prefix="kov922_keel_") as tmp:
            pkg_dir = Path(tmp)
            stage_smoke_sources(
                KOVA_BIN, pkg_dir,
                REPO_ROOT / "compiler/dev_cache/wire_canonical.kova",
                REPO_ROOT / "compiler/dev_cache/ratchet_enforcer.kova",
                REPO_ROOT / "tests/dev_cache/test_d8_compile_time_ratchet_purity.kova",
            )
            proc = subprocess.run(
                [str(KOVA_BIN), "test", "--sanitize=mem", str(pkg_dir / "test_d8_compile_time_ratchet_purity.kova")],
                cwd=str(pkg_dir),
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
            self.assertIn("[PASS] d8_ratchet_lock_rejects_missing_mutated_deleted_and_revived_tags", proc.stdout)
            self.assertIn("[PASS] d8_cache_invariant_static_purity_catches_direct_and_second_hop_mutations", proc.stdout)

    def test_wire_ratchet_lockfile_monotonic_invariants(self) -> None:
        lock_path = REPO_ROOT / "contracts/wire_ratchet.lock"
        self.assertTrue(lock_path.exists())
        lines = lock_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[0], "# KovarWireRatchetLock v1")

        tags: list[int] = []
        sem_ids: set[int] = set()
        tombstone_count = 0
        for raw in lines:
            stripped = raw.strip()
            if not stripped or stripped.startswith("#"):
                continue
            parts = stripped.split()
            self.assertEqual(len(parts), 6, f"Malformed lock row: {raw}")
            tag_u16 = int(parts[0], 16)
            sem_id = int(parts[3])
            kind, status = parts[4], parts[5]
            self.assertGreaterEqual(tag_u16, 1)
            self.assertLessEqual(tag_u16, 65535)
            self.assertIn(kind, ("core", "ext"))
            self.assertIn(status, ("active", "tombstone"))
            if status == "tombstone":
                tombstone_count += 1
            self.assertNotIn(tag_u16, tags)
            self.assertNotIn(sem_id, sem_ids)
            tags.append(tag_u16)
            sem_ids.add(sem_id)

        self.assertEqual(tags, sorted(tags), "Lockfile tags must be strictly sorted")
        self.assertGreaterEqual(len(tags), 12)
        self.assertGreaterEqual(tombstone_count, 1)

    def test_stage1_annotation_and_wire_shape_hooks_present(self) -> None:
        ann = (REPO_ROOT / "compiler/annotations.kova").read_text(encoding="utf-8")
        eff = (REPO_ROOT / "compiler/annotation_effects.kova").read_text(encoding="utf-8")
        ws = (REPO_ROOT / "compiler/wire_shape.kova").read_text(encoding="utf-8")

        self.assertIn("wire_tag", ann)
        self.assertIn("wire_tombstone", ann)
        self.assertIn("cache_invariant", ann)
        self.assertIn("cache_invariant_callee_allowed", eff)
        self.assertIn("wire_explicit_tag_u16", ws)


if __name__ == "__main__":
    unittest.main()
