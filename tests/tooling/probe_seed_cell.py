"""Run python3 tests/tooling/probe_seed_cell.py BUILD against a source bootstrap.

Bootstrapping must be able to compile and run ordinary UnsafeCell code before
the native Kova runtime core archive exists. Use the staged SDK's byte-count
constructor and the same response file as the portable producer.
"""

import argparse
import os
from pathlib import Path
import subprocess
import tempfile


SOURCE = """import std.mem.{ArenaMgr, UnsafeCell}
fn main() -> i64 {
    let scratch = ArenaMgr.create(BUDGET)
    defer scratch.destroy()
    let before = scratch.used()
    let result = with (mem: scratch) {
        let cell = UnsafeCell[i64].new(41)
        let alias = cell
        alias.set(cell.get() + 1)
        cell.get()
    }
    if scratch.used() <= before { return 9 }
    return result
}
"""


def probe(build: Path) -> None:
    cache = (build / "CMakeCache.txt").read_text()
    root = Path(next(line.partition("=")[2] for line in cache.splitlines()
                     if line.startswith("CMAKE_HOME_DIRECTORY:INTERNAL=")))
    seed = build / "stage1-seed-bin/kova-seed"
    sources = build / "stage0-sources"
    response = build / "keel_bootstrap_libs.rsp"
    if "libkova_rt_core.a" in response.read_text():
        raise AssertionError("expected a source bootstrap without the native runtime core")
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ, KEEL_SOURCE_ROOT=str(root), KEEL_INSTALLED_ROOT=str(sources),
                   KOVA_STD_DIR=str(sources / "std"), KEEL_STD_DIR=str(sources / "std"),
                   KEEL_CGU_CACHE="0", KEEL_FRONTEND_CACHE="0", KEEL_GLOBAL_CACHE_DIR=tmp,
                   KEEL_CGU_COUNT="1", KEEL_CGU_JOBS="1", KEEL_RT_LIB=str(build / "libkeel_rt.a"),
                   KEEL_BACKEND_RSP=str(response), KOVA_BOOTSTRAP_WITHOUT_RT_CORE="1")
        for budget, status in ((65536, 42), (64, 101)):
            source = Path(tmp) / f"cell{budget}.kova"
            binary = source.with_suffix(".exe" if os.name == "nt" else "")
            source.write_text(SOURCE.replace("BUDGET", str(budget)))
            subprocess.run([seed, "build", "--self-link", "--opt=2", source,
                            f"--link-lib={build / 'libkeel_seed_context_compat.a'}", "-o", binary],
                           cwd=root, env=env, check=True, timeout=90)
            result = subprocess.run([binary], cwd=tmp, capture_output=True, text=True, timeout=30)
            if result.returncode != status:
                raise AssertionError(f"budget {budget}: expected {status}, got {result}")
            if status == 101 and "UnsafeCell allocation failed" not in result.stderr:
                raise AssertionError(f"unexpected trap: {result.stderr}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build", type=Path)
    probe(parser.parse_args().build.resolve())
    print("PASS portable UnsafeCell scope, alias and allocation failure")
