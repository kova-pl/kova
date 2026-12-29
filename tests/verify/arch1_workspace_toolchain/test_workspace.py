import json
import os
import unittest

from support import KOVA, KovaCase


class WorkspaceTests(KovaCase):
    def test_unlocked_path_dependencies(self):
        self.write("app/mod.kova", """Mod {
    name: "app", version: "0.1.0", entry: "cmd/start.kova",
    deps: { helper: { path: "../helper" }, custom: { path: "../custom" } }
}
""")
        self.write("app/src/main.kova", "fn main() -> i64 { return 1 }\n")
        self.write("app/cmd/start.kova", """package app
import helper
import custom
fn main() -> i64 { return part() + rest() }
""")
        self.write("helper/mod.kova", 'Mod { name: "helper", version: "0.1.0" }\n')
        self.write("helper/src/lib.kova", "package helper\npub fn part() -> i64 { return 19 }\n")
        self.write("custom/mod.kova", 'Mod { name: "custom", version: "0.1.0", entry: "api/public.kova" }\n')
        self.write("custom/src/lib.kova", "package custom\npub fn rest() -> i64 { return 2 }\n")
        self.write("custom/api/src/lib.kova", "package custom\npub fn rest() -> i64 { return 3 }\n")
        self.write("custom/api/public.kova", "package custom\npub fn rest() -> i64 { return 23 }\n")
        self.invoke(KOVA, "check", "app")
        self.invoke(KOVA, "run", "app", expect=42)
        self.assertFalse((self.root / "app/kova.lock").exists())

    def test_locked_root_entry_takes_precedence_over_conventional_main(self):
        self.write("app/mod.kova", 'Mod { name: "app", version: "0.1.0", entry: "cmd/start.kova" }\n')
        entry = self.write("app/cmd/start.kova", "fn main() -> i64 { return missing_symbol() }\n")
        self.write("app/src/main.kova", "fn main() -> i64 { return 0 }\n")
        self.invoke(KOVA, "fetch", "app")
        self.assertTrue((self.root / "app/kova.lock").is_file())
        result = self.invoke(KOVA, "check", "app", expect=1)
        self.assertIn("missing_symbol", result.stderr)
        entry.unlink()
        result = self.invoke(KOVA, "check", "app", expect=1)
        self.assertIn("missing or escaping entry cmd/start.kova", result.stderr)

    @unittest.skipIf(os.name == "nt", "daemon uses Unix sockets")
    def test_warm_daemon_rebinds_path_dependency(self):
        entry = self.write("app/src/main.kova", "package app\nimport helper\nfn main() -> i64 { return part() }\n")
        for directory, value in (("good", "42"), ("bad", "true")):
            self.write(f"{directory}/mod.kova", 'Mod { name: "helper" }\n')
            self.write(f"{directory}/src/lib.kova", f"package helper\npub fn part() -> i64 {{ return {value} }}\n")

        sock = self.root / "d.sock"
        self.invoke(KOVA, "daemon", "start", "--socket", sock, "--idle-secs", "60")
        self.addCleanup(self.invoke, KOVA, "daemon", "stop", "--socket", sock, expect=None)

        def check(directory, expect):
            self.write("app/mod.kova", 'Mod { name: "app", deps: { helper: { path: "../' + directory + '" } } }\n')
            result = self.invoke(KOVA, "daemon", "query-check", entry, "--socket", sock, "--json", expect=expect)
            return json.loads(result.stdout)

        self.assertGreater(check("good", 0)["recomputed_pkgs"], 0)
        self.assertEqual(check("good", 0)["recomputed_pkgs"], 0)
        self.assertGreater(check("bad", 1)["total_errors"], 0)
        self.assertEqual(check("good", 0)["total_errors"], 0)

    def test_standalone_mod_source_is_not_a_manifest(self):
        self.write("mod.kova", """
// entry: "not-a-file.kova"
/* Mod { /* deps */ } */
package demo
pub fn entry_count() -> i64 {
    println("deps")
    return 42
}
""")
        self.invoke(KOVA, "check", "mod.kova")

    def test_invalid_dependency_entry_does_not_fall_back(self):
        self.write("app/mod.kova", 'Mod { name: "app", deps: { helper: { path: "../helper" } } }\n')
        self.write("app/src/main.kova", "package app\nimport helper\nfn main() -> i64 { return part() }\n")
        self.write("helper/src/lib.kova", "package helper\npub fn part() -> i64 { return 0 }\n")
        for entry in ("missing.kova", "../app/src/main.kova"):
            with self.subTest(entry=entry):
                self.write("helper/mod.kova", f'Mod {{ name: "helper", entry: "{entry}" }}\n')
                result = self.invoke(KOVA, "check", "app", expect=1)
                self.assertIn("entry", result.stderr)
                self.assertIn(entry, result.stderr)
