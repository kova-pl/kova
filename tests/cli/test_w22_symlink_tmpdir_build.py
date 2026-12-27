"""Regression test: project builds with symlinked TMPDIR clean scratch trees completely."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[2]
EXE = ".exe" if os.name == "nt" else ""
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build" / f"kova{EXE}")).resolve()


@unittest.skipIf(os.name == "nt", "POSIX symlink TMPDIR regression test")
@unittest.skipUnless(COMPILER.is_file(), "requires built kova compiler binary")
class SymlinkTmpdirBuildTest(unittest.TestCase):
    def test_c_source_project_build_cleans_symlinked_tmpdir(self):
        import tempfile

        with tempfile.TemporaryDirectory(prefix="kova-sym-tmp-") as raw:
            work = Path(raw).resolve()
            real_tmp = work / "real-tmp"
            real_tmp.mkdir()
            sym_tmp = work / "sym-tmp"
            sym_tmp.symlink_to(real_tmp)

            proj = work / "proj"
            (proj / "src").mkdir(parents=True)
            (proj / "csrc").mkdir(parents=True)
            (proj / "csrc" / "helper.c").write_text(
                "long long helper_add(long long a, long long b) { return a + b; }\n",
                encoding="utf-8",
            )
            (proj / "src" / "main.kova").write_text(
                'extern "C" fn helper_add(a: i64, b: i64) -> i64\n'
                "fn main() -> i64 { return if helper_add(20, 22) == 42 { 0 } else { 1 } }\n",
                encoding="utf-8",
            )
            (proj / "mod.kova").write_text(
                'package = "sym_tmp_demo"\n'
                'version = "0.1.0"\n'
                'entry = "src/main.kova"\n',
                encoding="utf-8",
            )
            (proj / "build.kova").write_text(
                "fn build(mut b: Build) {\n"
                '    b.add_c_source_files(["csrc/helper.c"])\n'
                "}\n",
                encoding="utf-8",
            )

            env = os.environ.copy()
            env["TMPDIR"] = str(sym_tmp)
            env["KOVA_NO_CACHE"] = "1"
            proc = subprocess.run(
                [str(COMPILER), "build"],
                cwd=proj,
                env=env,
                text=True,
                capture_output=True,
                timeout=180,
            )
            self.assertEqual(proc.returncode, 0, f"{proc.stdout}\n{proc.stderr}")
            leftovers = list(real_tmp.iterdir())
            self.assertEqual(leftovers, [], f"scratch temp entries leaked under symlink TMPDIR: {leftovers}")


if __name__ == "__main__":
    unittest.main()
