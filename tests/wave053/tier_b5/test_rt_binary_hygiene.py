#!/usr/bin/env python3
"""Tests for runtime binary hygiene audit (seed_sched_stubs leak + TLS/section budgets)."""

import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts/audit_rt_binary_hygiene.py"
FRESH_DIR = Path("/tmp/kova-052-fresh")

spec = importlib.util.spec_from_file_location("audit_rt_binary_hygiene", SCRIPT)
assert spec and spec.loader
hygiene = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hygiene)


def _ar_entry(name: bytes, body: bytes) -> bytes:
    header = (
        f"{name.decode('ascii'):<16}"
        f"{'0':<12}{'0':<6}{'0':<6}{'100644':<8}"
        f"{len(body):<10}`\n"
    ).encode("ascii")
    pad = b"\n" if (len(body) % 2) else b""
    return header + body + pad


class RtBinaryHygieneTest(unittest.TestCase):
    def test_elf_readelf_objdump_and_pe_section_parsers(self):
        elf_readelf = """
Section Headers:
  [Nr] Name              Type            Address          Off    Size   ES Flg Lk Inf Al
  [ 0]                   NULL            0000000000000000 000000 000000 00      0   0  0
  [ 1] .text             PROGBITS        0000000000401000 001000 002000 00  AX  0   0 16
  [ 2] .rodata           PROGBITS        0000000000403000 003000 000400 00   A  0   0  8
  [ 3] .tdata            PROGBITS        0000000000404000 004000 000100 00 WAT  0   0  8
  [ 4] .tbss             NOBITS          0000000000404100 004100 000300 00 WAT  0   0  8
  [ 5] .data             PROGBITS        0000000000405000 004100 000200 00  WA  0   0  8
  [ 6] .bss              NOBITS          0000000000405200 004300 000500 00  WA  0   0  8
"""
        elf, count = hygiene.parse_elf_readelf_sections(elf_readelf)
        self.assertEqual(count, 6)
        self.assertEqual(elf["text"], 0x2000)
        self.assertEqual(elf["rodata"], 0x400)
        self.assertEqual(elf["tdata"], 0x100)
        self.assertEqual(elf["tbss"], 0x300)
        self.assertEqual(elf["static_tls_total"], 0x400)

        elf_objdump = """
Sections:
Idx Name          Size      VMA               LMA               File off  Algn
  0 .text         00001200  0000000000401000  0000000000401000  00001000  2**4
  1 .rodata       00000500  0000000000402200  0000000000402200  00002200  2**3
  2 .tdata        000000c0  0000000000403000  0000000000403000  00003000  2**3
  3 .tbss         00000240  00000000004030c0  00000000004030c0  000030c0  2**3
  4 .data         00000100  0000000000404000  0000000000404000  000030c0  2**3
  5 .bss          00000800  0000000000404100  0000000000404100  000031c0  2**3
"""
        eod, eod_count = hygiene.parse_elf_objdump_sections(elf_objdump)
        self.assertEqual(eod_count, 6)
        self.assertEqual(eod["text"], 0x1200)
        self.assertEqual(eod["rodata"], 0x500)
        self.assertEqual(eod["tdata"], 0xC0)
        self.assertEqual(eod["tbss"], 0x240)
        self.assertEqual(eod["static_tls_total"], 0x300)

        pe_sample = """
Sections:
Idx Name          Size     VMA              Type
  0 .text         00003000 0000000140001000 TEXT
  1 .rdata        00000800 0000000140004000 DATA
  2 .data         00000200 0000000140005000 DATA
  3 .tls$         00000080 0000000140006000 DATA
  4 .tls$ZZZ      00000040 0000000140006080 DATA
  5 .bss          00000400 0000000140007000 BSS
"""
        pe, pe_count = hygiene.parse_pe_objdump_sections(pe_sample)
        self.assertEqual(pe_count, 6)
        self.assertEqual(pe["text"], 0x3000)
        self.assertEqual(pe["rodata"], 0x800)
        self.assertEqual(pe["tdata"], 0xC0)
        self.assertEqual(pe["static_tls_total"], 0xC0)

    def test_gnu_and_bsd_ar_long_member_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            # GNU ar: // string table + /<offset> references (both paths > 16 bytes)
            gnu_strtab = b"very_long_production_member_name.c.o/\nbuild/bootstrap/seed_sched_stubs.c.o/\n"
            off_second = gnu_strtab.index(b"build/bootstrap/seed_sched_stubs.c.o")
            gnu_ar = Path(tmp) / "gnu.a"
            gnu_ar.write_bytes(
                b"!<arch>\n"
                + _ar_entry(b"//", gnu_strtab)
                + _ar_entry(b"/0", b"dummy1")
                + _ar_entry(f"/{off_second}".encode("ascii"), b"dummy2")
            )
            self.assertEqual(
                hygiene.read_ar_members(gnu_ar),
                ["very_long_production_member_name.c.o", "build/bootstrap/seed_sched_stubs.c.o"],
            )

            # BSD ar: #1/<len> inline extended member names
            bsd_name1 = b"very_long_production_member_name.c.o\x00\x00\x00\x00"
            bsd_name2 = b"seed_sched_stubs.c.o\x00\x00\x00\x00"
            bsd_ar = Path(tmp) / "bsd.a"
            bsd_ar.write_bytes(
                b"!<arch>\n"
                + _ar_entry(f"#1/{len(bsd_name1)}".encode("ascii"), bsd_name1 + b"dummy1")
                + _ar_entry(f"#1/{len(bsd_name2)}".encode("ascii"), bsd_name2 + b"dummy2")
            )
            self.assertEqual(
                hygiene.read_ar_members(bsd_ar),
                ["very_long_production_member_name.c.o", "seed_sched_stubs.c.o"],
            )

            # Both must be flagged as forbidden seed_sched_stubs archive members.
            with mock.patch.object(hygiene, "collect_symbols_and_sizes", return_value=(set(), {})):
                for archive in (gnu_ar, bsd_ar):
                    rep = hygiene.audit_artifact(archive, max_static_tls_bytes=16384)
                    self.assertFalse(rep["ok"], msg=f"expected {archive} to fail")
                    self.assertTrue(rep["seed_stub_members"])

    def test_legitimate_atomic_exports_pass(self):
        cc = shutil.which("cc") or shutil.which("clang")
        ar = shutil.which("ar")
        if not cc or not ar:
            self.skipTest("cc or ar unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "c_abi_exports.c"
            obj = Path(tmp) / "coro_c_abi_exports.o"
            lib = Path(tmp) / "libprod_ok.a"
            src.write_text(
                "long long keel_atomic_i64_load(void* p, int o) { (void)p; (void)o; return 0; }\n"
                "void keel_atomic_i64_store(void* p, long long v, int o) { (void)p; (void)v; (void)o; }\n"
                "long long keel_atomic_i64_fetch_add(void* p, long long d, int o) { (void)p; (void)d; (void)o; return 0; }\n",
                encoding="utf-8",
            )
            subprocess.run([cc, "-c", str(src), "-o", str(obj)], check=True)
            subprocess.run([ar, "rcs", str(lib), str(obj)], check=True)

            proc = subprocess.run(
                [sys.executable, "-B", str(SCRIPT), str(lib)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
            data = json.loads(proc.stdout)
            self.assertTrue(data["ok"])
            self.assertEqual(data["artifacts"][0]["forbidden_seed_symbols"], [])

    def test_synthetic_seed_stub_archive_is_rejected(self):
        cc = shutil.which("cc") or shutil.which("clang")
        ar = shutil.which("ar")
        if not cc or not ar:
            self.skipTest("cc or ar unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "seed_sched_stubs.c"
            obj = Path(tmp) / "seed_sched_stubs.c.o"
            lib = Path(tmp) / "libbad.a"
            src.write_text("void keel_fn_keel_vthread_entry(long long e, long long a) { (void)e; (void)a; }\n", encoding="utf-8")
            subprocess.run([cc, "-c", str(src), "-o", str(obj)], check=True)
            subprocess.run([ar, "rcs", str(lib), str(obj)], check=True)

            proc = subprocess.run(
                [sys.executable, "-B", str(SCRIPT), str(lib)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 1)
            data = json.loads(proc.stdout)
            self.assertFalse(data["ok"])
            rep = data["artifacts"][0]
            self.assertIn("seed_sched_stubs.c.o", rep["seed_stub_members"])
            self.assertIn("keel_fn_keel_vthread_entry", rep["forbidden_seed_symbols"])

    def test_section_inspection_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_elf = Path(tmp) / "fake.elf"
            fake_elf.write_bytes(b"\x7fELF" + b"\x00" * 60)

            # Missing tools must fail closed (never report 0 TLS and pass).
            with mock.patch.object(hygiene.shutil, "which", return_value=None):
                with mock.patch.object(hygiene, "collect_symbols_and_sizes", return_value=(set(), {})):
                    rep = hygiene.audit_artifact(fake_elf, max_static_tls_bytes=16384)
                    self.assertFalse(rep["ok"])
                    self.assertTrue(any("section inspection failed" in v for v in rep["violations"]))

            # Unparseable output must also fail closed.
            fake_proc = subprocess.CompletedProcess(args=["readelf"], returncode=0, stdout="garbage\n", stderr="")
            with mock.patch.object(hygiene.shutil, "which", return_value="/usr/bin/readelf"):
                with mock.patch.object(hygiene.subprocess, "run", return_value=fake_proc):
                    with mock.patch.object(hygiene, "collect_symbols_and_sizes", return_value=(set(), {})):
                        rep = hygiene.audit_artifact(fake_elf, max_static_tls_bytes=16384)
                        self.assertFalse(rep["ok"])
                        self.assertTrue(any("unparseable" in v for v in rep["violations"]))

    def test_production_kova_and_archive_if_present(self):
        kova = FRESH_DIR / "kova"
        rt_a = FRESH_DIR / "libkova_rt.a"
        seed_a = FRESH_DIR / "libkeel_bootstrap_wait_core.a"
        if not kova.is_file() or not rt_a.is_file():
            self.skipTest("/tmp/kova-052-fresh artifacts not available")

        proc = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), str(rt_a), str(kova), "--max-static-tls-bytes", "16384"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        data = json.loads(proc.stdout)
        self.assertTrue(data["ok"])
        kova_rep = data["artifacts"][1]
        self.assertGreater(kova_rep["sections"]["text"], 0)
        self.assertGreater(kova_rep["sections"]["static_tls_total"], 0)
        self.assertLessEqual(kova_rep["sections"]["static_tls_total"], 16384)

        tight = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), str(kova), "--max-static-tls-bytes", "64"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(tight.returncode, 1)
        self.assertIn("exceeds hard budget", tight.stdout)

        if seed_a.is_file():
            seed_proc = subprocess.run(
                [sys.executable, "-B", str(SCRIPT), str(seed_a)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(seed_proc.returncode, 1)
            seed_data = json.loads(seed_proc.stdout)
            self.assertTrue(seed_data["artifacts"][0]["seed_stub_members"])


if __name__ == "__main__":
    unittest.main()
