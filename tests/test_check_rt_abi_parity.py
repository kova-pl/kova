import contextlib
import io
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import check_rt_abi_parity as parity


class ParityTests(unittest.TestCase):
    def test_nm_global_definitions(self):
        output = """archive.a[first.o]:
function T 0 1
variable D 0 1
zero B 0 1
constant R 0 1
weak W 0 1
unique u 0 1
common C 0 1
local t 0 1
external U
weak_undefined w
archive.a[second.o]:
second S 0 1
"""
        self.assertEqual(set(parity.nm_definitions(output)), {
            "function", "variable", "zero", "constant", "weak", "unique", "common", "second",
        })

    def test_dumpbin_global_definitions(self):
        output = """00A 00000000 SECT3 notype () External | _function@8
00B 00000000 SECT3 notype Static | local
00C 00000000 UNDEF notype () External | missing
00D 00000004 UNDEF notype External | common
00E 00000000 UNDEF notype WeakExternal | weak_reference
"""
        self.assertEqual(list(parity.dumpbin_definitions(output)), ["_function@8", "common"])

    def test_platform_normalization(self):
        for fmt, decorated, name in (
            ("macho", "_function", "function"),
            ("macho", "__abi_private", "_abi_private"),
            ("", "_abi_private", "_abi_private"),
            ("coff", "_abi_private", "_abi_private"),
            ("coff-x86", "_function@8", "function"),
            ("coff-x86", "@function@8", "function"),
            ("coff", "function@@16", "function"),
        ):
            with self.subTest(fmt=fmt, decorated=decorated):
                self.assertEqual(parity.normalize(decorated, fmt), name)

    def test_audit_counts_files_and_unterminated_lines(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name, content in {
                "runtime/native/a.c": b"// line\n\n",
                "runtime/native/private.h": b"",
                "runtime/abi/include/keel/runtime/public.h": b"last line",
                "runtime/obs/wire.keel": b"one\r\ntwo\r\n",
                "std/ignored.keel": b"ignored\n",
            }.items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                parity.audit_runtime_loc(root)
            self.assertEqual(output.getvalue().split(), [
                "2", "runtime/native/a.c", "2", "C", "sources", "total",
                "1", "runtime/abi/include/keel/runtime/public.h", "0", "runtime/native/private.h",
                "1", "C", "headers", "total", "2", "runtime/obs/wire.keel",
                "2", "Kova", "sources", "total", "3", "C", "runtime", "total",
            ])

    def test_cli_with_objects_and_archive(self):
        cc = shutil.which("cc") or shutil.which("clang")
        ar = shutil.which("ar") or shutil.which("llvm-ar")
        if not (cc and ar and (shutil.which("nm") or shutil.which("llvm-nm"))):
            self.skipTest("requires a GCC-style C compiler, ar and nm")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name, code in (
                ("baseline", "int data = 1; int old(void) { return 0; }"),
                ("functions", "extern int outside(void); int added(void) { return outside(); }"),
                ("data", "int data = 6;"),
            ):
                source = root / f"{name}.c"
                source.write_text(code, encoding="utf-8")
                subprocess.run([cc, "-c", source, "-o", root / f"{name}.o"], check=True)
            archive = root / "with spaces.a"
            subprocess.run([ar, "rcs", archive, root / "functions.o"], check=True)
            manifest = root / "exceptions.json"
            manifest.write_text('{"allow_missing": ["old"]}', encoding="utf-8")
            command = [
                sys.executable, parity.__file__, "--baseline-obj", root / "baseline.o",
                "--candidate-obj", archive, root / "data.o",
            ]

            def run(*args):
                return subprocess.run([*command, *args], capture_output=True, text=True)

            missing = run()
            self.assertEqual(missing.returncode, 1, missing.stderr)
            self.assertEqual(missing.stdout.splitlines(), ["Missing: old", "Extra: added"])
            extra = run("--manifest", manifest)
            self.assertEqual(extra.returncode, 0, extra.stderr)
            self.assertIn("Extra: added", extra.stdout)
            self.assertEqual(run("--manifest", manifest, "--strict-extra").returncode, 1)
            allowed = run("--manifest", manifest, "--strict-extra", "--allow-extra", "added")
            self.assertEqual(allowed.returncode, 0, allowed.stderr)
            self.assertNotIn("Extra:", allowed.stdout)
            self.assertEqual(run("--allow-missing", "old").returncode, 0)
            manifest.write_text('{"allow_missing": "old"}', encoding="utf-8")
            self.assertEqual(run("--manifest", manifest).returncode, 2)


if __name__ == "__main__":
    unittest.main()
