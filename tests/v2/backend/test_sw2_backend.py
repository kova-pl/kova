#!/usr/bin/env python3
"""Track SW2-Direct verification runner for `compiler/v2/backend/**`.

1. Compiles & executes all three Kova test suites via `/tmp/bld-053-int/kova`
   (`KOVA_STD_DIR` + `KOVA_RT_LIB` + `KOVA_SOURCE_ROOT`):
   - `tests/v2/backend/test_atom_graph_ag2.kova`
   - `tests/v2/backend/test_reloc_planner_and_writable_image.kova`
   - `tests/v2/backend/test_inc_disk_linker_and_lld_protocol.kova`
2. Runs a small Kova emitter driver to dump live emitted Mach-O ARM64,
   ELF64 x86-64, and PE/COFF x86-64 binaries and validates every container
   with both Python header parsers and `llvm-readobj` (when available).
"""

from __future__ import annotations

import os
import shutil
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
BACKEND_DIR = ROOT / "compiler/v2/backend"
TESTS_DIR = ROOT / "tests/v2/backend"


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


class TestSw2Backend(unittest.TestCase):
    def _run_kova_test(self, rel_path: str) -> None:
        kova = find_kova()
        proc = subprocess.run(
            [kova, "test", rel_path],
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

    def test_04_validate_emitted_macho_elf_coff_binaries(self) -> None:
        emitter_src = r'''
package sw2_dump_bins

import stage1.v2.backend.atom_graph.{
    AG2_TARGET_LINUX_X86_64, AG2_TARGET_MACOS_ARM64, AG2_TARGET_WINDOWS_X86_64,
    AtomGraph, AtomId, AtomKind, Digest256, RelocKind, SymbolBinding,
    SymbolVisibility,
}
import stage1.v2.backend.inc_disk_linker.{
    LINK_OUT_RELOCATABLE, LinkOptions, link_full_from_graph,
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

    // Mach-O ARM64
    let mut gm = AtomGraph.new(AG2_TARGET_MACOS_ARM64, z, z, z)
    let mut mc: Vec[u8] = Vec.new()
    push_u32(mc, 0xd2800000)
    push_u32(mc, 0xd65f03c0)
    let ro: [8]u8 = [0x48, 0x65, 0x6c, 0x6c, 0x6f, 0x00, 0x00, 0x00]
    let da: [8]u8 = [1, 2, 3, 4, 5, 6, 7, 8]
    let _ = gm.add_atom_bytes(AtomId { raw: 1 }, AtomKind.Code, 16, 0, mc.as_slice())
    let _ = gm.add_atom_bytes(AtomId { raw: 2 }, AtomKind.Rodata, 8, 0, ro.as_slice())
    let _ = gm.add_atom_bytes(AtomId { raw: 3 }, AtomKind.Data, 8, 0, da.as_slice())
    let _ = gm.add_bss_atom(AtomId { raw: 4 }, 64, 0, 128)
    let _ = gm.add_symbol(1, "main", SymbolBinding.Global, SymbolVisibility.Default, AtomId { raw: 1 }, 0, 8, z, 0)
    let _ = gm.add_symbol(2, "msg", SymbolBinding.Local, SymbolVisibility.Hidden, AtomId { raw: 2 }, 0, 8, z, 0)
    let _ = gm.add_symbol(3, "g_data", SymbolBinding.Global, SymbolVisibility.Default, AtomId { raw: 3 }, 0, 8, z, 0)
    let _ = gm.add_symbol(4, "g_bss", SymbolBinding.Local, SymbolVisibility.Hidden, AtomId { raw: 4 }, 0, 128, z, 0)
    gm.entry_symbol_id = 1
    let rm = link_full_from_graph(gm, empty_exts.as_slice(), LinkOptions.debug_exe(AG2_TARGET_MACOS_ARM64), 0x100000000) catch { assert_msg(false, "macho"); return }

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

    // COFF x86-64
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
    let _ = gc.add_relocation(AtomId { raw: 1 }, 1, 2, RelocKind.Rel32, 0, 0)
    gc.entry_symbol_id = 1
    let mut opt_c = LinkOptions.debug_exe(AG2_TARGET_WINDOWS_X86_64)
    opt_c.output_kind = LINK_OUT_RELOCATABLE
    let rc = link_full_from_graph(gc, empty_exts.as_slice(), opt_c, 0x140000000) catch { assert_msg(false, "coff"); return }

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
                emitter_src.replace("OUT_MACHO", str(macho_path))
                .replace("OUT_ELF", str(elf_path))
                .replace("OUT_COFF", str(coff_path)),
                encoding="utf-8",
            )
            kova = find_kova()
            proc = subprocess.run(
                [kova, "run", str(src_path)],
                cwd=str(ROOT),
                env=kova_env(),
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(proc.returncode, 0, f"dump failed:\n{proc.stdout}\n{proc.stderr}")
            self.assertIn("DUMP_OK", proc.stdout)

            # Pure-Python header validation
            macho = macho_path.read_bytes()
            magic, cputype, _cpusub, filetype, ncmds, sizeofcmds, _flags, _res = struct.unpack_from("<IIIIIIII", macho, 0)
            self.assertEqual(magic, 0xFEEDFACF)
            self.assertEqual(cputype, 0x0100000C)
            self.assertEqual(filetype, 2)  # MH_EXECUTE
            self.assertEqual(ncmds, 5)
            self.assertGreater(sizeofcmds, 0)

            elf = elf_path.read_bytes()
            self.assertEqual(elf[:4], b"\x7fELF")
            self.assertEqual(elf[4], 2)  # ELFCLASS64
            e_type, e_machine = struct.unpack_from("<HH", elf, 16)
            self.assertEqual(e_type, 2)   # ET_EXEC
            self.assertEqual(e_machine, 62)  # EM_X86_64

            coff = coff_path.read_bytes()
            machine, nsec, timestamp, _symptr, nsyms, _optsz, _chars = struct.unpack_from("<HHIIIHH", coff, 0)
            self.assertEqual(machine, 0x8664)
            self.assertEqual(nsec, 4)
            self.assertEqual(timestamp, 0)  # /Brepro
            self.assertEqual(nsyms, 5)

            # Optional `llvm-readobj` full structural verification
            readobj = find_readobj()
            if readobj:
                for path, flags, must_contain in (
                    (macho_path, ["--file-headers", "--sections", "--symbols"], ["Executable (0x2)", "Arm64 (0x100000C)", "_main"]),
                    (elf_path, ["--file-headers", "--program-headers", "--sections", "--symbols"], ["Executable", "EM_X86_64", ".text", "_start", "callee_fn"]),
                    (coff_path, ["--file-headers", "--sections", "--relocations", "--symbols"], ["IMAGE_FILE_MACHINE_AMD64", "IMAGE_REL_AMD64_REL32", "callee_fn"]),
                ):
                    ro = subprocess.run(
                        [readobj, *flags, str(path)],
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    self.assertEqual(ro.returncode, 0, f"llvm-readobj failed on {path}:\n{ro.stdout}\n{ro.stderr}")
                    for token in must_contain:
                        self.assertIn(token, ro.stdout, f"missing {token!r} in llvm-readobj output for {path}:\n{ro.stdout}")


if __name__ == "__main__":
    unittest.main()
