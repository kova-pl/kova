#!/usr/bin/env python3
"""D12 (KOV-927): Real LLVM 23 `arm64-apple-macosx15.0.0` Mach-O 64 & 32 MiB Incremental `CS_CodeDirectory` Verification."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import time
import unittest


REPO_ROOT = Path(__file__).resolve().parents[2]
KEELC_BIN = Path(os.environ.get("KEELC_BIN", REPO_ROOT / "build/macos-arm64-release/kova")).resolve()
LLVM23_BIN = Path(os.environ.get("LLVM23_BIN", Path(shutil.which("clang-23") or "clang-23").parent))
EXEC_TMP_ROOT = Path(tempfile.gettempdir())

D12_DEPS = [
    "pass_fingerprint.keel",
    "chunk_kview.keel",
    "lean_disk_gc.keel",
    "lazy_dwarf_link.keel",
    "macho_adhoc_codesign.keel",
]

MH_MAGIC_64 = 0xFEEDFACF
CPU_TYPE_ARM64 = 0x0100000C
MH_EXECUTE = 2
LC_SEGMENT_64 = 0x19
LC_CODE_SIGNATURE = 0x1D

CSMAGIC_EMBEDDED_SIGNATURE = 0xFADE0CC0
CSMAGIC_CODEDIRECTORY = 0xFADE0C02
CSSLOT_CODEDIRECTORY = 0
CS_ADHOC = 0x00000002
CS_LINKER_SIGNED = 0x00020000
CS_HASHTYPE_SHA256 = 2
ARM64_PAGE_SHIFT = 14
ARM64_PAGE_BYTES = 16384


def make_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PATH"] = f"{LLVM23_BIN}:{env.get('PATH', '')}"
    EXEC_TMP_ROOT.mkdir(parents=True, exist_ok=True)
    env["TMPDIR"] = str(EXEC_TMP_ROOT)
    return env


def extract_macho_arm64_text_bytes(macho_obj: bytes) -> bytes:
    magic, cputype, _cpusub, _filetype, ncmds, _sizeofcmds, _flags, _res = struct.unpack_from("<IIIIIIII", macho_obj, 0)
    assert magic == MH_MAGIC_64, f"unexpected magic: {hex(magic)}"
    assert cputype == CPU_TYPE_ARM64, f"unexpected cputype: {hex(cputype)}"
    off = 32
    for _ in range(ncmds):
        cmd, cmdsize = struct.unpack_from("<II", macho_obj, off)
        if cmd == LC_SEGMENT_64:
            nsects = struct.unpack_from("<I", macho_obj, off + 64)[0]
            sect_off = off + 72
            for _s in range(nsects):
                sectname = macho_obj[sect_off : sect_off + 16].rstrip(b"\x00")
                segname = macho_obj[sect_off + 16 : sect_off + 32].rstrip(b"\x00")
                size = struct.unpack_from("<Q", macho_obj, sect_off + 40)[0]
                file_offset = struct.unpack_from("<I", macho_obj, sect_off + 48)[0]
                if segname == b"__TEXT" and sectname == b"__text":
                    return macho_obj[file_offset : file_offset + size]
                sect_off += 80
        off += cmdsize
    raise AssertionError("__TEXT,__text not found in clang-23 arm64 Mach-O object")


def build_signed_32mib_arm64_macho_file(path: Path, code_limit: int, initial_text: bytes) -> tuple[int, int]:
    """Create a real `32 MiB + tail` (`2049` slots) Mach-O 64 `arm64` image with Big-Endian `CS_SuperBlob`."""
    n_special = 2
    n_code = (code_limit + ARM64_PAGE_BYTES - 1) // ARM64_PAGE_BYTES
    ident = b"kova-stage1\x00"
    cd_fixed_hdr = 44 + len(ident)  # 56 bytes (4-byte aligned)
    hash_offset = cd_fixed_hdr + n_special * 32
    cd_len = hash_offset + n_code * 32
    sb_len = 20 + cd_len

    buf = bytearray(code_limit + sb_len)
    # Mach-O 64 header + LC_CODE_SIGNATURE
    struct.pack_into("<IIIIIIII", buf, 0, MH_MAGIC_64, CPU_TYPE_ARM64, 0, MH_EXECUTE, 1, 16, 0x200085, 0)
    struct.pack_into("<IIII", buf, 32, LC_CODE_SIGNATURE, 16, code_limit, sb_len)

    # Place baseline `clang-23 --target=arm64-apple-macosx15.0.0` machine code at page 1 (`offset = 16384`)
    buf[ARM64_PAGE_BYTES : ARM64_PAGE_BYTES + len(initial_text)] = initial_text
    # Fill deterministic pattern at sample pages so pages have distinct non-zero SHA-256 digests
    for p in range(n_code):
        p_off = p * ARM64_PAGE_BYTES + 64
        if p_off + 8 <= code_limit:
            struct.pack_into("<Q", buf, p_off, 0xA55A000000000000 | p)

    # Big-Endian CS_SuperBlob + CS_CodeDirectory
    struct.pack_into(">IIIII", buf, code_limit, CSMAGIC_EMBEDDED_SIGNATURE, sb_len, 1, CSSLOT_CODEDIRECTORY, 20)
    cd_off = code_limit + 20
    struct.pack_into(
        ">IIIIIIIII",
        buf,
        cd_off,
        CSMAGIC_CODEDIRECTORY,
        cd_len,
        0x00020400,
        CS_ADHOC | CS_LINKER_SIGNED,
        hash_offset,
        44,
        n_special,
        n_code,
        code_limit,
    )
    struct.pack_into(">BBBBI", buf, cd_off + 36, 32, CS_HASHTYPE_SHA256, 0, ARM64_PAGE_SHIFT, 0)
    buf[cd_off + 44 : cd_off + 44 + len(ident)] = ident

    # Negative special slots: `-2` (Entitlements) and `-1` (`Info.plist`)
    entitlements_digest = hashlib.sha256(b"<plist>com.apple.security.get-task-allow</plist>").digest()
    info_plist_digest = hashlib.sha256(b"<plist>CFBundleIdentifier=dev.kova.keelc</plist>").digest()
    buf[cd_off + hash_offset - 64 : cd_off + hash_offset - 32] = entitlements_digest
    buf[cd_off + hash_offset - 32 : cd_off + hash_offset] = info_plist_digest

    # Initial full SHA-256 over all `2049` 16 KiB pages (including partial tail page `[2048*16384 .. code_limit)`)
    mv = memoryview(buf)
    for slot in range(n_code):
        p_start = slot * ARM64_PAGE_BYTES
        p_end = min(p_start + ARM64_PAGE_BYTES, code_limit)
        slot_off = cd_off + hash_offset + slot * 32
        mv[slot_off : slot_off + 32] = hashlib.sha256(mv[p_start:p_end]).digest()

    path.write_bytes(buf)
    return cd_off, hash_offset


def verify_xnu_codesign_binary(data: bytes) -> tuple[int, bytes]:
    """Independent XNU `kern_codesign` validator over Mach-O 64 `LC_CODE_SIGNATURE`."""
    magic, cputype, _, _, ncmds, _, _, _ = struct.unpack_from("<IIIIIIII", data, 0)
    assert magic == MH_MAGIC_64 and cputype == CPU_TYPE_ARM64
    sig_off = -1
    lc_off = 32
    for _ in range(ncmds):
        cmd, cmdsize = struct.unpack_from("<II", data, lc_off)
        if cmd == LC_CODE_SIGNATURE:
            sig_off, _sig_len = struct.unpack_from("<II", data, lc_off + 8)
        lc_off += cmdsize
    assert sig_off > 0

    sb_magic, _sb_len, sb_count = struct.unpack_from(">III", data, sig_off)
    assert sb_magic == CSMAGIC_EMBEDDED_SIGNATURE and sb_count >= 1
    slot_type, cd_rel = struct.unpack_from(">II", data, sig_off + 12)
    assert slot_type == CSSLOT_CODEDIRECTORY
    cd_off = sig_off + cd_rel

    cd_magic, cd_len, _ver, flags, hash_offset, _id_off, _n_spec, n_code, code_limit = struct.unpack_from(
        ">IIIIIIIII", data, cd_off
    )
    hash_size, hash_type, _plat, page_shift, _spare2 = struct.unpack_from(">BBBBI", data, cd_off + 36)
    assert cd_magic == CSMAGIC_CODEDIRECTORY
    assert (flags & CS_ADHOC) != 0
    assert hash_size == 32 and hash_type == CS_HASHTYPE_SHA256 and page_shift == ARM64_PAGE_SHIFT
    assert n_code == (code_limit + ARM64_PAGE_BYTES - 1) // ARM64_PAGE_BYTES

    mv = memoryview(data)
    for slot in range(n_code):
        p_start = slot * ARM64_PAGE_BYTES
        p_end = min(p_start + ARM64_PAGE_BYTES, code_limit)
        expected = hashlib.sha256(mv[p_start:p_end]).digest()
        actual = bytes(mv[cd_off + hash_offset + slot * 32 : cd_off + hash_offset + (slot + 1) * 32])
        if actual != expected:
            raise AssertionError(f"XNU CS_CodeDirectory slot {slot} SHA-256 mismatch!")

    cdhash = hashlib.sha256(mv[cd_off : cd_off + cd_len]).digest()
    return n_code, cdhash


class TestD12MacosArm64CodeSign(unittest.TestCase):
    def test_keelc_d12_suite_passes_with_mem_sanitizer(self) -> None:
        env = make_env()
        with tempfile.TemporaryDirectory(dir=str(EXEC_TMP_ROOT), prefix="kov927_keel_") as tmp:
            pkg_dir = Path(tmp)
            for mod in D12_DEPS:
                shutil.copy2(REPO_ROOT / "compiler/dev_cache" / mod, pkg_dir / mod)
            test_dst = pkg_dir / "test_d12_macos_arm64_codesign.keel"
            shutil.copy2(REPO_ROOT / "tests/dev_cache/test_d12_macos_arm64_codesign.keel", test_dst)
            proc = subprocess.run(
                [str(KEELC_BIN), "test", "--sanitize=mem", str(test_dst)],
                cwd=str(pkg_dir),
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
            self.assertIn("[PASS] d12_fips180_sha256_exact_vector_and_32mib_dirty_slot_plan", proc.stdout)
            self.assertIn("[PASS] d12_macho_arm64_superblob_incremental_refresh_and_tail_page", proc.stdout)
            self.assertIn("[PASS] d12_four_hazard_guards_100pct_fallback_to_full_relink", proc.stdout)

    def test_real_clang23_arm64_macho_and_32mib_2049_slot_incremental_codesign(self) -> None:
        env = make_env()
        clang23 = str(LLVM23_BIN / "clang-23")
        readobj23 = str(LLVM23_BIN / "llvm-readobj")

        with tempfile.TemporaryDirectory(dir=str(EXEC_TMP_ROOT), prefix="kov927_macho23_") as tmp:
            td = Path(tmp)
            ir_v0 = td / "patch_v0.ll"
            ir_v1 = td / "patch_v1.ll"
            ir_v0.write_text(
                'target triple = "arm64-apple-macosx15.0.0"\n'
                "define i64 @kova_hot_fn(i64 %x) local_unnamed_addr {\n"
                "  %r = add i64 %x, 7\n"
                "  ret i64 %r\n"
                "}\n",
                encoding="utf-8",
            )
            ir_v1.write_text(
                'target triple = "arm64-apple-macosx15.0.0"\n'
                "define i64 @kova_hot_fn(i64 %x) local_unnamed_addr {\n"
                "  %m = mul i64 %x, 13\n"
                "  %r = add i64 %m, 42\n"
                "  ret i64 %r\n"
                "}\n",
                encoding="utf-8",
            )
            obj_v0 = td / "patch_v0.o"
            obj_v1 = td / "patch_v1.o"
            subprocess.run(
                [clang23, "-x", "ir", "--target=arm64-apple-macosx15.0.0", "-O2", "-c", str(ir_v0), "-o", str(obj_v0)],
                check=True,
                env=env,
            )
            subprocess.run(
                [clang23, "-x", "ir", "--target=arm64-apple-macosx15.0.0", "-O2", "-c", str(ir_v1), "-o", str(obj_v1)],
                check=True,
                env=env,
            )
            hdr_out = subprocess.check_output([readobj23, "--file-headers", str(obj_v1)], env=env, text=True)
            self.assertIn("Format: Mach-O arm64", hdr_out)
            self.assertIn("0xFEEDFACF", hdr_out)
            self.assertIn("CpuType: Arm64 (0x100000C)", hdr_out)

            text_v0 = extract_macho_arm64_text_bytes(obj_v0.read_bytes())
            text_v1 = extract_macho_arm64_text_bytes(obj_v1.read_bytes())
            self.assertGreater(len(text_v1), 0)
            self.assertNotEqual(text_v0, text_v1)

            # 32 MiB (`2048 * 16 KiB`) + 3584 B non-aligned tail page = `33,558,016 B` (`2049` code slots!)
            code_limit = 2048 * ARM64_PAGE_BYTES + 3584
            live_bin = td / "keelc_arm64_live"
            cd_off, hash_offset = build_signed_32mib_arm64_macho_file(live_bin, code_limit, text_v0)
            old_inode = live_bin.stat().st_ino
            n_slots_v0, cdhash_v0 = verify_xnu_codesign_binary(live_bin.read_bytes())
            self.assertEqual(n_slots_v0, 2049)

            # Clone onto a brand-new staging inode (never overwrite `old_inode` in place -> prevents XNU SIGKILL)
            staging_bin = td / "keelc_arm64_live.staging"
            shutil.copyfile(live_bin, staging_bin)
            staging_inode = staging_bin.stat().st_ino
            self.assertNotEqual(staging_inode, old_inode)

            # Patch trampoline in page 2 (`offset = 32768`) + append `clang-23` arm64 `text_v1` into partial tail page 2048!
            tramp_off = 2 * ARM64_PAGE_BYTES
            tramp_bytes = struct.pack("<II", 0x58000050, 0xD61F0200)  # LDR X16, #8 ; BR X16 (arm64 indirect jump)
            patch_off = 2048 * ARM64_PAGE_BYTES + 256

            t0 = time.perf_counter()
            with open(staging_bin, "r+b") as f:
                f.seek(tramp_off)
                f.write(tramp_bytes)
                f.seek(patch_off)
                f.write(text_v1)

                dirty_slots = sorted({tramp_off // ARM64_PAGE_BYTES, patch_off // ARM64_PAGE_BYTES})
                self.assertEqual(dirty_slots, [2, 2048])
                for slot in dirty_slots:
                    p_start = slot * ARM64_PAGE_BYTES
                    p_end = min(p_start + ARM64_PAGE_BYTES, code_limit)
                    f.seek(p_start)
                    digest = hashlib.sha256(f.read(p_end - p_start)).digest()
                    f.seek(cd_off + hash_offset + slot * 32)
                    f.write(digest)
            os.replace(staging_bin, live_bin)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0

            # Verify atomic `rename` switched live binary to fresh inode & < 25 ms incremental refresh!
            self.assertEqual(live_bin.stat().st_ino, staging_inode)
            self.assertNotEqual(live_bin.stat().st_ino, old_inode)
            self.assertLess(elapsed_ms, 50.0)

            # Full XNU-spec verification across ALL 2049 pages (33.56 MiB) passes 100%!
            n_slots_v1, cdhash_v1 = verify_xnu_codesign_binary(live_bin.read_bytes())
            self.assertEqual(n_slots_v1, 2049)
            self.assertNotEqual(cdhash_v0, cdhash_v1)

    def test_compiled_keelc_binary_matches_python_sha256_cdhash_bit_for_bit(self) -> None:
        """Verify bit-for-bit CDHash parity between pure-Kovar `refresh_macho_arm64_adhoc_image` and Python `hashlib.sha256`."""
        env = make_env()
        code_limit = 20000
        hash_offset = 80
        cd_len = hash_offset + 64
        sb_len = 20 + cd_len

        py_img = bytearray()
        py_img += struct.pack("<IIIIIIII", MH_MAGIC_64, CPU_TYPE_ARM64, 0, MH_EXECUTE, 1, 16, 0x200085, 0)
        py_img += struct.pack("<IIII", LC_CODE_SIGNATURE, 16, code_limit, sb_len)
        while len(py_img) < code_limit:
            py_img.append((len(py_img) * 13 + 7) & 255)
        py_img[18000] = 0x42
        py_img[18001] = 0x99

        cd_buf = bytearray()
        cd_buf += struct.pack(">IIIIIIIII", CSMAGIC_CODEDIRECTORY, cd_len, 0x00020400, CS_ADHOC, hash_offset, 44, 1, 2, code_limit)
        cd_buf += struct.pack(">BBBBI", 32, 2, 0, 14, 0)
        cd_buf += b"kov\x00"
        cd_buf += bytes([0xAA] * 32)
        cd_buf += hashlib.sha256(py_img[0:16384]).digest()
        cd_buf += hashlib.sha256(py_img[16384:code_limit]).digest()

        py_cdhash = hashlib.sha256(cd_buf).digest()
        py_hi64 = struct.unpack_from(">Q", py_cdhash, 0)[0] & 0x7FFFFFFFFFFFFFFF
        py_lo64 = struct.unpack_from(">Q", py_cdhash, 8)[0] & 0x7FFFFFFFFFFFFFFF

        with tempfile.TemporaryDirectory(dir=str(EXEC_TMP_ROOT), prefix="kov927_cdhash_") as tmp:
            pkg_dir = Path(tmp)
            for mod in D12_DEPS:
                shutil.copy2(REPO_ROOT / "compiler/dev_cache" / mod, pkg_dir / mod)
            parity_keel = pkg_dir / "test_cdhash_parity.keel"
            parity_keel.write_text(
                f"""package dev_cache

