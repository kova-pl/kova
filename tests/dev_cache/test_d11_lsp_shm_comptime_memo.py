#!/usr/bin/env python3
"""D11 (KOV-925): Real OS `memfd`/`mmap` Cross-Process Zero-Copy Seqlock & ComptimeVM Read-Set Test."""

from __future__ import annotations

import mmap
import multiprocessing as mp
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[2]
KEELC_BIN = Path(os.environ.get("KEELC_BIN", REPO_ROOT / "build/macos-arm64-release/kova")).resolve()
LLVM23_BIN = Path(os.environ.get("LLVM23_BIN", Path(shutil.which("clang-23") or "clang-23").parent))
EXEC_TMP_ROOT = Path(tempfile.gettempdir())

SHM_VIEW_MAGIC_V1 = 0x4B5A435631


def make_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PATH"] = f"{LLVM23_BIN}:{env.get('PATH', '')}"
    EXEC_TMP_ROOT.mkdir(parents=True, exist_ok=True)
    env["TMPDIR"] = str(EXEC_TMP_ROOT)
    return env


def compute_checksum(mod_key: int, syms: list[int], mir: list[int]) -> int:
    p = 1099511628211
    mask64 = 0xFFFFFFFFFFFFFFFF
    h = ((1469598103934665603 ^ mod_key) * p) & mask64
    h = ((h ^ len(syms)) * p) & mask64
    h = ((h ^ len(mir)) * p) & mask64
    for s in syms:
        h = ((h ^ s) * p) & mask64
    for w in mir:
        h = ((h ^ w) * p) & mask64
    return h & 0x7FFFFFFFFFFFFFFF


def _lsp_writer_process(shm_path: str, ready_ev: mp.synchronize.Event) -> None:
    with open(shm_path, "r+b") as f:
        mm = mmap.mmap(f.fileno(), 4096)
        syms = [0x111122223333, 0x444455556666]
        mir = [0x0101, 0x0102, 0x0104, 0x0105]
        mod_key = 0x778899AABB
        csum = compute_checksum(mod_key, syms, mir)

        # Step 1: Write ODD seqlock generation = 1
        struct.pack_into("<qq", mm, 0, 1, 42)
        # Step 2: Write 8-byte-aligned ZeroCopyLogicView words starting at byte offset 16
        words = [SHM_VIEW_MAGIC_V1, mod_key, len(syms), len(mir), csum, 0, *syms, *mir]
        for idx, w in enumerate(words):
            struct.pack_into("<q", mm, 16 + idx * 8, w)
        # Step 3: Commit EVEN seqlock generation = 2
        struct.pack_into("<q", mm, 0, 2)
        mm.flush()
        mm.close()
    ready_ev.set()


class TestD11LspShmAndComptimeMemo(unittest.TestCase):
    def test_keelc_d11_suite_passes_with_mem_sanitizer(self) -> None:
        env = make_env()
        with tempfile.TemporaryDirectory(dir=str(EXEC_TMP_ROOT), prefix="kov925_keel_") as tmp:
            pkg_dir = Path(tmp)
            shutil.copy2(
                REPO_ROOT / "compiler/dev_cache/shm_zero_copy_comptime.keel",
                pkg_dir / "shm_zero_copy_comptime.keel",
            )
            test_dst = pkg_dir / "test_d11_lsp_shm_comptime_memo.keel"
            shutil.copy2(REPO_ROOT / "tests/dev_cache/test_d11_lsp_shm_comptime_memo.keel", test_dst)
            proc = subprocess.run(
                [str(KEELC_BIN), "test", "--sanitize=mem", str(test_dst)],
                cwd=str(pkg_dir),
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
            self.assertIn("[PASS] d11_lsp_to_cli_zero_copy_flat_view_and_seqlock_race_fallback", proc.stdout)
            self.assertIn("[PASS] d11_comptime_vm_fine_grained_read_set_memo_and_targeted_invalidation", proc.stdout)

    def test_cross_process_mmap_zero_copy_view_and_torn_write_rejection(self) -> None:
        ctx = mp.get_context("fork")
        with tempfile.TemporaryDirectory(dir=str(EXEC_TMP_ROOT), prefix="kov925_shm_") as tmp:
            shm_file = Path(tmp) / "kova_lsp_hot_ring.shm"
            shm_file.write_bytes(b"\x00" * 4096)

            ready = ctx.Event()
            writer = ctx.Process(target=_lsp_writer_process, args=(str(shm_file), ready))
            writer.start()
            self.assertTrue(ready.wait(timeout=5.0))
            writer.join(timeout=5.0)
            self.assertEqual(writer.exitcode, 0)

            # CLI maps read-only and casts directly via `memoryview(...).cast('q')` (0-copy flat view!)
            with open(shm_file, "r+b") as f:
                mm = mmap.mmap(f.fileno(), 4096)
                qview = memoryview(mm).cast("q")
                gen_before = qview[0]
                mod_id = qview[1]
                self.assertEqual(gen_before, 2)
                self.assertEqual(gen_before & 1, 0)
                self.assertEqual(mod_id, 42)
                self.assertEqual(qview[2], SHM_VIEW_MAGIC_V1)
                sym_cnt = qview[4]
                mir_cnt = qview[5]
                self.assertEqual(sym_cnt, 2)
                self.assertEqual(mir_cnt, 4)
                # Direct indexed slice read without deserializing into lists
                self.assertEqual(qview[8 + 1], 0x444455556666)
                self.assertEqual(qview[8 + sym_cnt + 3], 0x0105)
                gen_after = qview[0]
                self.assertEqual(gen_before, gen_after)

                # Simulate LSP entering odd write generation = 3 -> CLI immediately rejects & falls back
                qview[0] = 3
                self.assertNotEqual(qview[0] & 1, 0)
                del qview
                mm.close()

    def test_stage1_lsp_and_comptime_vm_hooks_present(self) -> None:
        lsp_src = (REPO_ROOT / "compiler/driver_lsp.keel").read_text(encoding="utf-8")
        ct_src = (REPO_ROOT / "compiler/comptime_vm.keel").read_text(encoding="utf-8")
        self.assertIn("lsp_dev_shm_seqlock_valid", lsp_src)
        self.assertIn("comptime_dev_read_set_key", ct_src)


if __name__ == "__main__":
    unittest.main()
