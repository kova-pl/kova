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


BOOTSTRAP_MESSAGE = "Bootstrapping the self-hosted kova"
COLD_BOOTSTRAP_MESSAGE = "Bootstrapping self-hosted kova from the Stage-1 seed"
STAGE1_ENTRY = "compiler/kova_s1.kova"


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


def copy_source_tree(source: Path, clone: Path, *, fast: bool) -> None:
    # The prebuilt backend configuration only needs the Stage-1 project inputs.
    fast_roots = {"CMakeLists.txt", "cmake", "compiler", "contracts", "core", "runtime", "scripts", "std", "x"}

    def ignored(directory: str, names: list[str]) -> set[str]:
        excluded = {".git", ".cache", "__pycache__"}
        excluded.update(name for name in names if name.startswith("cmake-build-"))
        directory_path = Path(directory)
        if directory_path == source:
            excluded.update(("build", "build-unified"))
            if fast:
                excluded.update(set(names) - fast_roots)
        elif fast and directory_path == source / "runtime":
            excluded.add("native")
        return excluded.intersection(names)

    shutil.copytree(source, clone, ignore=ignored)


def positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("expected a positive integer") from None
    if parsed < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return parsed


def timed(label: str, operation):
    started = time.perf_counter()
    try:
        return operation()
    finally:
        elapsed = time.perf_counter() - started
        print(f"[bootstrap] {label}: {elapsed:.3f}s", flush=True)


def write_bootstrap_probe(probe: Path, compiler: Path) -> None:
    probe.write_text(
        f"""from pathlib import Path
import os
import shutil
import signal
import subprocess
import sys

if sys.argv[1:4] != ["build", {STAGE1_ENTRY!r}, "-o"] or len(sys.argv) < 5:
    sys.exit(f"unexpected bootstrap arguments: {{sys.argv[1:]!r}}")

source = Path.cwd()
env = {{**os.environ, "KEEL_INSTALLED_ROOT": str(source), "KEEL_STD_DIR": str(source / "std")}}
# Exercise the materialized KIR path used by bootstrap builds. The check
# still resolves the full Stage-1 import graph and verifies the emitted KIR.
kir = Path(__file__).with_suffix(".kir")
result = subprocess.run([{str(compiler)!r}, "check", sys.argv[2], "--emit-kir", str(kir)], env=env)
if result.returncode < 0:
    sys.exit(f"bootstrap compiler check terminated by {{signal.Signals(-result.returncode).name}}")
if result.returncode:
    sys.exit(result.returncode)
kir.unlink()

output = Path(sys.argv[4])
shutil.copyfile({str(compiler)!r}, output)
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
    parser.add_argument("--prebuilt-kova", "--bootstrap-kova", type=Path, help="Already-built kova for the probe")
    parser.add_argument("--prebuilt-backend-rsp", "--backend-rsp", type=Path,
                        help="Backend response file beside kova by default")
    parser.add_argument("--full-cold-bootstrap", action="store_true", help="Build the compiler from the LLVM bitcode seed")
    parser.add_argument("--jobs", type=positive_int, default=2, help="Parallel build jobs (default: 2)")
    args = parser.parse_args()

    source = args.source_dir.resolve()
    fast = False
    if not args.full_cold_bootstrap:
        compiler = args.prebuilt_kova
        if compiler is None:
            missing = "no prebuilt compiler was specified"
        elif not compiler.is_file():
            missing = f"prebuilt compiler is unavailable at {compiler}"
        else:
            compiler = compiler.resolve()
            backend_rsp = (args.prebuilt_backend_rsp or compiler.with_name("keel_backend_libs.rsp")).resolve()
            fast = backend_rsp.is_file()
            missing = f"prebuilt backend response file is unavailable at {backend_rsp}"
        if not fast:
            print(f"Falling back to cold bootstrap because {missing}.", file=sys.stderr)
    if args.full_cold_bootstrap:
        print("[bootstrap] selected mode: full cold bootstrap", flush=True)
    elif fast:
        print("[bootstrap] selected mode: prebuilt compiler-only", flush=True)
    else:
        print("[bootstrap] selected mode: full cold bootstrap fallback", flush=True)

    with tempfile.TemporaryDirectory(prefix="keel-bootstrap-deps-") as temporary:
        workspace = Path(temporary)
        clone = workspace / "source"
        timed("copy", lambda: copy_source_tree(source, clone, fast=fast))
        if fast and (compiler.parent.parent / "std").is_dir():
            from migrated_l3.compiler_sidecar import stage_shared_bridge

            # An installed stdlib takes precedence over the input's source tree.
            bin_dir = workspace / "bin"
            bin_dir.mkdir()
            relocated = Path(shutil.copy2(compiler, bin_dir))
            stage_shared_bridge(compiler, relocated)
            compiler = relocated
        build = workspace / "build"
        configure = [args.cmake, "-S", str(clone), "-B", str(build), "-G", args.generator]
        cache_values = {
            "CMAKE_BUILD_TYPE": args.build_type,
            "Python3_EXECUTABLE": sys.executable,
            "KEEL_BOOTSTRAP_FROM_SEED": "OFF" if fast else "ON",
        }
        probe = workspace / "bootstrap_probe.py"
        if fast:
            write_bootstrap_probe(probe, compiler)
            cache_values["KOVA_BOOTSTRAP"] = str(probe)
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
        timed("configure", lambda: run(configure))

        build_command = [
            args.cmake, "--build", str(build), "-j", str(args.jobs)
        ]
        stage1_output = build / "stage1-bin" / ("kova.exe" if os.name == "nt" else "kova")
        probe_log = probe.with_suffix(".log")
        bootstrap_message = BOOTSTRAP_MESSAGE if fast else COLD_BOOTSTRAP_MESSAGE
        build_number = 0

        def invoke_build(*, target: str = "kova", expect_failure: bool = False) -> str:
            nonlocal build_number
            build_number += 1
            return timed(
                f"build {build_number}",
                lambda: run([*build_command, "--target", target], expect_failure=expect_failure),
            )

        def check_build(message: str, *, invoked: bool, runs: int) -> None:
            output = invoke_build()
            if (bootstrap_message in output) != invoked:
                raise AssertionError(f"{message}\n{output}")
            if fast:
                actual_runs = len(probe_log.read_bytes().splitlines()) if probe_log.exists() else 0
                if actual_runs != runs:
                    raise AssertionError(f"{message}: expected {runs} probe invocations, got {actual_runs}\n{output}")

        check_build("cold build should invoke Stage-1 bootstrap", invoked=True, runs=1)
        if fast:
            version = run([str(stage1_output), "--version"])
            if not version.strip():
                raise AssertionError("built compiler did not report a version")

        vec = clone / "std/collections/vec.kova"
        append_marker(vec, "bootstrap dependency regression marker", output=stage1_output)
        check_build("changing std/collections/vec.kova should rebuild Stage-1", invoked=True, runs=2)

        stage1_test = clone / "compiler/tests/native_spawn.kova"
        append_marker(stage1_test, "bootstrap test-source regression marker", output=stage1_output)
        check_build("changing compiler/tests should leave Stage-1 up to date", invoked=False, runs=2)

        vec.unlink()
        # The query index also requires Vec. Build the same Stage-1 edge
        # directly so an index error cannot preempt the compiler diagnostic.
        deleted_build = invoke_build(target="keel_stage1_executable", expect_failure=True)
        if "cannot resolve imported module `vec`" not in deleted_build:
            raise AssertionError(f"deleting std/collections/vec.kova did not report the missing import\n{deleted_build}")


if __name__ == "__main__":
    main()
