"""Regression coverage for bundled macOS sysroot symbol completeness."""

from __future__ import annotations

from pathlib import Path
import re
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import build_sysroot_stubs as stubs


class BuildSysrootStubsTests(unittest.TestCase):
    def test_windows_runtime_definitions_include_linker_dependencies(self):
        self.assertEqual(stubs.WIN32_DEFS["user32"][0], "USER32.dll")
        self.assertEqual(stubs.WIN32_DEFS["crypt32"][0], "CRYPT32.dll")
        self.assertEqual(
            set(stubs.WIN32_DEFS["user32"][1]),
            {"GetProcessWindowStation", "GetUserObjectInformationW", "MessageBoxA", "MessageBoxW"},
        )
        self.assertEqual(
            set(stubs.WIN32_DEFS["crypt32"][1]),
            {
                "CertOpenStore", "CertCloseStore", "CertEnumCertificatesInStore",
                "CertFreeCertificateContext", "CertOpenSystemStoreA", "CertOpenSystemStoreW",
            },
        )

    def test_macos_runtime_symbols_are_copied_to_all_tbd_locations(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            stubs.build_macos_sysroot(output)
            for path in (
                output / "usr/lib/libSystem.tbd",
                output / "usr/lib/libSystem.B.tbd",
                output / "libSystem.tbd",
            ):
                symbols = set(re.findall(r"(?<![A-Za-z0-9])(_[A-Za-z0-9_$]+)", path.read_text()))
                self.assertTrue(set(stubs.MACOS_RUNTIME_SYMBOLS) <= symbols, path)

