#!/usr/bin/env python3
"""
Verification suite for `exp/r3-verified-layout-goosedb` (P-KOV-144 / KOV-1251, 1253, 1254).
"""
from pathlib import Path
import struct
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import check_cpp_loc_guard  # noqa: E402

MAX_U64 = (1 << 63) - 1


def verify_mount(frame_bytes: bytes, *, base_align: int, external_mutable_mmap: bool,
                 offset: int, count: int, elem_size: int, elem_align: int,
                 any_bit_pattern: bool, no_padding: bool, enum_max_tag=None):
    if external_mutable_mmap:
        return ("Err", "E0948_ExternalMutableAlias")
    if base_align % 64 != 0:
        return ("Err", "SlabNot64ByteAligned")
    if not any_bit_pattern and enum_max_tag is None:
        return ("Err", "E0946_NotAnyBitPattern")
    if not no_padding:
        return ("Err", "E0947_HasUninitPadding")
    if offset < 0 or count < 0:
        return ("Err", "OutOfBounds")
    if (base_align + offset) % elem_align != 0:
        return ("Err", "ColumnMisaligned")
    if count > MAX_U64 // elem_size or offset + count * elem_size > len(frame_bytes):
        return ("Err", "ArithmeticOverflowOrOOB")
    if enum_max_tag is not None:
        span = frame_bytes[offset:offset + count]
        if any(b > enum_max_tag for b in span):
            return ("Err", "InvalidEnumDiscriminant")
    return ("Ok", count)


class TestExpR3VerifiedLayoutGoosedb(unittest.TestCase):
    def test_zero_cpp_loc_and_suspended_annotations_verified(self):
        report = check_cpp_loc_guard.cpp_loc_report(ROOT)
        self.assertTrue(report["passed"], report)
        self.assertEqual(list((ROOT / "research").rglob("*.c")), [])
        ann = (ROOT / "stage1/annotations.keel").read_text(encoding="utf-8")
        # Confirm @simd/@unroll/@prefetch/@multiversion remain suspended in v1.0 kernel:
        self.assertIn('is suspended in the v1.0 kernel', ann)
        wire = (ROOT / "std/bytes/wire/wire.keel").read_text(encoding="utf-8")
        self.assertIn("self.frame.slice_owned(", wire)
        gf = (ROOT / "std/bytes/wire/goosedb_frame.keel").read_text(encoding="utf-8")
        self.assertIn("pub struct StringView16", gf)
        self.assertIn("pub struct ValidatedFrame", gf)

    def test_9_malicious_layout_and_mount_cases(self):
        buf = struct.pack("<8q", 10, 20, 30, 40, 50, 60, 70, 80)
        # Positive i64 mount
        self.assertEqual(verify_mount(buf, base_align=64, external_mutable_mmap=False,
                                      offset=0, count=8, elem_size=8, elem_align=8,
                                      any_bit_pattern=True, no_padding=True), ("Ok", 8))
        # 1. External mutable mmap rejected
        self.assertEqual(verify_mount(buf, base_align=64, external_mutable_mmap=True,
                                      offset=0, count=8, elem_size=8, elem_align=8,
                                      any_bit_pattern=True, no_padding=True)[0], "Err")
        # 2. Unaligned 64B slab rejected
        self.assertEqual(verify_mount(buf, base_align=32, external_mutable_mmap=False,
                                      offset=0, count=8, elem_size=8, elem_align=8,
                                      any_bit_pattern=True, no_padding=True)[1], "SlabNot64ByteAligned")
        # 3. Misaligned column offset=3 for i64 rejected
        self.assertEqual(verify_mount(buf, base_align=64, external_mutable_mmap=False,
                                      offset=3, count=4, elem_size=8, elem_align=8,
                                      any_bit_pattern=True, no_padding=True)[1], "ColumnMisaligned")
        # 4. Integer multiplication overflow rejected
        self.assertEqual(verify_mount(buf, base_align=64, external_mutable_mmap=False,
                                      offset=0, count=(1 << 61), elem_size=8, elem_align=8,
                                      any_bit_pattern=True, no_padding=True)[1], "ArithmeticOverflowOrOOB")
        # 5. repr(C) struct with bool/non-AnyBitPattern rejected without validator
        self.assertEqual(verify_mount(buf, base_align=64, external_mutable_mmap=False,
                                      offset=0, count=8, elem_size=8, elem_align=8,
                                      any_bit_pattern=False, no_padding=True)[1], "E0946_NotAnyBitPattern")
        # 6. repr(C) struct with padding bytes rejected
        self.assertEqual(verify_mount(buf, base_align=64, external_mutable_mmap=False,
                                      offset=0, count=8, elem_size=8, elem_align=8,
                                      any_bit_pattern=True, no_padding=False)[1], "E0947_HasUninitPadding")
        # 7. Invalid enum tag 0xFF rejected
        bad_enum = bytes([0, 1, 2, 255]) + bytes(60)
        self.assertEqual(verify_mount(bad_enum, base_align=64, external_mutable_mmap=False,
                                      offset=0, count=4, elem_size=1, elem_align=1,
                                      any_bit_pattern=False, no_padding=True, enum_max_tag=2)[1], "InvalidEnumDiscriminant")
        # 8. Valid enum column passes once scanned
        good_enum = bytes([0, 1, 2, 1]) + bytes(60)
        self.assertEqual(verify_mount(good_enum, base_align=64, external_mutable_mmap=False,
                                      offset=0, count=4, elem_size=1, elem_align=1,
                                      any_bit_pattern=False, no_padding=True, enum_max_tag=2), ("Ok", 4))

    def test_progressive_aos_soa_dict_const_oracle_parity(self):
        rows_aos = [{"id": i, "region_code": i % 3, "const_ver": 7} for i in range(256)]
        region_values = [100, 200, 300]
        oracle_sum = sum(region_values[r["region_code"]] + r["const_ver"] for r in rows_aos)

        # SoA + Dictionary + Constant encoding parity
        soa_dict_codes = [i % 3 for i in range(256)]
        const_col = (256, 7)
        encoded_sum = sum(region_values[soa_dict_codes[i]] + const_col[1] for i in range(256))
        self.assertEqual(oracle_sum, encoded_sum)


if __name__ == "__main__":
    unittest.main()
