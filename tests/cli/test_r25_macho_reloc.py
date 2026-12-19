"""Regression tests for Mach-O ARM64 24-bit relocation addend and symbol index bounds (PR-07)."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


KOVA_HARNESS = r'''
import stage1.direct_aarch64.arm64_obj.{
    macho_compact_unwind_reloc, macho_reloc_pair, serialize_arm64_object,
}
import stage1.direct_common.direct_obj.{
    ObjRelocEntry, ObjRelocKind, ObjUnit,
}
import stage1.direct_common.direct_types.{DirectError, DirectTarget}
import stage1.storage.bytes.{DomainBytes}
import std.fmt.{fmt_i64}
import std.text.{byte_at, byte_len}

fn str_contains(haystack: String, needle: String) -> bool {
    let hlen = byte_len(haystack)
    let nlen = byte_len(needle)
    if nlen == 0 { return true }
    if nlen > hlen { return false }
    let limit = hlen - nlen + 1
    for i in 0..limit {
        let mut matched = true
        for j in 0..nlen {
            if byte_at(haystack, i + j) != byte_at(needle, j) {
                matched = false
                break
            }
        }
        if matched { return true }
    }
    return false
}

fn read_u32_le(buf: DomainBytes, off: i64) -> Result[u64, String] {
    let b0 = match buf.at(off) { Some(v) => builtin.to[u64](v), None => { return Err("read_u32_le oob 0") } }
    let b1 = match buf.at(off + 1) { Some(v) => builtin.to[u64](v), None => { return Err("read_u32_le oob 1") } }
    let b2 = match buf.at(off + 2) { Some(v) => builtin.to[u64](v), None => { return Err("read_u32_le oob 2") } }
    let b3 = match buf.at(off + 3) { Some(v) => builtin.to[u64](v), None => { return Err("read_u32_le oob 3") } }
    return Ok(b0 | (b1 << 8) | (b2 << 16) | (b3 << 24))
}

fn expect_encode_err(label: String, err: DirectError, needle: String) -> Result[void, String] {
    match err {
        DirectError.Encode(msg) => {
            if !str_contains(msg, needle) {
                return Err(label + ": expected '" + needle + "' in Encode error, got '" + msg + "'")
            }
            return Ok(void)
        },
        _ => {
            return Err(label + ": expected DirectError.Encode, got " + err.message())
        },
    }
}

fn make_unit_with_reloc(kind: ObjRelocKind, addend: i64) -> Result[ObjUnit, String] {
    let unit = ObjUnit.create() catch err { return Err("ObjUnit.create: " + err.message()) }
    for _ in 0..8 {
        unit.text.push_byte(0) catch { unit.destroy(); return Err("oom text") }
    }
    let _ = unit.define_func("caller", true, 0, 8)
    let sym = unit.intern_sym("ext_target")
    unit.text_relocs.push(ObjRelocEntry {
        offset: 0,
        sym_id: sym,
        kind: kind,
        addend: addend,
    })
    return Ok(unit)
}

fn check_pair_ok_addend(label: String, kind: ObjRelocKind, primary_flags: u64, addend: i64, expected_add24: u64) -> Result[void, String] {
    let out = DomainBytes.try_with_capacity(32) catch { return Err(label + ": oom") }
    defer out.drop()
    let rel = ObjRelocEntry { offset: 12, sym_id: 0, kind: kind, addend: addend }
    let n = macho_reloc_pair(rel, 5, out) catch err {
        return Err(label + ": unexpected error: " + err.message())
    }
    if n != 2 || out.len() != 16 {
        return Err(label + ": expected 2 relocs / 16 bytes, got n=" + fmt_i64(n) + " len=" + fmt_i64(out.len()))
    }
    let off0 = read_u32_le(out, 0)?
    let info0 = read_u32_le(out, 4)?
    let off1 = read_u32_le(out, 8)?
    let info1 = read_u32_le(out, 12)?
    let exp_add = expected_add24 | (2 << 25) | (10 << 28)
    let exp_pri = 5 | primary_flags
    if off0 != 12 || info0 != exp_add {
        return Err(label + ": ADDEND record mismatch")
    }
    if off1 != 12 || info1 != exp_pri {
        return Err(label + ": primary relocation record mismatch")
    }
    return Ok(void)
}

fn check_pair_err_addend(label: String, kind: ObjRelocKind, addend: i64) -> Result[void, String] {
    let out = DomainBytes.try_with_capacity(32) catch { return Err(label + ": oom") }
    defer out.drop()
    let rel = ObjRelocEntry { offset: 12, sym_id: 0, kind: kind, addend: addend }
    match macho_reloc_pair(rel, 5, out) {
        Ok(_) => { return Err(label + ": expected Err for out-of-range addend") },
        Err(err) => { expect_encode_err(label, err, "addend")? },
    }
    if out.len() != 0 {
        return Err(label + ": partial relocation bytes written on error: " + fmt_i64(out.len()))
    }
    return Ok(void)
}

fn check_serialize_macho_addend(label: String, kind: ObjRelocKind, addend: i64, expect_ok: bool) -> Result[void, String] {
    let unit = make_unit_with_reloc(kind, addend)?
    defer unit.destroy()
    match serialize_arm64_object(DirectTarget.MacOsArm64, unit, "r25_macho_reloc.kova") {
        Ok(obj) => {
            defer obj.drop()
            if !expect_ok {
                return Err(label + ": expected Mach-O serialize Err")
            }
            let magic = read_u32_le(obj, 0)?
            if magic != 0xfeedfacf {
                return Err(label + ": unexpected Mach-O magic")
            }
            return Ok(void)
        },
        Err(err) => {
            if expect_ok {
                return Err(label + ": unexpected Mach-O serialize Err: " + err.message())
            }
            return expect_encode_err(label, err, "addend")
        },
    }
}

fn test_page21_addend_bounds() -> Result[void, String] {
    let page21_flags: u64 = builtin.bitcast[u64]((1 << 24) | (2 << 25) | (1 << 27) | (3 << 28))
    check_pair_err_addend("page21_-8388609", ObjRelocKind.Arm64Page21, -8388609)?
    check_pair_ok_addend("page21_-8388608", ObjRelocKind.Arm64Page21, page21_flags, -8388608, 0x00800000)?
    check_pair_ok_addend("page21_8388607", ObjRelocKind.Arm64Page21, page21_flags, 8388607, 0x007fffff)?
    check_pair_err_addend("page21_8388608", ObjRelocKind.Arm64Page21, 8388608)?

    check_serialize_macho_addend("macho_page21_-8388609", ObjRelocKind.Arm64Page21, -8388609, false)?
    check_serialize_macho_addend("macho_page21_-8388608", ObjRelocKind.Arm64Page21, -8388608, true)?
    check_serialize_macho_addend("macho_page21_8388607", ObjRelocKind.Arm64Page21, 8388607, true)?
    check_serialize_macho_addend("macho_page21_8388608", ObjRelocKind.Arm64Page21, 8388608, false)?
    return Ok(void)
}

fn test_pageoff12_addend_bounds() -> Result[void, String] {
    let pageoff12_flags: u64 = builtin.bitcast[u64]((0 << 24) | (2 << 25) | (1 << 27) | (4 << 28))
    check_pair_err_addend("pageoff12_-8388609", ObjRelocKind.Arm64PageOff12, -8388609)?
    check_pair_ok_addend("pageoff12_-8388608", ObjRelocKind.Arm64PageOff12, pageoff12_flags, -8388608, 0x00800000)?
    check_pair_ok_addend("pageoff12_8388607", ObjRelocKind.Arm64PageOff12, pageoff12_flags, 8388607, 0x007fffff)?
    check_pair_err_addend("pageoff12_8388608", ObjRelocKind.Arm64PageOff12, 8388608)?

    check_serialize_macho_addend("macho_pageoff12_-8388609", ObjRelocKind.Arm64PageOff12, -8388609, false)?
    check_serialize_macho_addend("macho_pageoff12_-8388608", ObjRelocKind.Arm64PageOff12, -8388608, true)?
    check_serialize_macho_addend("macho_pageoff12_8388607", ObjRelocKind.Arm64PageOff12, 8388607, true)?
    check_serialize_macho_addend("macho_pageoff12_8388608", ObjRelocKind.Arm64PageOff12, 8388608, false)?
    return Ok(void)
}

fn test_symbol_index_bounds() -> Result[void, String] {
    let max_sym: u32 = 0x00ffffff
    let oob_sym: u32 = 0x01000000

    // Max valid 24-bit symbol index with ADDEND + Page21 pair.
    let ok_out = DomainBytes.try_with_capacity(32) catch { return Err("sym_max: oom") }
    defer ok_out.drop()
    let rel_page21 = ObjRelocEntry { offset: 16, sym_id: 0, kind: ObjRelocKind.Arm64Page21, addend: 4 }
    let n = macho_reloc_pair(rel_page21, max_sym, ok_out) catch err {
        return Err("sym_max_page21: unexpected err: " + err.message())
    }
    if n != 2 || ok_out.len() != 16 {
        return Err("sym_max_page21: expected 2 relocs / 16 bytes")
    }
    let add_info = read_u32_le(ok_out, 4)?
    let pri_info = read_u32_le(ok_out, 12)?
    if add_info != builtin.bitcast[u64](4 | (2 << 25) | (10 << 28)) {
        return Err("sym_max_page21: ADDEND info mismatch")
    }
    let exp_pri: u64 = builtin.bitcast[u64](0x00ffffff | (1 << 24) | (2 << 25) | (1 << 27) | (3 << 28))
    if pri_info != exp_pri {
        return Err("sym_max_page21: primary info mismatch")
    }

    // Out-of-range symbol index must fail BEFORE emitting the ADDEND record (0 bytes written).
    let bad_out = DomainBytes.try_with_capacity(32) catch { return Err("sym_oob: oom") }
    defer bad_out.drop()
    match macho_reloc_pair(rel_page21, oob_sym, bad_out) {
        Ok(_) => { return Err("sym_oob_page21: expected Err for symbol index 0x01000000") },
        Err(err) => { expect_encode_err("sym_oob_page21", err, "symbol index")? },
    }
    if bad_out.len() != 0 {
        return Err("sym_oob_page21: wrote partial bytes before symbol index check: " + fmt_i64(bad_out.len()))
    }

    // Also verify out-of-range symbol index on Branch26 without addend.
    let rel_br = ObjRelocEntry { offset: 8, sym_id: 0, kind: ObjRelocKind.Arm64Branch26, addend: 0 }
    match macho_reloc_pair(rel_br, oob_sym, bad_out) {
        Ok(_) => { return Err("sym_oob_branch26: expected Err") },
        Err(err) => { expect_encode_err("sym_oob_branch26", err, "symbol index")? },
    }
    if bad_out.len() != 0 {
        return Err("sym_oob_branch26: wrote bytes on error")
    }
    return Ok(void)
}

fn test_compact_unwind_symbol_index_bounds() -> Result[void, String] {
    let max_sym: u32 = 0x00ffffff
    let oob_sym: u32 = 0x01000000

    let ok_out = DomainBytes.try_with_capacity(16) catch { return Err("unwind_max: oom") }
    defer ok_out.drop()
    macho_compact_unwind_reloc(64, max_sym, ok_out) catch err {
        return Err("unwind_max: unexpected err: " + err.message())
    }
    if ok_out.len() != 8 {
        return Err("unwind_max: expected 8 bytes")
    }
    let off = read_u32_le(ok_out, 0)?
    let info = read_u32_le(ok_out, 4)?
    if off != 64 || info != 0x0effffff {
        return Err("unwind_max: encoded bytes mismatch")
    }

    let bad_out = DomainBytes.try_with_capacity(16) catch { return Err("unwind_oob: oom") }
    defer bad_out.drop()
    match macho_compact_unwind_reloc(64, oob_sym, bad_out) {
        Ok(_) => { return Err("unwind_oob: expected Err for symbol index 0x01000000") },
        Err(err) => { expect_encode_err("unwind_oob", err, "symbol index")? },
    }
    if bad_out.len() != 0 {
        return Err("unwind_oob: wrote bytes on error")
    }
    return Ok(void)
}

fn test_abs64_and_elf64_large_addends() -> Result[void, String] {
    // Abs64 uses an in-place addend, so signed24 limits must NOT reject large addends.
    let out = DomainBytes.try_with_capacity(16) catch { return Err("abs64: oom") }
    defer out.drop()
    let rel_abs = ObjRelocEntry { offset: 0, sym_id: 0, kind: ObjRelocKind.Abs64, addend: 16777216 }
    let n = macho_reloc_pair(rel_abs, 3, out) catch err {
        return Err("abs64_pair: unexpected err: " + err.message())
    }
    if n != 1 || out.len() != 8 {
        return Err("abs64_pair: expected 1 reloc / 8 bytes")
    }

    check_serialize_macho_addend("macho_abs64_pos", ObjRelocKind.Abs64, 16777216, true)?
    check_serialize_macho_addend("macho_abs64_neg", ObjRelocKind.Abs64, -16777216, true)?

    // ELF64 RELA preserves full 64-bit signed addends on Page21, PageOff12, and Abs64.
    let u_p21 = make_unit_with_reloc(ObjRelocKind.Arm64Page21, 16777216)?
    defer u_p21.destroy()
    let elf_p21 = serialize_arm64_object(DirectTarget.LinuxAarch64, u_p21, "r25_elf.kova") catch err {
        return Err("elf_page21_large: unexpected err: " + err.message())
    }
    defer elf_p21.drop()
    let magic_p21 = read_u32_le(elf_p21, 0)?
    if magic_p21 != 0x464c457f {
        return Err("elf_page21_large: unexpected ELF magic")
    }

    let u_p12 = make_unit_with_reloc(ObjRelocKind.Arm64PageOff12, -16777216)?
    defer u_p12.destroy()
    let elf_p12 = serialize_arm64_object(DirectTarget.LinuxAarch64, u_p12, "r25_elf.kova") catch err {
        return Err("elf_pageoff12_large: unexpected err: " + err.message())
    }
    defer elf_p12.drop()
    let magic_p12 = read_u32_le(elf_p12, 0)?
    if magic_p12 != 0x464c457f {
        return Err("elf_pageoff12_large: unexpected ELF magic")
    }

    let u_abs = make_unit_with_reloc(ObjRelocKind.Abs64, 4886718345)?
    defer u_abs.destroy()
    let elf_abs = serialize_arm64_object(DirectTarget.LinuxAarch64, u_abs, "r25_elf.kova") catch err {
        return Err("elf_abs64_large: unexpected err: " + err.message())
    }
    defer elf_abs.drop()
    let magic_abs = read_u32_le(elf_abs, 0)?
    if magic_abs != 0x464c457f {
        return Err("elf_abs64_large: unexpected ELF magic")
    }
    return Ok(void)
}

fn check() -> Result[void, String] {
    test_page21_addend_bounds()?
    test_pageoff12_addend_bounds()?
    test_symbol_index_bounds()?
    test_compact_unwind_symbol_index_bounds()?
    test_abs64_and_elf64_large_addends()?
    return Ok(void)
}

fn main() -> i64 {
    check() catch err {
        println(err)
        return 1
    }
    println("r25_macho_reloc_ok")
    return 0
}
'''


class MachoRelocBoundsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="kova-r25-macho-reloc-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_macho_reloc_24bit_bounds(self):
        case_dir = Path(tempfile.mkdtemp(prefix="macho-reloc-", dir=self.root))
        src = case_dir / "main.kova"
        src.write_text(KOVA_HARNESS, encoding="utf-8")
        exe_name = "r25_macho_reloc.exe" if os.name == "nt" else "r25_macho_reloc"
        exe = case_dir / exe_name
        cache = tempfile.mkdtemp(prefix="cache-", dir=case_dir)
        env = dict(
            os.environ,
            KEEL_SOURCE_ROOT=str(ROOT),
            KOVA_GLOBAL_CACHE_DIR=cache,
            KEEL_GLOBAL_CACHE_DIR=cache,
            KOVA_LOCAL_CACHE_DIR=cache,
            KEEL_LOCAL_CACHE_DIR=cache,
        )
        build = subprocess.run(
            [str(KOVA), "build", "--opt=0", str(src), "-o", str(exe), f"--global-cache-dir={cache}"],
            capture_output=True,
            text=True,
            env=env,
            timeout=240,
        )
        self.assertEqual(
            build.returncode,
            0,
            f"build failed:\nstdout:\n{build.stdout}\nstderr:\n{build.stderr}",
        )
        run = subprocess.run([str(exe)], capture_output=True, text=True, timeout=120)
        self.assertEqual(
            run.returncode,
            0,
            f"harness failed:\nstdout:\n{run.stdout}\nstderr:\n{run.stderr}",
        )
        self.assertEqual(run.stdout.replace("\r\n", "\n").strip(), "r25_macho_reloc_ok")


if __name__ == "__main__":
    unittest.main()
