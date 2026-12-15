#!/usr/bin/env python3
"""Check native runtime archive precedence through a relocated compiler."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from compiler_sidecar import stage_shared_bridge


def dependency_path(path):
    if sys.platform == "darwin":
        return os.fsencode(path) + b"\0"
    return os.fsencode(path).replace(b" ", b"\\ ").replace(b"#", b"\\#").replace(b"$", b"$$")


def run(args, cwd, env, timeout):
    result = subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)
    assert result.returncode == 0, (args, result.returncode, result.stdout, result.stderr)


def check_archive_precedence(root, compiler, std, fixture, archives):
    bin_dir, installed, external = (root / name for name in ("bin", "lib", "external"))
    for directory in (bin_dir, installed, external):
        directory.mkdir()

    relocated = Path(shutil.copy2(compiler, bin_dir))
    stage_shared_bridge(compiler, relocated)
    shutil.copytree(std, root / "std")
    shutil.copytree(std.parent / "core", root / "core")
    source = Path(shutil.copy2(fixture, root))
    names = ("libkeel_rt.a", "libkeel_crypto_rt.a", "libkeel_rt_compact.a", "libkova_rt_core.a")
    adjacent_paths = tuple(bin_dir / name for name in names)
    installed_paths = tuple(installed / name for name in names)
    override_paths = (external / "custom-runtime.a", *(external / name for name in names[1:]))
    for paths in (adjacent_paths, installed_paths, override_paths):
        for archive, path in zip(archives, paths, strict=True):
            shutil.copyfile(archive, path)

    dependencies = root / "link-dependencies"
    output = root / "ed25519"
    link_args = (
        ["--link-lib=-dependency_info", f"--link-lib={dependencies}"]
        if sys.platform == "darwin" else [f"--link-lib=--dependency-file={dependencies}"]
    )

    def build_and_run(case, expected, override=None):
        # A cached compiler may have been linked in a different build directory.
        env = {**os.environ, "KEEL_CACHE_DIR": str(root / case), "KEEL_GLOBAL_CACHE": "0",
               "KEEL_BACKEND_RSP": str(archives[0].with_name("keel_backend_libs.rsp"))}
        for name in ("KEEL_RT_LIB", "KEEL_STD_DIR", "KEEL_CRASH_OUT", "KEEL_BENCH_BUILD"):
            env.pop(name, None)
        if override is not None:
            env["KEEL_RT_LIB"] = str(override)
        dependencies.unlink(missing_ok=True)
        output.unlink(missing_ok=True)
        run([relocated, "build", source, "--release", "-o", output, *link_args], root, env, 60)
        inputs = dependencies.read_bytes()
        for path in expected:
            assert dependency_path(path) in inputs, (case, "missing link input", path)
        for path in (*adjacent_paths, *installed_paths, *override_paths, *archives):
            if path not in expected:
                assert dependency_path(path) not in inputs, (case, "unexpected link input", path)
        run([output], root, env, 30)

    build_and_run("adjacent", adjacent_paths, override_paths[0])
    for path in adjacent_paths:
        path.unlink()
    adjacent_paths[1].mkdir()
    build_and_run("override", override_paths, override_paths[0])
    build_and_run("installed", installed_paths)
    for path in installed_paths:
        path.unlink()
    for path in adjacent_paths:
        path.mkdir(exist_ok=True)
    invalid_override = external / "directory.a"
    invalid_override.mkdir()
    for path in override_paths[1:]:
        path.unlink()
    build_and_run("build", archives, invalid_override)


if __name__ == "__main__":
    compiler, std, fixture, *archives = map(lambda path: Path(path).resolve(), sys.argv[1:])
    with TemporaryDirectory(
        prefix="keel-relocated-crypto-", ignore_cleanup_errors=(os.name == "nt")
    ) as directory:
        check_archive_precedence(Path(directory).resolve(), compiler, std, fixture, archives)
