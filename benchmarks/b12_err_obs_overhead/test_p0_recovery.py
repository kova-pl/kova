import tempfile
import unittest
from pathlib import Path

from p0_recovery import linux_runtime_archives
from p0_step1_gate import runtime_path


class RuntimeArchiveTests(unittest.TestCase):
    def test_packaged_and_build_tree_layouts(self):
        with tempfile.TemporaryDirectory() as temporary:
            sdk = Path(temporary)
            compiler = sdk / "bin" / "kova"
            runtime = sdk / "lib"
            compiler.parent.mkdir()
            runtime.mkdir()
            for name in ("libkeel_rt_compact.a", "libkeel_rt.a", "libkeel_crypto_rt.a"):
                (runtime / name).touch()
            self.assertEqual(runtime_path(compiler), runtime)
            self.assertEqual([path.name for path in linux_runtime_archives(runtime)], [
                "libkeel_rt_compact.a", "libkeel_rt.a", "libkeel_crypto_rt.a",
            ])
            (runtime / "libkova_rt_core.a").touch()
            self.assertEqual([path.name for path in linux_runtime_archives(runtime)], [
                "libkeel_rt_compact.a", "libkeel_rt.a", "libkova_rt_core.a", "libkeel_crypto_rt.a",
            ])
            (runtime / "libkeel_crypto_rt.a").unlink()
            with self.assertRaises(FileNotFoundError):
                linux_runtime_archives(runtime)


if __name__ == "__main__":
    unittest.main()
