"""Exercise actual imports, typed HIR diagnostics and native code generation."""
from pathlib import Path
import os
import subprocess
import sys
import tempfile

GOOD = """
package main
@obs_probe(on: "OrderEngine.match")
pub fn watch_latency(latency_ns: u64, order_cents: i64) -> bool {
    if order_cents > 1000000 && latency_ns > 5000000 { return true }
    return false
}
struct Quote { bid: i64, ask: i64 }
@obs_probe
pub fn select_price(q: Quote, buy: bool) -> i64 {
    if buy { return q.ask } else { return q.bid }
}
@obs_probe
pub fn bounded() -> bool { for i in 0..16 {} ; return true }
@obs_probe
pub fn shifts(x: u32) -> u32 {
    let mut y = x << 31
    y >>= 1
    y <<= 0
    return y >> 31
}
@obs_probe
pub fn zero() -> i64 { return 0 * 17 }
fn main() -> i32 { return 0 }
"""
BAD = """
package main
@obs_probe
fn left(x: u32, n: u32) -> u32 { return x << n }
@obs_probe
fn right(x: i64, n: i64) -> i64 { return x >> n }
@obs_probe
fn wide(x: u8) -> u8 { return x << 8 }
@obs_probe
fn negative(x: i64) -> i64 { return x >> -1 }
@obs_probe
fn update_left(x: u32, n: u32) -> u32 { let mut y = x; y <<= n; return y }
@obs_probe
fn update_right(x: u32, n: u32) -> u32 { let mut y = x; y >>= n; return y }
@obs_probe
fn recursive() -> bool { return recursive() }
fn mutual_b() -> bool { return mutual_a() }
@obs_probe
fn mutual_a() -> bool { return mutual_b() }
@obs_probe
fn over() { for i in 0..17 {} }
@obs_probe
fn dynamic(n: i64) { for i in 0..n {} }
fn helper(n: bool) { while n {} }
@obs_probe
fn transitive(n: bool) { helper(n) }
@sensitive
struct Secret { n: u64 }
@obs_probe
fn reveal(s: Secret) -> u64 { return s.n }
@obs_probe
fn result_ok(s: Result[Secret, i64]) -> bool { return true }
@obs_probe
fn result_err(s: Result[i64, Secret]) -> bool { return true }
struct Large { values: [64]i64 }
@obs_probe
fn too_large(s: Large) -> bool { return true }
struct Inner { x: []mut i64 }
struct Outer { inner: Inner }
@obs_probe
fn nested(t: Outer) -> bool { return true }
fn main() -> i32 { return 0 }
"""

for i in range(15):
    inner = "Secret" if i == 0 else f"Layer{i-1}"
    BAD += f"struct Layer{i} {{ inner: {inner} }}\n"
BAD += "@obs_probe\nfn deep(s: Layer14) -> bool { return true }\n"


def run(*args):
    return subprocess.run([sys.argv[1], *args], text=True, timeout=270,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

with tempfile.TemporaryDirectory(dir=os.getenv("KOVA_GATE_BUILD_DIR", "/tmp/bld-053-obs-s6")) as work:
    src = Path(work) / "probe.kova"
    src.write_text(GOOD)
    result = run("build", src, "--emit-obj", "--export-only", "-o", Path(work) / "probe.o")
    assert result.returncode == 0, result.stdout
    src.write_text(BAD)
    result = run("check", src)
    assert result.returncode != 0, result.stdout
    for name in ("recursive", "mutual_a", "over", "dynamic", "transitive", "too_large"):
        assert any("obs_probe_unbounded_cost" in line and name in line
                   for line in result.stdout.splitlines()), result.stdout
    for name in ("left", "right", "wide", "negative", "update_left", "update_right"):
        assert any("@no_panic" in line and f"`{name}`" in line
                   for line in result.stdout.splitlines()), result.stdout
    for name in ("reveal", "deep", "result_ok", "result_err"):
        assert any("E0295" in line and f"`{name}`" in line
                   for line in result.stdout.splitlines()), result.stdout
    assert "nested" in result.stdout, result.stdout
