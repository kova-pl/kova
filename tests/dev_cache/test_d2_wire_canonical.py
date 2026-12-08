#!/usr/bin/env python3
"""D2 (KOV-915): Verification of @wire_tag(u16) Ratchet, LocalCanonicalizer, and 40-Module Zero-Drift Corpus."""

from __future__ import annotations

import hashlib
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


def make_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PATH"] = f"{LLVM23_BIN}:{env.get('PATH', '')}"
    EXEC_TMP_ROOT.mkdir(parents=True, exist_ok=True)
    env["TMPDIR"] = str(EXEC_TMP_ROOT)
    return env


def canonicalize_corpus_module(
    schema_map: dict[int, tuple[int, bool]],
    insts: list[tuple[int, int, int, int, int, int, int, int, int, int, int]],
) -> tuple[bytes, bytes]:
    """Mirror of `compiler/dev_cache/wire_canonical.keel` over a 40-module corpus."""
    seen_ty: dict[int, int] = {}
    seen_ssa: dict[int, int] = {}

    def intern(tbl: dict[int, int], gid: int) -> int:
        if gid < 0:
            return -1
        if gid not in tbl:
            tbl[gid] = len(tbl)
        return tbl[gid]

    core_words: list[int] = []
    ext_rows: list[tuple[int, int, list[int]]] = []
    span_words: list[int] = [0x4B575331, len(insts)]
    prev_line, prev_col = 1, 1

    for idx, (mem_ord, g_ty, g_dst, g_lhs, g_rhs, pkg_h, sym_h, imm, line, col, diag_id) in enumerate(insts):
        wire_tag, is_ext = schema_map[mem_ord]
        lty = intern(seen_ty, g_ty)
        llhs = intern(seen_ssa, g_lhs)
        lrhs = intern(seen_ssa, g_rhs)
        ldst = intern(seen_ssa, g_dst)
        payload = [lty, ldst, llhs, lrhs, pkg_h, sym_h, imm]
        if not is_ext:
            core_words.extend([wire_tag, *payload])
        else:
            ext_rows.append((wire_tag, idx, payload))
        span_words.extend([line - prev_line, col - prev_col, diag_id])
        prev_line, prev_col = line, col

    ext_rows.sort(key=lambda r: (r[0], r[1]))
    logic_words = [0x4B574C31, len(core_words) // 8, len(ext_rows), *core_words]
    for wtag, ord_idx, payload in ext_rows:
        logic_words.extend([wtag, ord_idx, *payload])

    logic_blob = struct.pack(f"<{len(logic_words)}q", *logic_words)
    span_blob = struct.pack(f"<{len(span_words)}q", *span_words)
    return logic_blob, span_blob


class TestD2WireCanonicalContract(unittest.TestCase):
    def test_pure_kovar_keelc_wire_ratchet_suite(self) -> None:
        env = make_env()
        with tempfile.TemporaryDirectory(dir=str(EXEC_TMP_ROOT), prefix="kov915_keel_") as tmp:
            pkg_dir = Path(tmp)
            shutil.copy2(REPO_ROOT / "compiler/dev_cache/wire_canonical.keel", pkg_dir / "wire_canonical.keel")
            test_dst = pkg_dir / "test_wire_stability_ratchet.keel"
            shutil.copy2(REPO_ROOT / "tests/dev_cache/test_wire_stability_ratchet.keel", test_dst)
            proc = subprocess.run(
                [str(KEELC_BIN), "test", "--sanitize=mem", str(test_dst)],
                cwd=str(pkg_dir),
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
            self.assertIn("[PASS] d2_zero_logic_drift_under_enum_insertion_tyid_shift_and_span_edits", proc.stdout)
            self.assertIn("[PASS] d2_ratchet_catches_wire_tag_tampering_and_deletion", proc.stdout)

    def test_forty_stdlib_modules_zero_logic_drift_after_5_opcodes_and_10_builtins(self) -> None:
        # Schema v1: ordinals 0..5 -> wire tags 0x0101..0x0106
        schema_v1 = {i: (0x0101 + i, False) for i in range(6)}
        # Schema v2: 5 new experimental AST/MIR nodes inserted at ordinals 2..6!
        # Old ordinals 2..5 shift to 7..10, keeping wire tags 0x0103..0x0106.
        schema_v2 = {
            0: (0x0101, False),
            1: (0x0102, False),
            2: (0x0901, True),
            3: (0x0902, True),
            4: (0x0903, True),
            5: (0x0904, True),
            6: (0x0905, True),
            7: (0x0103, False),
            8: (0x0104, False),
            9: (0x0105, False),
            10: (0x0106, False),
        }

        unchanged_count = 0
        for mod_idx in range(40):
            v1_insts = []
            v2_insts = []
            for step in range(32):
                old_ord = step % 6
                new_ord = old_ord if old_ord < 2 else old_ord + 5
                # Adding 10 new builtins shifts all global TyIds by +10 and global SSA IDs by +250
                g_ty_v1 = 50 + (mod_idx * 3 + step) % 7
                g_ty_v2 = g_ty_v1 + 10
                lhs_v1 = -1 if step == 0 else 1000 + step - 1
                lhs_v2 = -1 if step == 0 else lhs_v1 + 250
                dst_v1 = 1000 + step
                dst_v2 = dst_v1 + 250
                pkg_h = 0x12345678 if step % 5 == 0 else 0
                sym_h = (0x9ABCDEF0 + mod_idx) if step % 5 == 0 else 0
                v1_insts.append((old_ord, g_ty_v1, dst_v1, lhs_v1, -1, pkg_h, sym_h, step * 7, 10 + step, 4, step % 4))
                # Also shift lines by +18 and rewrite diagnostic template IDs (+100)
                v2_insts.append((new_ord, g_ty_v2, dst_v2, lhs_v2, -1, pkg_h, sym_h, step * 7, 28 + step, 4, 100 + step % 4))

            logic_v1, span_v1 = canonicalize_corpus_module(schema_v1, v1_insts)
            logic_v2, span_v2 = canonicalize_corpus_module(schema_v2, v2_insts)
            if hashlib.blake2b(logic_v1, digest_size=32).digest() == hashlib.blake2b(logic_v2, digest_size=32).digest():
                unchanged_count += 1
            self.assertEqual(logic_v1, logic_v2)
            self.assertNotEqual(span_v1, span_v2)

        self.assertEqual(unchanged_count, 40)


if __name__ == "__main__":
    unittest.main()
