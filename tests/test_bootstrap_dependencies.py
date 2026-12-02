#!/usr/bin/env python3
"""Exercise Stage-1 bootstrap dependencies in a disposable source tree."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time


BOOTSTRAP_MESSAGE = "Bootstrapping the self-hosted keelc"
STAGE1_ENTRY = "stage1/keelc_s1.keel"


def run(command: list[str], *, cwd: Path | None = None, expect_failure: bool = False) -> str:
    result = subprocess.run(
        command,
        cwd=cwd,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    if (result.returncode != 0) != expect_failure:
        expected = "failure" if expect_failure else "success"
        raise RuntimeError(f"expected {expected}, got exit code {result.returncode}: {command!r}\n{result.stdout}")
    return result.stdout


def copy_source_tree(source: Path, clone: Path, *, fast: bool) -> None:
    # The prebuilt backend configuration only needs the Stage-1 project inputs.
    fast_roots = {"CMakeLists.txt", "scripts", "stage1", "std"}

    def ignored(directory: str, names: list[str]) -> set[str]:
        excluded = {".git", ".cache", "__pycache__"}
        excluded.update(name for name in names if name.startswith("cmake-build-"))
        if Path(directory) == source:
            excluded.add("build")
            if fast:
                excluded.update(set(names) - fast_roots)
        return excluded.intersection(names)

    shutil.copytree(source, clone, ignore=ignored)


def write_bootstrap_probe(probe: Path) -> None:
    probe.write_text(
        f"""from pathlib import Path
import sys

if sys.argv[1:4] != ["build", {STAGE1_ENTRY!r}, "-o"] or len(sys.argv) < 5:
    sys.exit(f"unexpected bootstrap arguments: {{sys.argv[1:]!r}}")

output = Path(sys.argv[4])
output.write_bytes(b"bootstrap dependency probe\\n")
output.chmod(0o755)
with Path(__file__).with_suffix(".log").open("ab") as log:
    log.write(b"invoked\\n")
""",
        encoding="utf-8",
    )


def append_marker(source: Path, marker: str, *, output: Path) -> None:
    with source.open("a", encoding="utf-8") as source_file:
        source_file.write(f"\n// {marker}\n")

    # A change inside the same filesystem clock tick may otherwise appear up to date.
    output_mtime = output.stat().st_mtime_ns
    deadline = time.monotonic() + 3
    while source.stat().st_mtime_ns <= output_mtime:
        if time.monotonic() >= deadline:
            raise RuntimeError(f"could not make {source} newer than {output}")
        time.sleep(0.1)
        os.utime(source)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-dir", type=Path, required=True)
    parser.add_argument("--cmake", required=True)
    parser.add_argument("--generator", required=True)
    parser.add_argument("--build-type", default="")
    parser.add_argument("--c-compiler", default="")
    parser.add_argument("--cxx-compiler", default="")
    parser.add_argument("--llvm-dir", default="")
    parser.add_argument("--lld-dir", default="")
    parser.add_argument("--osx-architectures", default="")
    parser.add_argument("--bootstrap-keelc", type=Path, help="Already-built keelc for the missing-import check")
    parser.add_argument("--backend-rsp", type=Path, help="Backend response file beside keelc by default")
    parser.add_argument("--full-cold-bootstrap", action="store_true", help="Build the compiler from the KIR seed")
    args = parser.parse_args()

    source = args.source_dir.resolve()
    fast = args.bootstrap_keelc is not None and not args.full_cold_bootstrap
    if fast:
        compiler = args.bootstrap_keelc.resolve()
        backend_rsp = (args.backend_rsp or compiler.with_name("keel_backend_libs.rsp")).resolve()
        if not compiler.is_file():
            parser.error(f"bootstrap compiler does not exist: {compiler}")
        if not backend_rsp.is_file():
            parser.error(f"backend response file does not exist: {backend_rsp}")

    with tempfile.TemporaryDirectory(prefix="keel-bootstrap-deps-") as temporary:
        workspace = Path(temporary)
        clone = workspace / "source"
        copy_source_tree(source, clone, fast=fast)
        if fast and (compiler.parent.parent / "std").is_dir():
            # An installed stdlib takes precedence over the input's source tree.
            bin_dir = workspace / "bin"
            bin_dir.mkdir()
            compiler = Path(shutil.copy2(compiler, bin_dir))
        build = workspace / "build"
        configure = [args.cmake, "-S", str(clone), "-B", str(build), "-G", args.generator]
        cache_values = {
            "CMAKE_BUILD_TYPE": args.build_type,
            "Python3_EXECUTABLE": sys.executable,
            "KEEL_BOOTSTRAP_FROM_SEED": "OFF" if fast else "ON",
        }
        probe = workspace / "bootstrap_probe.py"
        if fast:
            write_bootstrap_probe(probe)
            cache_values["KEELC_BOOTSTRAP"] = str(probe)
            cache_values["KEEL_BOOTSTRAP_BACKEND_RSP"] = str(backend_rsp)
        else:
            cache_values.update(
                CMAKE_C_COMPILER=args.c_compiler,
                CMAKE_CXX_COMPILER=args.cxx_compiler,
                LLVM_DIR=args.llvm_dir,
                LLD_DIR=args.lld_dir,
                CMAKE_OSX_ARCHITECTURES=args.osx_architectures,
            )
        configure.extend(f"-D{key}={value}" for key, value in cache_values.items() if value)
        run(configure)

        build_command = [args.cmake, "--build", str(build), "--target", "keelc", "-j", "2"]
        stage1_output = build / "stage1-bin" / ("keelc.exe" if os.name == "nt" else "keelc")
        probe_log = probe.with_suffix(".log")

        def check_build(message: str, *, invoked: bool, runs: int) -> None:
            output = run(build_command)
            if (BOOTSTRAP_MESSAGE in output) != invoked:
                raise AssertionError(f"{message}\n{output}")
            if fast:
                actual_runs = len(probe_log.read_bytes().splitlines()) if probe_log.exists() else 0
                if actual_runs != runs:
                    raise AssertionError(f"{message}: expected {runs} probe invocations, got {actual_runs}\n{output}")

        check_build("cold build should invoke Stage-1 bootstrap", invoked=True, runs=1)

        vec = clone / "std/collections/vec.keel"
        append_marker(vec, "bootstrap dependency regression marker", output=stage1_output)
        check_build("changing std/collections/vec.keel should rebuild Stage-1", invoked=True, runs=2)

        stage1_test = clone / "stage1/tests/native_spawn.keel"
        append_marker(stage1_test, "bootstrap test-source regression marker", output=stage1_output)
        check_build("changing stage1/tests should leave Stage-1 up to date", invoked=False, runs=2)

        vec.unlink()
        if fast:
            check_build("deleting std/collections/vec.keel should rebuild Stage-1", invoked=True, runs=3)
            deleted_build = run([str(compiler), "check", STAGE1_ENTRY], cwd=clone, expect_failure=True)
        else:
            deleted_build = run(build_command, expect_failure=True)
        if "cannot resolve imported module `vec`" not in deleted_build:
            raise AssertionError(f"deleting std/collections/vec.keel did not report the missing import\n{deleted_build}")


if __name__ == "__main__":
    main()
