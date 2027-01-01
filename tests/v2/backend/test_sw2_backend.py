#!/usr/bin/env python3
"""Track SW2-Direct verification runner for `compiler/v2/backend/**`.

1. Compiles & executes all three Kova test suites via `/tmp/bld-053-int/kova`.
2. Validates an independent Python-constructed SDD-06 §5.4 golden AG2 wire
   fixture (SHA-256 digest, wire relocation IDs 1..15, flags == 0) through
   Kova `decode_ag2()`.
3. Dumps live emitted Mach-O ARM64 (with real `LC_CODE_SIGNATURE` + `__got`),
   ELF64 x86-64 (with `.got` and finalized pre-relocation VAs), and `/Brepro`
   unpatched PE/COFF x86-64 `.obj` binaries and validates every container with
   both Python header parsers and `llvm-readobj`.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def find_kova() -> str:
    for cand in (
        os.environ.get("KOVA_BIN"),
        "/tmp/bld-053-int/kova",
        str(ROOT / "build/kova"),
    ):
        if cand and Path(cand).is_file():
            return cand
    return shutil.which("kova") or "/tmp/bld-053-int/kova"


def find_readobj() -> str | None:
    for cand in (
        shutil.which("llvm-readobj"),
        "/opt/homebrew/opt/llvm/bin/llvm-readobj",
        "/usr/local/opt/llvm/bin/llvm-readobj",
    ):
        if cand and Path(cand).is_file():
            return cand
    return None


def kova_env() -> dict[str, str]:
    env = os.environ.copy()
    env["KOVA_SOURCE_ROOT"] = str(ROOT)
    env["KOVA_STD_DIR"] = str(ROOT / "std")
    rt = Path("/tmp/bld-053-int/libkova_rt.a")
    if rt.is_file():
        env["KOVA_RT_LIB"] = str(rt)
    return env


def build_golden_ag2_wire() -> bytes:
    """Construct a bare SDD-06 §5.4 KAG2 fixture independently in Python."""
    code = b"\xe8\x00\x00\x00\x00\xc3\x90\x90"
    atom_dg = hashlib.sha256(code).digest()
    sym_key = hashlib.sha256(b"kova.sym.v2\x00golden_fn").digest()
    abi_dg = b"\x00" * 32

    # Atom[64]: id=1, kind=Code(0), align_log2=4(16B), flags=0, off=0, fsz=8, msz=8, digest
    atom = struct.pack("<IBBHQQQ32s", 1, 0, 4, 0, 0, 8, 8, atom_dg)
    assert len(atom) == 64

    # Symbol[96]: id=10, binding=Global(1), vis_flags=0, res16=0, atom=1, res32=0, off=0, sz=8, key, abi
    sym = struct.pack("<IBBHIIQQ32s32s", 10, 1, 0, 0, 1, 0, 0, 8, sym_key, abi_dg)
    assert len(sym) == 96

    # Reloc[32]: atom=1, target=10, off=1, addend=-4, kind=8 (X64Pc32 / SDD-06 §5.6!), width=4, flags=0, pair=0
    reloc = struct.pack("<IIQqHBBI", 1, 10, 1, -4, 8, 4, 0, 0)
    assert len(reloc) == 32

    body = (
        atom
        + sym
        + reloc
        + struct.pack("<I", len(code)) + code
        + struct.pack("<I", 0)  # pc_metadata
        + struct.pack("<I", 0)  # unwind_metadata
    )
    hdr_zero = struct.pack(
        "<4sHHII32s32s32s32sIIII",
        b"KAG2", 2, 160, 3, 0,  # target=Linux x86-64, flags=0 (bare SDD-06 §5.4)
        b"\x01" * 32, b"\x02" * 32, b"\x03" * 32, b"\x00" * 32,
        1, 1, 1, 10,
    )
    assert len(hdr_zero) == 160
    dg = hashlib.sha256(hdr_zero + body).digest()
    hdr = hdr_zero[:112] + dg + hdr_zero[144:]
    return hdr + body


class TestSw2Backend(unittest.TestCase):
    def _run_kova_test(self, rel_path: str) -> None:
        proc = subprocess.run(
            [find_kova(), "test", rel_path],
            cwd=str(ROOT),
            env=kova_env(),
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"kova test {rel_path} failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )

    def test_01_atom_graph_ag2(self) -> None:
        self._run_kova_test("tests/v2/backend/test_atom_graph_ag2.kova")

    def test_02_reloc_planner_and_writable_image(self) -> None:
        self._run_kova_test("tests/v2/backend/test_reloc_planner_and_writable_image.kova")

    def test_03_inc_disk_linker_and_lld_protocol(self) -> None:
        self._run_kova_test("tests/v2/backend/test_inc_disk_linker_and_lld_protocol.kova")

    def test_04_independent_golden_ag2_wire_fixture(self) -> None:
        wire = build_golden_ag2_wire()
        byte_list = ", ".join(str(b) for b in wire)
        with tempfile.TemporaryDirectory(prefix="sw2-ag2-") as td:
            td_p = Path(td)
            src = f'''
package sw2_golden_ag2

import stage1.v2.backend.atom_graph.{{AG2_TARGET_LINUX_X86_64, RelocKind, decode_ag2}}

fn main() {{
    let buf: [{len(wire)}]u8 = [{byte_list}]
    let g = decode_ag2(buf.as_slice()) catch e {{ assert_msg(false, e.message()); return }}
    assert_eq(g.target_id, AG2_TARGET_LINUX_X86_64)
    assert_eq(g.flags, 0)
    assert_eq(g.atoms.len(), 1)
    assert_eq(g.symbols.len(), 1)
    assert_eq(g.relocations.len(), 1)
    assert(g.relocations[0].kind == RelocKind.PcRel32)
    assert_eq(g.relocations[0].addend, -4)
    assert_eq(g.entry_symbol_id, 10)
    println("GOLDEN_AG2_OK")
}}
'''
            sp = td_p / "check_golden.kova"
            sp.write_text(src, encoding="utf-8")
            proc = subprocess.run(
                [find_kova(), "run", str(sp)],
                cwd=str(ROOT),
                env=kova_env(),
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(proc.returncode, 0, f"golden AG2 failed:\n{proc.stdout}\n{proc.stderr}")
            self.assertIn("GOLDEN_AG2_OK", proc.stdout)

    def test_05_validate_emitted_macho_elf_coff_binaries(self) -> None:
        emitter_src = r'''
package sw2_dump_bins

import stage1.v2.backend.atom_graph.{
    AG2_TARGET_LINUX_X86_64, AG2_TARGET_MACOS_ARM64, AG2_TARGET_WINDOWS_X86_64,
    AtomGraph, AtomId, AtomKind, Digest256, RelocKind, SymbolBinding,
    SymbolVisibility,
}
import stage1.v2.backend.inc_disk_linker.{
    LinkOptions, MachoSigningGeometry, link_full_from_graph,
    verify_macho_codesign,
}
import stage1.v2.backend.reloc_planner.{ExternalSymAddr}
import std.collections.{Vec}
import std.fs.{write_bytes}

fn push_u32(mut v: Vec[u8], w: u32) -> void {
    v.push((w & 0xff) as u8)
    v.push(((w >> 8) & 0xff) as u8)
    v.push(((w >> 16) & 0xff) as u8)
    v.push(((w >> 24) & 0xff) as u8)
}

fn main() {
    let empty_exts: Vec[ExternalSymAddr] = Vec.new()
    let z = Digest256.zero()
    let ro: [8]u8 = [0x48, 0x65, 0x6c, 0x6c, 0x6f, 0x00, 0x00, 0x00]
    let da: [8]u8 = [1, 2, 3, 4, 5, 6, 7, 8]

    // Mach-O ARM64 (signed ad-hoc SHA-256 + GOT)
    let mut gm = AtomGraph.new(AG2_TARGET_MACOS_ARM64, z, z, z)
    let mut mc: Vec[u8] = Vec.new()
    push_u32(mc, 0x90000010) // adrp x16, :got:ext_fn
    push_u32(mc, 0xf9400210) // ldr x16, [x16, :got_lo12:ext_fn]
    push_u32(mc, 0xd65f03c0) // ret
    let _ = gm.add_atom_bytes(AtomId { raw: 1 }, AtomKind.Code, 16, 0, mc.as_slice())
    let _ = gm.add_atom_bytes(AtomId { raw: 2 }, AtomKind.Rodata, 8, 0, ro.as_slice())
    let _ = gm.add_atom_bytes(AtomId { raw: 3 }, AtomKind.Data, 8, 0, da.as_slice())
    let _ = gm.add_bss_atom(AtomId { raw: 4 }, 64, 0, 128)
    let _ = gm.add_symbol(1, "main", SymbolBinding.Global, SymbolVisibility.Default, AtomId { raw: 1 }, 0, 12, z, 0)
    let _ = gm.add_symbol(2, "msg", SymbolBinding.Local, SymbolVisibility.Hidden, AtomId { raw: 2 }, 0, 8, z, 0)
    let _ = gm.add_symbol(3, "g_data", SymbolBinding.Global, SymbolVisibility.Default, AtomId { raw: 3 }, 0, 8, z, 0)
    let _ = gm.add_symbol(4, "g_bss", SymbolBinding.Local, SymbolVisibility.Hidden, AtomId { raw: 4 }, 0, 128, z, 0)
    let _ = gm.add_symbol(5, "ext_fn", SymbolBinding.External, SymbolVisibility.Default, AtomId.none(), 0, 0, z, 0)
    let _ = gm.add_relocation(AtomId { raw: 1 }, 0, 5, RelocKind.GotLoad, 0, 1)
    let _ = gm.add_relocation(AtomId { raw: 1 }, 4, 5, RelocKind.GotLo12, 0, 1)
    gm.entry_symbol_id = 1
    let m_exts: [1]ExternalSymAddr = [ExternalSymAddr { sym_id: 5, addr: 0x100004200 }]
    let m_opts = LinkOptions.debug_macho_signed(MachoSigningGeometry.adhoc_sha256_16k())
    let rm = link_full_from_graph(gm, m_exts.as_slice(), m_opts, 0x100000000) catch { assert_msg(false, "macho"); return }
    assert((verify_macho_codesign(rm.image_bytes.as_slice()) catch { 0 }) > 0)

    // ELF64 x86-64
    let mut ge = AtomGraph.new(AG2_TARGET_LINUX_X86_64, z, z, z)
    let mut ec1: Vec[u8] = Vec.new()
    ec1.push(0xe8); push_u32(ec1, 0); ec1.push(0xc3)
    let mut ec2: Vec[u8] = Vec.new()
    ec2.push(0xb8); push_u32(ec2, 7); ec2.push(0xc3)
    let _ = ge.add_atom_bytes(AtomId { raw: 1 }, AtomKind.Code, 16, 0, ec1.as_slice())
    let _ = ge.add_atom_bytes(AtomId { raw: 2 }, AtomKind.Code, 16, 0, ec2.as_slice())
    let _ = ge.add_atom_bytes(AtomId { raw: 3 }, AtomKind.Rodata, 8, 0, ro.as_slice())
    let _ = ge.add_atom_bytes(AtomId { raw: 4 }, AtomKind.Data, 8, 0, da.as_slice())
    let _ = ge.add_bss_atom(AtomId { raw: 5 }, 64, 0, 64)
    let _ = ge.add_symbol(1, "_start", SymbolBinding.Global, SymbolVisibility.Default, AtomId { raw: 1 }, 0, 6, z, 0)
    let _ = ge.add_symbol(2, "callee_fn", SymbolBinding.Global, SymbolVisibility.Default, AtomId { raw: 2 }, 0, 6, z, 0)
    let _ = ge.add_symbol(3, "ro_msg", SymbolBinding.Local, SymbolVisibility.Hidden, AtomId { raw: 3 }, 0, 8, z, 0)
    let _ = ge.add_symbol(4, "g_data", SymbolBinding.Global, SymbolVisibility.Default, AtomId { raw: 4 }, 0, 8, z, 0)
    let _ = ge.add_symbol(5, "g_bss", SymbolBinding.Local, SymbolVisibility.Hidden, AtomId { raw: 5 }, 0, 64, z, 0)
    let _ = ge.add_relocation(AtomId { raw: 1 }, 1, 2, RelocKind.Rel32, 0, 0)
    ge.entry_symbol_id = 1
    let re = link_full_from_graph(ge, empty_exts.as_slice(), LinkOptions.debug_exe(AG2_TARGET_LINUX_X86_64), 0x400000) catch { assert_msg(false, "elf"); return }

    // COFF x86-64 (unpatched template, PcRel32 addend -4 -> 0x00000000!)
    let mut gc = AtomGraph.new(AG2_TARGET_WINDOWS_X86_64, z, z, z)
    let _ = gc.add_atom_bytes(AtomId { raw: 1 }, AtomKind.Code, 16, 0, ec1.as_slice())
    let _ = gc.add_atom_bytes(AtomId { raw: 2 }, AtomKind.Code, 16, 0, ec2.as_slice())
    let _ = gc.add_atom_bytes(AtomId { raw: 3 }, AtomKind.Rodata, 8, 0, ro.as_slice())
    let _ = gc.add_atom_bytes(AtomId { raw: 4 }, AtomKind.Data, 8, 0, da.as_slice())
    let _ = gc.add_bss_atom(AtomId { raw: 5 }, 64, 0, 64)
    let _ = gc.add_symbol(1, "main", SymbolBinding.Global, SymbolVisibility.Default, AtomId { raw: 1 }, 0, 6, z, 0)
    let _ = gc.add_symbol(2, "callee_fn", SymbolBinding.Global, SymbolVisibility.Default, AtomId { raw: 2 }, 0, 6, z, 0)
    let _ = gc.add_symbol(3, "ro_msg", SymbolBinding.Local, SymbolVisibility.Hidden, AtomId { raw: 3 }, 0, 8, z, 0)
    let _ = gc.add_symbol(4, "g_data", SymbolBinding.Global, SymbolVisibility.Default, AtomId { raw: 4 }, 0, 8, z, 0)
    let _ = gc.add_symbol(5, "g_bss", SymbolBinding.Local, SymbolVisibility.Hidden, AtomId { raw: 5 }, 0, 64, z, 0)
    let _ = gc.add_relocation(AtomId { raw: 1 }, 1, 2, RelocKind.PcRel32, -4, 0)
    gc.entry_symbol_id = 1
    let rc = link_full_from_graph(gc, empty_exts.as_slice(), LinkOptions.debug_coff_obj(), 0) catch { assert_msg(false, "coff"); return }

    write_bytes("OUT_MACHO", rm.image_bytes.as_slice()) catch { assert_msg(false, "write macho"); return }
    write_bytes("OUT_ELF", re.image_bytes.as_slice()) catch { assert_msg(false, "write elf"); return }
    write_bytes("OUT_COFF", rc.image_bytes.as_slice()) catch { assert_msg(false, "write coff"); return }
    println("DUMP_OK")
}
'''
        with tempfile.TemporaryDirectory(prefix="sw2-bins-") as td:
            td_p = Path(td)
            macho_path = td_p / "out_arm64.macho"
            elf_path = td_p / "out_x64.elf"
            coff_path = td_p / "out_x64.obj"
            src_path = td_p / "dump_bins.kova"
            src_path.write_text(
                emitter_src.replace("OUT_MACHO", macho_path.as_posix())
                .replace("OUT_ELF", elf_path.as_posix())
                .replace("OUT_COFF", coff_path.as_posix()),
                encoding="utf-8",
            )
            proc = subprocess.run(
                [find_kova(), "run", str(src_path)],
                cwd=str(ROOT),
                env=kova_env(),
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(proc.returncode, 0, f"dump failed:\n{proc.stdout}\n{proc.stderr}")
            self.assertIn("DUMP_OK", proc.stdout)

            macho = macho_path.read_bytes()
            magic, cputype, _cpusub, filetype, ncmds, sizeofcmds, _flags, _res = struct.unpack_from("<IIIIIIII", macho, 0)
            self.assertEqual(magic, 0xFEEDFACF)
            self.assertEqual(cputype, 0x0100000C)
            self.assertEqual(filetype, 2)
            self.assertEqual(ncmds, 6)  # +LC_CODE_SIGNATURE
            self.assertGreater(sizeofcmds, 0)
            # [R2 #3] Independently verify big-endian CS_CodeDirectory 0x20100 header (48 bytes)
            lc_off = 32
            sig_off = 0
            for _ in range(ncmds):
                cmd, cmdsize = struct.unpack_from("<II", macho, lc_off)
                if cmd == 0x1D:
                    sig_off, _sig_sz = struct.unpack_from("<II", macho, lc_off + 8)
                lc_off += cmdsize
            self.assertGreater(sig_off, 0)
            sb_magic, _sb_len, sb_count = struct.unpack_from(">III", macho, sig_off)
            self.assertEqual(sb_magic, 0xFADE0CC0)
            self.assertEqual(sb_count, 1)
            _slot_ty, cd_rel = struct.unpack_from(">II", macho, sig_off + 12)
            cd_off = sig_off + cd_rel
            cd_magic, _cd_len, cd_ver, cd_flags, hash_off, ident_off = struct.unpack_from(">IIIIII", macho, cd_off)
            self.assertEqual(cd_magic, 0xFADE0C02)
            self.assertEqual(cd_ver, 0x20100)
            self.assertNotEqual(cd_flags & 0x2, 0)
            self.assertGreaterEqual(ident_off, 48)
            self.assertGreater(hash_off, ident_off)
            (scatter_off,) = struct.unpack_from(">I", macho, cd_off + 44)
            self.assertEqual(scatter_off, 0)

            elf = elf_path.read_bytes()
            self.assertEqual(elf[:4], b"\x7fELF")
            self.assertEqual(elf[4], 2)
            e_type, e_machine = struct.unpack_from("<HH", elf, 16)
            self.assertEqual(e_type, 2)
            self.assertEqual(e_machine, 62)

            coff = coff_path.read_bytes()
            machine, nsec, timestamp, _symptr, nsyms, _optsz, _chars = struct.unpack_from("<HHIIIHH", coff, 0)
            self.assertEqual(machine, 0x8664)
            self.assertEqual(nsec, 4)
            self.assertEqual(timestamp, 0)
            self.assertEqual(nsyms, 5)
            # Confirm unpatched COFF reloc field (no double-relocation!)
            self.assertEqual(coff[181:185], b"\x00\x00\x00\x00")

            readobj = find_readobj()
            if readobj:
                for path, flags, must_contain in (
                    (macho_path, ["--file-headers", "--sections", "--symbols"], ["Executable (0x2)", "Arm64 (0x100000C)", "__got", "_main"]),
                    (elf_path, ["--file-headers", "--program-headers", "--sections", "--symbols"], ["Executable", "EM_X86_64", ".text", ".got", "_start", "callee_fn"]),
                    (coff_path, ["--file-headers", "--sections", "--relocations", "--symbols"], ["IMAGE_FILE_MACHINE_AMD64", "IMAGE_REL_AMD64_REL32", "callee_fn"]),
                ):
                    ro = subprocess.run([readobj, *flags, str(path)], capture_output=True, text=True, timeout=30)
                    self.assertEqual(ro.returncode, 0, f"llvm-readobj failed on {path}:\n{ro.stdout}\n{ro.stderr}")
                    for token in must_contain:
                        self.assertIn(token, ro.stdout, f"missing {token!r} in llvm-readobj output for {path}:\n{ro.stdout}")


if __name__ == "__main__":
    unittest.main()
