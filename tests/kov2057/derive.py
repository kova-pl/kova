"""Smoke tests for the standard comparison and hash derive contracts."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[2]
EXE = Path(sys.argv[1]).resolve()
ENV = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KEEL_SOURCE_ROOT=str(ROOT),
           KOVA_STD_DIR=str(ROOT / "std"), KEEL_STD_DIR=str(ROOT / "std"),
           KEEL_FRONTEND_CACHE="0")


def invoke(command, source):
    with tempfile.TemporaryDirectory(prefix="kov2057-derive-") as folder:
        path = Path(folder) / "main.kova"
        path.write_text(source, encoding="utf-8", newline="\n")
        return subprocess.run([str(EXE), command, str(path)], cwd=ROOT, env=ENV,
                              capture_output=True, text=True, timeout=300)


positive = invoke("run", """package main
import std.cmp.{PartialEq, Eq, PartialOrd, Ord, Ordering}
import std.hash.{Hash, Hasher, DefaultHasher}
@derive(PartialEq, Eq, PartialOrd, Ord, Hash)
struct Pair { first: i64, second: i64 }
fn main() -> void {
    let a = Pair { first: 1, second: 9 }
    let b = Pair { first: 2, second: 0 }
    assert(!a.eq(b))
    assert(a.cmp(b) == Ordering.Less)
    assert(a.partial_cmp(b) == Some(Ordering.Less))
    let mut state = DefaultHasher.new()
    a.hash_into(mut state)
}
""")
assert positive.returncode == 0, positive.stdout + positive.stderr

negative = invoke("check", """package main
import std.hash.{Hash}
@derive(Hash)
struct FloatKey { value: f64 }
fn main() -> void {}
""")
assert negative.returncode != 0, "floating point must not acquire Hash by deriving"
assert "Hash" in negative.stdout + negative.stderr, negative.stdout + negative.stderr
print("PASS standard derive smoke tests")
