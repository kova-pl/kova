import os
from pathlib import Path

from support import KOVA, KovaCase


class RuntimeDllTests(KovaCase):
    def setUp(self):
        super().setUp()
        self.write("mod.kova", 'Mod { name: "demo" }\n')
        self.write("src/main.kova", """
import std.fs.{OsFs, path_dirname, path_join}
extern "C" fn keel_rt_host_executable() -> String

fn main() -> i64 {
    let exe = path_join("", unsafe { keel_rt_host_executable() })
    println(exe)
    let fs = OsFs.new(path_dirname(exe)) catch { return 10 }
    defer fs.destroy()
    if !fs.exists("widget.dll") { return 11 }
    if !fs.exists("other.dll") { return 12 }
    return 42
}
""")
        self.write("vendor/widget.dll", "widget\n")
        self.write("vendor/other.dll", "other\n")

    def script(self, steps):
        name = "launcher" if os.name == "nt" else "launcher.exe"
        self.write("build.kova", f"""pub fn build(mut b: Build) -> void {{
    let app = b.add_exe("{name}", b.path("src/main.kova"))
    app.add_runtime_dll(b.path("vendor/widget.dll"))
    {steps}
    b.install_artifact(app)
}}
""")

    def test_run_and_install(self):
        self.script('app.add_runtime_dll("vendor/widget.dll")\n    app.install_runtime_lib("vendor/other.dll")')
        result = self.invoke(KOVA, "run", ".", expect=42)
        scratch = Path(result.stdout.strip()).parent
        self.assertTrue(scratch.name.startswith("kova-m22-run-"), scratch)
        self.assertFalse(scratch.exists(), scratch)

        self.invoke(KOVA, "build", ".")
        installed = self.root / "kova-out/bin/launcher.exe"
        self.assertTrue(installed.is_file())
        for name in ("widget.dll", "other.dll"):
            self.assertEqual(installed.with_name(name).read_bytes(), (self.root / "vendor" / name).read_bytes())
        self.invoke(installed, expect=42)

    def two_executables(self, second):
        self.write("build.kova", f"""pub fn build(mut b: Build) -> void {{
    let first = b.add_exe("first", b.path("src/main.kova"))
    let second = b.add_exe("second", b.path("src/main.kova"))
    first.add_runtime_dll("vendor/widget.dll")
    b.install_artifact(first)
    b.install_artifact(second)
    second.install_runtime_lib("{second}")
}}
""")

    def test_install_rejects_conflicting_runtime_producers_before_execution(self):
        for name in ("widget.dll", "WIDGET.DLL"):
            with self.subTest(name=name):
                self.write(f"other/{name}", "conflict\n")
                self.two_executables(f"other/{name}")
                result = self.invoke(KOVA, "build", ".", expect=1)
                self.assertIn("conflicting runtime library widget.dll", result.stderr.lower())
                self.assertFalse((self.root / "kova-out/bin").exists())

    def conflicting_installs(self, runtime):
        self.write("other/widget.dll", "conflict\n")
        self.write("build.kova", f"""pub fn build(mut b: Build) -> void {{
    let app = b.add_exe("launcher", b.path("src/main.kova"))
    b.add_install_file(b.path("vendor/widget.dll"), "bin/widget.dll")
    b.add_install_file(b.path("other/widget.dll"), "bin/WIDGET.DLL")
    {runtime}
    b.install_artifact(app)
}}
""")
        result = self.invoke(KOVA, "build", ".", expect=1)
        self.assertFalse((self.root / "kova-out/bin").exists())
        return result.stderr.lower()

    def test_runtime_rejects_second_conflicting_install_owner(self):
        error = self.conflicting_installs('app.add_runtime_dll("vendor/widget.dll")')
        self.assertIn("conflicting runtime library widget.dll", error)

    def test_explicit_install_destinations_are_case_insensitive(self):
        error = self.conflicting_installs("")
        self.assertIn("conflicting output path", error)
        self.assertIn("bin/widget.dll", error)

    def test_install_shares_identical_runtime_sources(self):
        self.two_executables("vendor/widget.dll")
        self.invoke(KOVA, "build", ".")
        installed = self.root / "kova-out/bin"
        self.assertEqual((installed / "widget.dll").read_bytes(), b"widget\n")
        for name in ("first", "second"):
            self.assertTrue((installed / (name + (".exe" if os.name == "nt" else ""))).is_file())

    def test_conflicting_dll_names(self):
        self.write("other/widget.dll", "conflict\n")
        self.script('app.install_runtime_lib("other/widget.dll")')
        result = self.invoke(KOVA, "build", ".", expect=1)
        self.assertIn("conflicting runtime library widget.dll", result.stderr)
