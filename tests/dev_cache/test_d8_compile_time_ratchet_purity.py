#!/usr/bin/env python3
"""D8 (KOV-922): Compile-Time `wire_ratchet.lock` & `@cache_invariant` Static Purity Verification."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from tests.stage_smoke_sources import stage_smoke_std


REPO_ROOT = Path(__file__).resolve().parents[2]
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
            env["KOVA_STD_DIR"] = str(stage_smoke_std(pkg_dir / "stage0"))
            shutil.copytree(REPO_ROOT / "compiler/storage", pkg_dir / "stage1" / "storage")
            for mod in ("wire_canonical.kova", "ratchet_enforcer.kova"):
                shutil.copy2(REPO_ROOT / "compiler/dev_cache" / mod, pkg_dir / mod)
            test_dst = pkg_dir / "test_d8_compile_time_ratchet_purity.kova"
            test_source = (REPO_ROOT / "tests/dev_cache/test_d8_compile_time_ratchet_purity.kova").read_text(encoding="utf-8")
            test_source = test_source.replace("import std.collections.{Vec}", "import stage1.storage.vec.{DomainVec}")
            test_source = test_source.replace("Vec[", "DomainVec[")
            test_dst.write_text(test_source, encoding="utf-8")
            proc = subprocess.run(
                [str(KOVA_BIN), "test", "--sanitize=mem", str(test_dst)],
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
        # M22 consolidated the self-hosted compiler into the portable seed.
        # These hooks are retained in its canonical KIR artifact.
        seed = (REPO_ROOT / "bootstrap/stage1_seed.kir").read_text(encoding="utf-8")

        self.assertIn("wire_tag", seed)
        self.assertIn("wire_tombstone", seed)
        self.assertIn("cache_invariant", seed)
        self.assertIn("cache_invariant_callee_allowed", seed)
        self.assertIn("wire_explicit_tag_u16", seed)


if __name__ == "__main__":
    unittest.main()
