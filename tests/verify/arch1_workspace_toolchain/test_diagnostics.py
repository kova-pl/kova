import json
from pathlib import Path

from support import KOVA, STD, KovaCase


WARNING = """
pub fn work(text: String) -> String {
    let mut result = ""
    for _ in 0..2 { result = result + text }
    return result
}
"""


class DiagnosticTests(KovaCase):
    def diagnostics(self, source, *options, expect=0):
        result = self.invoke(KOVA, "check", "--format=json", *options, source, expect=expect)
        return [d for t in json.loads(result.stdout)["targets"] for d in t["diagnostics"]]

    def stage_std(self):
        self.env["KOVA_STD_DIR"] = str(self.root / "std")
        for name in ("collections/vec.kova", "mem/mem.kova"):
            self.write("std/" + name, (STD / name).read_text(encoding="utf-8"))

    def test_std_warning_opt_in(self):
        self.stage_std()
        self.write("std/probe/probe.kova", "package std.probe\n" + WARNING)
        main = self.write("main.kova", "package app\nimport std.probe\n" +
                          WARNING.replace("work", "local_work") +
                          'fn main() -> i64 { return local_work(work("a")).len() }\n')
        for options in ((), ("--lint-std",), ()):
            with self.subTest(options=options):
                diagnostics = self.diagnostics(main, *options)
                packages = {d["package"] for d in diagnostics if d["code"] == "W0961"}
                self.assertEqual(packages, {"app", "std.probe"} if options else {"app"}, diagnostics)
                human = self.invoke(KOVA, "check", *options, main)
                self.assertIn("main.kova:", human.stderr)
                self.assertEqual("probe.kova:" in human.stderr, bool(options), human.stderr)

    def test_std_errors_are_never_hidden(self):
        self.stage_std()
        self.write("std/probe/probe.kova", "package std.probe\npub fn work() -> i64 { return missing() }\n")
        main = self.write("main.kova", "import std.probe\nfn main() -> i64 { return work() }\n")
        errors = self.diagnostics(main, expect=1)
        self.assertTrue(any(d["package"] == "std.probe" and "missing" in d["message"] and d["severity"] == "error"
                            for d in errors), errors)

    def test_json_path_clean_with_std_warnings_enabled(self):
        diagnostics = self.diagnostics(STD / "json/path.kova", "--lint-std")
        self.assertEqual([d for d in diagnostics if Path(d["file"]).name == "path.kova"], [])
