"""Run the same collection probes with the portable seed and Stage-1.

    python3 tests/tooling/test_v051_bootstrap_api.py build
"""

import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile


SHARED = """\
import std.collections.{HashMap, Vec}

struct Origin { root: i64 }

fn lookup(mut origins: HashMap[i64, Origin], key: i64) -> Origin {
    if origins.contains(key) { return origins.index_get(key) }
    return Origin { root: key }
}

fn main() -> i64 {
    let mut origins = HashMap[i64, Origin].new()
    let _ = origins.insert(1, Origin { root: 17 })
    let mut rows = Vec[i64].with_capacity(1)
    rows.push(lookup(mut origins, 1).root)
    rows.push(lookup(mut origins, 25).root)
    if rows.len() != 2 { return 1 }
    return rows.index_get(0) + rows.index_get(1)
}
"""

LEGACY = """\
import std.collections.{HashMap, Vec}

fn main() -> i64 {
    let mut origins = HashMap[i64, i64].new()
    let _ = origins.insert(1, 17)
    let mut rows = Vec[i64].with_capacity(1)
    rows.push(25)
    let a = origins.get(1) ?? 0
    let b = rows.get(0) ?? 0
    return a + b
}
"""

BORROWED = """\
import std.collections.{HashMap, Vec}

fn main() -> i64 {
    let mut origins = HashMap[i64, i64].new()
    let _ = origins.insert(1, 17)
    let mut rows = Vec[i64].with_capacity(1)
    rows.push(25)
    let transferred = move rows
    let Some(a) = origins.get(1) else { return 1 }
    let Some(b) = transferred.get(0) else { return 2 }
    return a[0] + b[0]
}
"""

DUPLICATE = """\
import std.collections.{Vec}

fn main() -> i64 {
    let mut rows = Vec[i64].with_capacity(1)
    rows.push(21)
    let copy = rows
    return rows.index_get(0) + copy.index_get(0)
}
"""


def probe(build, root, source, seed, reject=None):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "main.kova"
        binary = Path(tmp) / "probe"
        path.write_text(source)
        library = build / "stage0-sources" if seed else root
        compiler = build / ("stage1-seed-bin/kova-seed" if seed else "kova")
        env = dict(os.environ, KEEL_INSTALLED_ROOT=str(library),
                   KOVA_STD_DIR=str(library / "std"), KEEL_STD_DIR=str(library / "std"),
                   KEEL_SOURCE_ROOT=str(root), KEEL_RT_LIB=str(build / "libkeel_rt.a"),
                   KEEL_CGU_COUNT="1", KEEL_FRONTEND_CACHE="0", KEEL_CGU_CACHE="0",
                   KEEL_NO_CACHE="1", KEEL_GLOBAL_CACHE_DIR=tmp)
        if reject:
            result = subprocess.run([compiler, "check", path, "--format=json"],
                                    cwd=root, env=env, capture_output=True, text=True)
            if result.returncode != 1:
                raise AssertionError(f"expected check failure, got {result}")
            diagnostics = json.loads(result.stdout)["targets"][0]["diagnostics"]
            for line, code, message in reject:
                if not any(d["code"] == code and d["line"] == line
                           and Path(d["file"]).resolve() == path.resolve()
                           and message in d["message"] for d in diagnostics):
                    raise AssertionError(f"expected {code} on line {line}, got {diagnostics}")
            return
        cmd = [compiler, "build", path, "-o", binary]
        if seed:
            cmd.append(f"--link-lib={build}/libkeel_seed_context_compat.a")
        subprocess.run(cmd, env=env, cwd=root, check=True)
        code = subprocess.run([binary], cwd=tmp).returncode
        if code != 42:
            raise AssertionError(f"{compiler}: expected 42, got {code}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build", type=Path)
    build = parser.parse_args().build.resolve()
    # Match the bundled std path recognized by the built compiler.
    cache = (build / "CMakeCache.txt").read_text()
    root = Path(next(line.partition("=")[2] for line in cache.splitlines()
                     if line.startswith("CMAKE_HOME_DIRECTORY:INTERNAL=")))
    probe(build, root, SHARED, True)
    probe(build, root, SHARED, False)
    probe(build, root, LEGACY, True)
    probe(build, root, BORROWED, False)
    probe(build, root, LEGACY, False, reject=[
        (8, "E0202", "expected []i64, found i64"),
        (9, "E0202", "expected []i64, found i64"),
    ])
    probe(build, root, DUPLICATE, False, reject=[(6, "E0713", "rows")])
    print("PASS portable seed and Stage-1 collections (4 native programs, 2 rejection cases)")