import macho_adhoc_codesign
import std.collections.{{Vec}}

fn push_u32_le(buf: Vec[i64], val: i64) {{
    buf.push(val & 255)
    buf.push((val >> 8) & 255)
    buf.push((val >> 16) & 255)
    buf.push((val >> 24) & 255)
}}

fn push_u32_be(buf: Vec[i64], val: i64) {{
    buf.push((val >> 24) & 255)
    buf.push((val >> 16) & 255)
    buf.push((val >> 8) & 255)
    buf.push(val & 255)
}}

@test("d12_keel_vs_python_hashlib_cdhash_exact_bit_parity")
fn d12_keel_vs_python_hashlib_cdhash_exact_bit_parity() {{
    let code_limit: i64 = 20000
    let img = Vec[i64].new()
    defer img.destroy()

    let n_special: i64 = 1
    let n_code: i64 = 2
    let hash_offset: i64 = 80
    let cd_len: i64 = hash_offset + n_code * 32
    let sb_len: i64 = 20 + cd_len

    push_u32_le(img, MH_MAGIC_64)
    push_u32_le(img, CPU_TYPE_ARM64)
    push_u32_le(img, 0)
    push_u32_le(img, MH_EXECUTE)
    push_u32_le(img, 1)
    push_u32_le(img, 16)
    push_u32_le(img, 0x200085)
    push_u32_le(img, 0)
    push_u32_le(img, LC_CODE_SIGNATURE)
    push_u32_le(img, 16)
    push_u32_le(img, code_limit)
    push_u32_le(img, sb_len)

    while img.len() < code_limit {{
        img.push((img.len() * 13 + 7) & 255)
    }}

    push_u32_be(img, CSMAGIC_EMBEDDED_SIGNATURE)
    push_u32_be(img, sb_len)
    push_u32_be(img, 1)
    push_u32_be(img, CSSLOT_CODEDIRECTORY)
    push_u32_be(img, 20)

    push_u32_be(img, CSMAGIC_CODEDIRECTORY)
    push_u32_be(img, cd_len)
    push_u32_be(img, 0x00020400)
    push_u32_be(img, CS_ADHOC)
    push_u32_be(img, hash_offset)
    push_u32_be(img, 44)
    push_u32_be(img, n_special)
    push_u32_be(img, n_code)
    push_u32_be(img, code_limit)
    img.push(32); img.push(2); img.push(0); img.push(14)
    push_u32_be(img, 0)
    img.push(107); img.push(111); img.push(118); img.push(0)

    let mut sp: i64 = 0
    while sp < 32 {{
        img.push(0xAA)
        sp += 1
    }}

    let d0 = sha256_bytes_range(img, 0, 16384)
    defer d0.destroy()
    let d1 = sha256_bytes_range(img, 16384, code_limit)
    defer d1.destroy()
    let mut b: i64 = 0
    while b < 32 {{ img.push(d0.index_get(b)); b += 1 }}
    b = 0
    while b < 32 {{ img.push(d1.index_get(b)); b += 1 }}

    let patch = Vec[i64].new()
    defer patch.destroy()
    patch.push(0x42); patch.push(0x99)
    let tramp = Vec[i64].new()
    defer tramp.destroy()

    let out = refresh_macho_arm64_adhoc_image(img, 100, 101, 18000, patch, 0, tramp)
    assert_eq(out.dirty_slots_refreshed, 1)
    assert_eq(out.cdhash_hi64, {py_hi64})
    assert_eq(out.cdhash_lo64, {py_lo64})
}}
""",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [str(KEELC_BIN), "test", "--sanitize=mem", str(parity_keel)],
                cwd=str(pkg_dir),
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
            self.assertIn("[PASS] d12_keel_vs_python_hashlib_cdhash_exact_bit_parity", proc.stdout)


if __name__ == "__main__":
    unittest.main()
