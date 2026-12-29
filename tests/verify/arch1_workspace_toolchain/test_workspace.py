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

    def start_daemon(self):
        sock = self.root / "d.sock"
        self.invoke(KOVA, "daemon", "start", "--socket", sock, "--idle-secs", "60")
        self.addCleanup(self.invoke, KOVA, "daemon", "stop", "--socket", sock, expect=None)
        return sock

    def query_check(self, sock, entry, expect=0):
        result = self.invoke(KOVA, "daemon", "query-check", entry, "--socket", sock, "--json", expect=expect)
        return json.loads(result.stdout)

    @unittest.skipIf(os.name == "nt", "daemon uses Unix sockets")
    def test_daemon_scopes_shared_alias_to_each_importer(self):
        self.write("app/mod.kova", """Mod {
    name: "app", deps: { left: { path: "../left" }, right: { path: "../right" } }
}
""")
        entry = self.write("app/src/main.kova", """package app
import left
import right
fn main() -> i64 { return from_left() + from_right() }
""")
        for consumer, provider in (("left", "alpha"), ("right", "beta")):
            self.write(f"{consumer}/mod.kova", f"""Mod {{
    name: "{consumer}", deps: {{ shared: {{ package: "{provider}", path: "../{provider}" }} }}
}}
""")
            self.write(f"{consumer}/src/lib.kova", f"""package {consumer}
import shared.{{{provider}_value}}
pub fn from_{consumer}() -> i64 {{ return {provider}_value() }}
""")
            self.write(f"{provider}/mod.kova", f'Mod {{ name: "{provider}" }}\n')
            self.write(f"{provider}/src/lib.kova",
                       f"package {provider}\npub fn {provider}_value() -> i64 {{ return 21 }}\n")

        self.invoke(KOVA, "check", "app")
        sock = self.start_daemon()
        self.assertEqual(self.query_check(sock, entry)["total_errors"], 0)
        self.assertEqual(self.query_check(sock, entry)["recomputed_pkgs"], 0)

    @unittest.skipIf(os.name == "nt", "daemon uses Unix sockets")
    def test_warm_daemon_rebinds_path_dependency(self):
        entry = self.write("app/src/main.kova", "package app\nimport helper\nfn main() -> i64 { return part() }\n")
        for directory, value in (("good", "42"), ("bad", "true")):
            self.write(f"{directory}/mod.kova", 'Mod { name: "helper" }\n')
            self.write(f"{directory}/src/lib.kova", f"package helper\npub fn part() -> i64 {{ return {value} }}\n")

        sock = self.start_daemon()

        def check(directory, expect):
            self.write("app/mod.kova", 'Mod { name: "app", deps: { helper: { path: "../' + directory + '" } } }\n')
            return self.query_check(sock, entry, expect)

        self.assertGreater(check("good", 0)["recomputed_pkgs"], 0)
        self.assertEqual(check("good", 0)["recomputed_pkgs"], 0)
        self.assertGreater(check("bad", 1)["total_errors"], 0)
        self.assertEqual(check("good", 0)["total_errors"], 0)

    @unittest.skipIf(os.name == "nt", "daemon uses Unix sockets")
    def test_warm_daemon_rebinds_explicit_source_directory(self):
        entry = self.write("app/src/main.kova", """package app
import suite.helper
fn main() -> i64 { return part() }
""")
        for directory, value in (("good", "42"), ("bad", "true")):
            self.write(f"app/{directory}/suite/helper.kova",
                       f"package suite.helper\npub fn part() -> i64 {{ return {value} }}\n")

        sock = self.start_daemon()

        def check(directory, expect):
            self.write("app/mod.kova", f'Mod {{ name: "app", paths: ["{directory}"] }}\n')
            return self.query_check(sock, entry, expect)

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
