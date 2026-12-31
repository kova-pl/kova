import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]

# Exercise the actual CMake edges with a small stand-in for the Stage-1 CLI.
# Like the real driver it can only write constants relative to --root.
DRIVER = """#!/usr/bin/env python3
from pathlib import Path
import os
import sys

def arg(name):
    return Path(sys.argv[sys.argv.index(name) + 1])

if sys.argv[1] == "query":
    assert sys.argv[2] == "--reindex" and "--update-fingerprints" in sys.argv
    root = arg("--root")
    fingerprint = (root / "std/a.kova").read_text()
    if (root / "x/recipes/example.kova").exists():
        fingerprint += "-recipe"
    (root / "compiler/query_fingerprints.kova").write_text(fingerprint)
    index = arg("--out")
    index.parent.mkdir(exist_ok=True)
    index.write_text(fingerprint)
    index.with_name("std_query_recipes.index").touch()
    arg("--doc-examples").touch()
else:
    assert sys.argv[1] == "build"
    constants = Path(sys.argv[2]).with_name("query_fingerprints.kova")
    root = Path.cwd().resolve()
    for key in ("KOVA_SOURCE_ROOT", "KOVA_INSTALLED_ROOT", "KEEL_SOURCE_ROOT"):
        assert Path(os.environ[key]) == root
    assert Path(os.environ["KOVA_STD_DIR"]) == root / "std"
    arg("-o").write_text(constants.read_text())
"""

PROJECT = """
cmake_minimum_required(VERSION 3.20)
project(query_test LANGUAGES NONE)
set_property(GLOBAL PROPERTY JOB_POOLS keel_stage1_compile=1)
set(_keel_compiler_only ON)
set(_keel_stage1_exe "${CMAKE_CURRENT_SOURCE_DIR}/driver")
set(_keel_stage1_entry compiler/kova_s1.kova)
set(_keel_stage1_bootstrap_env "${CMAKE_COMMAND}" -E env)
set(_keel_backend_rsp "${CMAKE_CURRENT_SOURCE_DIR}/backend.rsp")
set(_keel_public_dir "${CMAKE_CURRENT_BINARY_DIR}/public")
set(_keel_public_exe "${_keel_public_dir}/kova")
set(_keel_public_alias "${CMAKE_CURRENT_BINARY_DIR}/kova")
set(_keel_public_copy_dep "${_keel_public_exe}")
set(_keel_std_sources std/a.kova)
file(GLOB_RECURSE _keel_extension_sources CONFIGURE_DEPENDS "x/*.kova")
include(cmake/KovaCompilerTargets.cmake)
"""


@unittest.skipUnless(os.name == "posix" and shutil.which("cmake") and shutil.which("ninja"),
                     "requires POSIX executable scripts, CMake and Ninja")
class QueryFingerprintsTest(unittest.TestCase):
    def test_generated_and_legacy_roots(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "source"
            for name in ("cmake", "compiler", "contracts", "std", "runtime", "x/recipes"):
                (src / name).mkdir(parents=True)
            for name in ("KovaCompilerTargets.cmake", "StageQuerySources.cmake"):
                shutil.copy(ROOT / "cmake" / name, src / "cmake")
            (src / "CMakeLists.txt").write_text(PROJECT)
            (src / "driver").write_text(DRIVER)
            (src / "driver").chmod(0o755)
            for name in ("backend.rsp", "compiler/kova_s1.kova", "contracts/std_core_manifest.json"):
                (src / name).touch()
            fallback = src / "compiler/query_fingerprints.kova"
            fallback.write_text("old")
            (src / "std/a.kova").write_text("new")
            recipe = src / "x/recipes/example.kova"
            recipe.touch()

            def build(mode, target):
                out = Path(tmp) / mode
                subprocess.run(["cmake", "-G", "Ninja", "-S", src, "-B", out,
                                "-DKOVA_GENERATED_QUERY_FINGERPRINTS=" + mode], check=True)
                subprocess.run(["cmake", "--build", out, "--target", target], check=True)
                return out

            out = build("ON", "kova")
            self.assertEqual((out / "kova").read_text(), "new-recipe")
            self.assertEqual(fallback.read_text(), "old")
            recipe.unlink()
            build("ON", "kova")
            self.assertEqual((out / "kova").read_text(), "new")
            self.assertEqual((out / "index/std_query.index").read_text(), "new")
            self.assertEqual(fallback.read_text(), "old")
            build("OFF", "std-query-index")
            self.assertEqual(fallback.read_text(), "new")


if __name__ == "__main__":
    unittest.main()
