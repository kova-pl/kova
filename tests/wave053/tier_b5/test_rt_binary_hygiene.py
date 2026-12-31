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

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts/audit_rt_binary_hygiene.py"
FRESH_DIR = Path("/tmp/kova-052-fresh")

spec = importlib.util.spec_from_file_location("audit_rt_binary_hygiene", SCRIPT)
assert spec and spec.loader
hygiene = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hygiene)


class RtBinaryHygieneTest(unittest.TestCase):
    def test_elf_and_pe_section_parsers(self):
        elf_sample = """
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
        elf = hygiene.parse_elf_readelf_sections(elf_sample)
        self.assertEqual(elf["text"], 0x2000)
        self.assertEqual(elf["rodata"], 0x400)
        self.assertEqual(elf["tdata"], 0x100)
        self.assertEqual(elf["tbss"], 0x300)
        self.assertEqual(elf["static_tls_total"], 0x400)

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
        pe = hygiene.parse_pe_objdump_sections(pe_sample)
        self.assertEqual(pe["text"], 0x3000)
        self.assertEqual(pe["rodata"], 0x800)
        self.assertEqual(pe["tdata"], 0xC0)
        self.assertEqual(pe["static_tls_total"], 0xC0)

    def test_synthetic_seed_stub_archive_is_rejected(self):
        cc = shutil.which("cc") or shutil.which("clang")
        ar = shutil.which("ar")
        if not cc or not ar:
            self.skipTest("cc or ar unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "seed_sched_stubs.c"
            obj = Path(tmp) / "seed_sched_stubs.c.o"
            lib = Path(tmp) / "libbad.a"
            src.write_text("int keel_atomic_i64_load(void) { return 0; }\n", encoding="utf-8")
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
            self.assertIn("keel_atomic_i64_load", rep["forbidden_seed_symbols"])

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

        # Exceeding TLS budget must fail non-zero.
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
