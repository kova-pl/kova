"""Differential fixtures for RFC 0032. Run with KOVA_BIN pointing at the CLI."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


TOOLS = "package tools\npub fn parse() -> i64 { return 40 }\npub fn two() -> i64 { return 2 }\n"
EXTRAS = "package extras\npub fn parse() -> i64 { return 2 }\n"
SIBLING = "package app\nfn local() -> i64 { return 2 }\n"


def main(imports, expression):
    return f"package app\n{imports}\nfn main() {{ print_i64({expression}) }}\n"


ALIAS = main("import tools as input", "input.parse() + input.two()")
RESOLVED = main("import tools\nimport extras as other", "tools.parse() + other.parse()")
CASES = {
    "sibling": (
        main("import tools", "parse() + local()"),
        main("import tools", "tools.parse() + local()"),
    ),
    "alias": (ALIAS, ALIAS),
    "selective": (
        main("import tools.{parse as read, two}", "read() + two()"),
        main("import tools", "tools.parse() + tools.two()"),
    ),
    "disambiguated": (RESOLVED, RESOLVED),
}
INVALID = {
    "conflict": (main("import tools as local", "local.parse() + local.two()"),
                 "conflicts with a same-package declaration"),
    "wildcard": (main("import tools.*", "parse() + two()"), "wildcard imports"),
}


class Migration(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.entry = self.root / "main.kova"
        self.binary = str(Path(os.environ["KOVA_BIN"]).resolve())
        for name, source in (("tools", TOOLS), ("extras", EXTRAS), ("peer", SIBLING)):
            (self.root / f"{name}.kova").write_bytes(source.encode())

    def cli(self, *args, status=0):
        result = subprocess.run([self.binary, *args], cwd=self.root, capture_output=True,
                                text=True, encoding="utf-8", errors="replace", timeout=30)
        self.assertEqual(result.returncode, status, f"{args}: {result.stdout}{result.stderr}")
        return result

    def snapshot(self):
        return {path.name: path.read_bytes() for path in self.root.glob("*.kova")}

    def output(self):
        for command, stdout in (("check", ""), ("run", "42\n")):
            result = self.cli(command, "main.kova")
            self.assertEqual((result.stdout, result.stderr), (stdout, ""))

    def test_legacy_and_qualified_goldens(self):
        for name, (legacy, expected) in CASES.items():
            with self.subTest(case=name):
                self.entry.write_bytes(legacy.encode())
                before = self.snapshot()
                self.output()
                self.assertEqual(self.snapshot(), before)
                self.entry.write_bytes(b"@qualified_imports\n" + expected.encode())
                self.output()
                self.entry.write_bytes(before["main.kova"])
                self.assertEqual(self.snapshot(), before)
                self.output()

    def test_gap_bare_call_accepted_with_opt_in(self):
        self.entry.write_bytes(b"@qualified_imports\n" + CASES["sibling"][0].encode())
        before = self.snapshot()
        self.output()
        self.assertEqual(self.snapshot(), before)

    def test_gap_qualified_rejections(self):
        for name, (source, diagnostic) in INVALID.items():
            self.entry.write_bytes(source.encode())
            before = self.snapshot()
            for mode, prefix in (("legacy", ""), ("qualified", "@qualified_imports\n"), ("restored", "")):
                with self.subTest(case=name, mode=mode, missing=diagnostic):
                    self.entry.write_bytes(prefix.encode() + before["main.kova"])
                    if name == "wildcard":
                        for command in ("check", "run"):
                            result = self.cli(command, "main.kova", status=1)
                            self.assertEqual(result.stdout, "")
                            self.assertRegex(result.stderr,
                                             "error\\[E0101\\]: expected a declaration")
                            self.assertNotIn("error[E0101]", result.stdout)
                    else:
                        self.output()
            self.assertEqual(self.snapshot(), before)

    def test_gap_tidy_fix_unavailable(self):
        for name, (source, _) in {**CASES, **INVALID}.items():
            self.entry.write_bytes(source.encode())
            before = self.snapshot()
            for step, flags in (("preview", ("--check",)), ("apply", ()),
                                ("repeat", ()), ("recheck", ("--check",))):
                with self.subTest(case=name, step=step):
                    result = self.cli("tidy", "--fix", "main.kova", *flags, "--json", status=2)
                    self.assertEqual((result.stdout, result.stderr),
                                     ("", "kova: error: tidy --fix is unavailable in this compiler\n"))
                    self.assertEqual(self.snapshot(), before)


if __name__ == "__main__":
    unittest.main()
