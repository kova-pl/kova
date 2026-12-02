#!/usr/bin/env python3
"""Exercise Stage-1 bootstrap dependencies in a disposable source tree."""

from __future__ import annotations

import argparse
from pathlib import Path
import shutil
import subprocess
import tempfile


BOOTSTRAP_MESSAGE = "Bootstrapping the self-hosted keelc"


def run(command: list[str], *, expect_failure: bool = False) -> str:
    result = subprocess.run(
        command,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    if (result.returncode != 0) != expect_failure:
        expected = "failure" if expect_failure else "success"
        raise RuntimeError(f"expected {expected}, got exit code {result.returncode}: {command!r}\n{result.stdout}")
    return result.stdout


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-dir", type=Path, required=True)
    parser.add_argument("--cmake", required=True)
    parser.add_argument("--generator", required=True)
    parser.add_argument("--build-type", default="")
    parser.add_argument("--cxx-compiler", default="")
    parser.add_argument("--llvm-dir", default="")
    parser.add_argument("--lld-dir", default="")
    parser.add_argument("--osx-architectures", default="")
    args = parser.parse_args()

    source = args.source_dir.resolve()

    def ignored(directory: str, names: list[str]) -> set[str]:
        excluded = {".git"}
        if Path(directory).resolve() == source:
            excluded.update(name for name in names if name == "build" or name.startswith("cmake-build-"))
        return excluded.intersection(names)

    with tempfile.TemporaryDirectory(prefix="keel-bootstrap-deps-") as temporary:
        workspace = Path(temporary)
        clone = workspace / "source"
        shutil.copytree(source, clone, ignore=ignored)
        build = workspace / "build"
        configure = [args.cmake, "-S", str(clone), "-B", str(build), "-G", args.generator]
        cache_values = {
            "CMAKE_BUILD_TYPE": args.build_type,
            "CMAKE_CXX_COMPILER": args.cxx_compiler,
            "LLVM_DIR": args.llvm_dir,
            "LLD_DIR": args.lld_dir,
            "CMAKE_OSX_ARCHITECTURES": args.osx_architectures,
        }
        configure.extend(f"-D{key}={value}" for key, value in cache_values.items() if value)
        run(configure)

        build_command = [args.cmake, "--build", str(build), "--target", "keelc", "-j", "2"]
        first_build = run(build_command)
        if BOOTSTRAP_MESSAGE not in first_build:
            raise AssertionError("cold build did not invoke the Stage-1 bootstrap command")

        vec = clone / "std/collections/vec.keel"
        with vec.open("a", encoding="utf-8") as source_file:
            source_file.write("\n// bootstrap dependency regression marker\n")
        std_build = run(build_command)
        if BOOTSTRAP_MESSAGE not in std_build:
            raise AssertionError("changing std/collections/vec.keel did not rebuild Stage-1")

        stage1_test = clone / "stage1/tests/native_spawn.keel"
        with stage1_test.open("a", encoding="utf-8") as source_file:
            source_file.write("\n// bootstrap test-source regression marker\n")
        test_build = run(build_command)
        if BOOTSTRAP_MESSAGE in test_build:
            raise AssertionError("changing stage1/tests unexpectedly rebuilt Stage-1")

        vec.unlink()
        deleted_build = run(build_command, expect_failure=True)
        if "cannot resolve imported module `vec`" not in deleted_build:
            raise AssertionError(f"deleting std/collections/vec.keel did not report the missing import\n{deleted_build}")


if __name__ == "__main__":
    main()
