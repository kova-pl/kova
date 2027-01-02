import os
from pathlib import Path

from support import KOVA, KovaCase


class MsvcTests(KovaCase):
    def test_cl_arguments(self):
        # Produce the requested preprocessed file, then stop before native linking.
        self.write("probe.kova", r"""
import std.fs.{OsFs, path_basename, path_dirname}
import std.process.{current_args}
import std.text.{strip_prefix}

fn main() -> i64 {
    let args = current_args()
    defer args.drop()
    eprintln("cl-call")
    for i in 1..args.len() {
        eprintln("cl-arg " + args.as_slice()[i])
    }
    for i in 1..args.len() {
        if args.as_slice()[i] == "/?" { println("MSVC probe"); return 0 }
        if let Some(path) = strip_prefix(args.as_slice()[i], "/Fi") {
            let fs = OsFs.new(path_dirname(path)) catch { return 2 }
            defer fs.destroy()
            fs.write_atomic(path_basename(path), "int value;\n") catch { return 3 }
            return 0
        }
        if args.as_slice()[i] == "/c" { return 42 }
    }
    return 4
}
""")
        tool = self.root / "cl.exe"
        self.invoke(KOVA, "build", "probe.kova", "-o", tool)
        self.env.update(KOVA_CC=str(tool), KOVA_CXX=str(tool))
        self.write("mod.kova", 'Mod { name: "demo" }\n')
        self.write("src/main.kova", "fn main() -> i64 { return 0 }\n")
        self.write("include files/value.h", "int value;\n")
        for ext, language, suffix in (("c", "/TC", ".i"), ("cpp", "/TP", ".ii")):
            with self.subTest(language=language):
                source = self.write("native." + ext, '#include "value.h"\n')
                self.write("build.kova", f"""pub fn build(mut b: Build) -> void {{
    let app = b.add_exe("demo", b.path("src/main.kova"))
    app.add_include_path(b.path("include files"))
    app.add_c_source_files([b.path("{source.name}")], ["/DTEST=1"])
    b.install_artifact(app)
}}
""")
                result = self.invoke(KOVA, "build", ".", expect=1)
                self.assertIn("failed (exit 42)", result.stderr)
                calls = []
                for line in result.stderr.splitlines():
                    if line == "cl-call":
                        calls.append([])
                    elif line.startswith("cl-arg "):
                        calls[-1].append(line.removeprefix("cl-arg "))
                version, preprocess, compile_args = calls
                self.assertEqual(version, ["/?"])
                common = preprocess[:-3]
                self.assertEqual(common[:2], ["/nologo", language])
                self.assertIn(common[2], ("/MD", "/MDd", "/MT", "/MTd") if os.name == "nt" else ("/MD",))
                self.assertTrue(all(arg.startswith("/I") for arg in common[3:-1]))
                self.assertEqual(Path(common[-2][2:]), self.root / "include files")
                self.assertEqual(common[-1], "/DTEST=1")
                self.assertEqual(preprocess[-3], "/P")
                self.assertTrue(preprocess[-2].startswith("/Fi"))
                expanded = preprocess[-2][3:]
                self.assertEqual(Path(expanded).name, "preprocessed" + suffix)
                self.assertEqual(Path(preprocess[-1]), source)
                self.assertEqual(compile_args[:-2], common + ["/c"])
                self.assertTrue(compile_args[-2].startswith("/Fo"))
                self.assertEqual(Path(compile_args[-2][3:]), Path(expanded).with_name("native.obj"))
                self.assertEqual(compile_args[-1], expanded)
