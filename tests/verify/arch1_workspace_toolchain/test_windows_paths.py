import os

from support import KOVA, KovaCase


class WindowsPathTests(KovaCase):
    def test_confined_mkdir_all(self):
        self.write("probe.kova", r"""
import std.fs.{OsFs, path_join}
import std.fs.capability.{FsErr}
import std.process.{current_args}

fn main() -> i64 {
    let args = current_args()
    defer args.drop()
    let fs = OsFs.new("root") catch { return 1 }
    defer fs.destroy()
    println(path_join("", args.as_slice()[1]))
    fs.mkdir_all(args.as_slice()[1]) catch err {
        return match err {
            FsErr.InvalidPath => 2,
            FsErr.PermissionDenied => 3,
            _ => 4,
        }
    }
    return 0
}
""")
        root = self.root / "root"
        root.mkdir()
        probe = self.root / "probe.exe"
        self.invoke(KOVA, "build", "probe.kova", "-o", probe)
        # Only Windows treats backslashes as separators in confined paths.
        windows = os.name == "nt"
        invalid, denied = 2, 3
        mixed = r"one\two/three"
        result = self.invoke(probe, mixed, expect=0 if windows else invalid)
        self.assertEqual(result.stdout.strip(), "one/two/three" if windows else mixed)
        self.assertEqual((root / "one/two/three").is_dir(), windows)
        self.invoke(probe, "valid/child")
        self.assertTrue((root / "valid/child").is_dir())
        for path, code in (
            (r"safe\..\escape", denied if windows else invalid),
            ("safe/../escape", denied),
            ("C:drive", invalid),
            ("safe/name:stream", invalid),
        ):
            with self.subTest(path=path):
                self.invoke(probe, path, expect=code)
        self.assertFalse((root / "safe").exists())
        self.assertFalse((root / "escape").exists())
