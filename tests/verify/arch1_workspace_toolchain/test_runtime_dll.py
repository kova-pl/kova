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

    def test_conflicting_dll_names(self):
        self.write("other/widget.dll", "conflict\n")
        self.script('app.install_runtime_lib("other/widget.dll")')
        result = self.invoke(KOVA, "build", ".", expect=1)
        self.assertIn("conflicting runtime library widget.dll", result.stderr)
