from support import KOVA, KovaCase


class ExtensionTests(KovaCase):
    def test_build_mounts_declared_extension_without_add_dep(self):
        self.write("app/mod.kova", """Mod {
    name: "app", version: "0.1.0",
    deps: { widget: { package: "x/widget", path: "../extensions/widget" } }
}
""")
        self.write("app/build.kova", """pub fn build(mut b: Build) -> void {
    let app = b.add_exe("app", b.path("src/main.kova"))
    b.install_artifact(app)
}
""")
        self.write("app/src/main.kova", "package app\nimport x.widget\nfn main() -> i64 { return answer() }\n")
        self.write("extensions/widget/widget.kova", "package x.widget\npub fn answer() -> i64 { return 42 }\n")
        self.invoke(KOVA, "run", "app", expect=42)
        self.write("extensions/widget/mod.kova", 'Mod { name: "x/widget" }\n')
        self.invoke(KOVA, "run", "app", expect=42)

    def test_locked_extension_uses_dotted_package_name(self):
        self.write("app/mod.kova", """Mod {
    name: "app", version: "0.1.0",
    deps: { widget: { package: "x/widget", path: "../extensions/widget" } }
}
""")
        self.write("app/src/main.kova", "package app\nimport x.widget\nfn main() -> i64 { return answer() }\n")
        self.write("extensions/widget/mod.kova", 'Mod { name: "x/widget", version: "0.1.0" }\n')
        self.write("extensions/widget/widget.kova", "package x.widget\npub fn answer() -> i64 { return 42 }\n")
        self.invoke(KOVA, "fetch", "app")
        self.assertTrue((self.root / "app/kova.lock").is_file())
        self.invoke(KOVA, "check", "app")
        self.invoke(KOVA, "run", "app", expect=42)

    def test_extension_root_resolves_declared_dependency(self):
        self.write("widget/mod.kova", """Mod {
    name: "x/widget", version: "0.1.0", entry: "widget.kova",
    deps: { util: { package: "helper", path: "../helper" } }
}
""")
        self.write("widget/widget.kova", """package x.widget
import util
pub fn answer() -> i64 { return part() }
""")
        self.write("helper/mod.kova", 'Mod { name: "helper", version: "0.1.0" }\n')
        self.write("helper/src/lib.kova", "package helper\npub fn part() -> i64 { return 42 }\n")

        for locked in (False, True):
            with self.subTest(locked=locked):
                if locked:
                    self.invoke(KOVA, "fetch", "widget")
                self.assertEqual((self.root / "widget/kova.lock").is_file(), locked)
                self.invoke(KOVA, "check", "widget")

    def test_ordinary_dependency_still_requires_manifest(self):
        self.write("app/mod.kova", 'Mod { name: "app", deps: { widget: { path: "../widget" } } }\n')
        self.write("app/src/main.kova", "package app\nimport widget\nfn main() -> i64 { return answer() }\n")
        self.write("widget/widget.kova", "package widget\npub fn answer() -> i64 { return 42 }\n")
        result = self.invoke(KOVA, "check", "app", expect=1)
        self.assertIn("dependency has no mod.kova", result.stderr)
