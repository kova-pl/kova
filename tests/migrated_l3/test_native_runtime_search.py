#!/usr/bin/env python3
"""Check archive lookup diagnostics and platform-specific build names."""

import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from backend_probe import PROBE_IMPORTS, build_probe


PROBE = PROBE_IMPORTS + """
fn probe_main() -> i64 {
    let archive = lil_native_archive(unsafe { keel_argv(1) }, unsafe { keel_argv(2) },
        unsafe { keel_argv(3) }, unsafe { keel_argv(4) }, unsafe { keel_argv(5) } == "1") catch message {
        unsafe { keel_eprintln(message) }
        return 1
    }
    println(archive)
    return 0
}
"""


def check_search(root, probe):
    bin_dir, lib, build = (root / name for name in ("bin", "lib", "build"))
    configured = root / "external" / "custom-runtime.a"
    configured.mkdir(parents=True)
    bin_dir.mkdir()
    build.mkdir()
    for name in ("libkeel_rt.a", "libkeel_crypto_rt.a", "libkeel_rt_compact.a"):
        is_main = name == "libkeel_rt.a"
        built = build / name
        adjacent = bin_dir / name

        def lookup(build_path):
            return subprocess.run(
                [probe, bin_dir.as_posix(), configured.as_posix(), build_path.as_posix(),
                 name, str(int(is_main))],
                capture_output=True, encoding="utf-8", timeout=10,
            )

        missing = lookup(built)
        candidates = [adjacent]
        if is_main:
            candidates.append(configured)
        candidates.extend((configured.parent / name, lib / name, built))
        expected = [f"native runtime archive `{name}` not found", "Searched paths"]
        expected.extend(f"  {path.as_posix()}" for path in candidates)
        assert missing.returncode == 1 and missing.stderr.splitlines() == expected, missing

        built.touch()
        adjacent.mkdir()
        fallback = lookup(built)
        assert (fallback.returncode, fallback.stdout.strip(), fallback.stderr) == (0, built.as_posix(), ""), fallback

        alternate_name = f"{built.stem.removeprefix('lib')}.lib"
        alternate = bin_dir / alternate_name
        alternate.touch()
        platform = lookup(build / alternate_name)
        assert (platform.returncode, platform.stdout.strip(), platform.stderr) == (0, alternate.as_posix(), ""), platform


if __name__ == "__main__":
    with TemporaryDirectory(
        prefix="keel-runtime-search-", ignore_cleanup_errors=(os.name == "nt")
    ) as directory:
        root = Path(directory).resolve()
        probe = build_probe(Path(sys.argv[1]).resolve(), root, PROBE)
        check_search(root, probe)
