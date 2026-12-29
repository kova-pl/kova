"""Check only. Never execute raw or uninitialized probes."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

MEM = "import std.mem.{MemManager, PoolMgr, QuotaArenaMgr}\n"
MAIN = "fn main() -> i64 { return 0 }\n"
# The default body only becomes a checked method through hdrv_emit_defaults.
DERIVED = MEM + """
trait Reclaim {
    pub fn release(self, m: PoolMgr) -> void { m.reset() }
}
@derive(Reclaim)
struct Manager { config: i64 }
"""
LINT_PROBE = MEM + """import std.collections.{Vec}
fn release(m: PoolMgr) -> void {
    for i in 0..2 {
        let mut v = Vec[i64].new()
        v.push(i)
    }
    m.reset()
}
"""
CASES = {
    "deferred": ("", """trait MemManager { pub fn reset(self) -> void }
struct PoolMgr {}
impl MemManager for PoolMgr { pub fn reset(self) -> void {} }
impl PoolMgr { fn destroy(self) -> void { self.reset() } }
fn release(m: PoolMgr) -> void { defer { m.destroy() } }
"""),
    "local_unsafe": ("", MEM + """
fn clean(m: PoolMgr, address: i64) -> void {
    unsafe { m.free_slot(address) }
    unsafe { m.reset() }
    unsafe { m.destroy() }
}
fn clean_dyn(m: dyn MemManager) -> void { unsafe { m.reset() } }
fn clean_generic[T: MemManager](m: T) -> void { unsafe { m.reset() } }
"""),
    "dyn_missing": ("E0223", MEM + """
struct Fake {}
fn consume(m: dyn MemManager) -> void {}
fn bind(m: Fake) -> void { unsafe { consume(m) } }
"""),
    "dyn_verified": ("", MEM + """
fn consume(m: dyn MemManager) -> void { unsafe { m.reset() } }
fn bind(m: PoolMgr) -> void { consume(m) }
"""),
    "dyn_shadow": ("E0223", """import std.mem as storage
trait MemManager { pub fn reset(self) -> void }
fn consume(m: dyn storage.MemManager) -> void {}
fn bind(m: dyn MemManager) -> void { consume(m) }
"""),
    "generic_consumer": ("", MEM + """import generic_relay.{clean}
trait Other { pub fn reset(self) -> void }
fn instantiate(m: PoolMgr) -> void { clean(m) }
"""),
    "alias": ("E0223", """import std.mem as storage
type Alias = storage.PoolMgr
fn release(m: Alias) -> void { m.destroy() }
"""),
    "reexport": ("E0223", """import relay.{Handle}
fn release(m: Handle) -> void { m.destroy() }
"""),
    "wrapper": ("E0223", MEM + """
fn unrelated(m: PoolMgr) -> void { m.reset() }
fn wrapper(m: PoolMgr) -> void { unsafe { unrelated(m) } }
"""),
    "derived": ("E0223", DERIVED),
    "no_derive": ("", DERIVED.replace("@derive(Reclaim)", "")),
    "bridge": ("E0223", """import std.mem.{custom_mem_destroy}
fn reclaim(address: i64) -> void { custom_mem_destroy(address) }
"""),
    "raw_read": ("E0223", """import std.mem.{custom_mem_used}
fn inspect(state: i64) -> i64 { return custom_mem_used(state) }
"""),
    "raw_allocate": ("E0223", """import std.mem.{custom_mem_alloc}
fn allocate(state: i64) -> i64 { return custom_mem_alloc(state, 8, 8) }
"""),
    "unsafe_bridge": ("", """import std.mem.{custom_mem_used}
fn inspect(state: i64) -> i64 { return unsafe { custom_mem_used(state) } }
"""),
    "policy": ("E0223 E0224 E0223", """import std.mem.{MemPolicy}
import std.mem.maybe_uninit.{uninit}
struct Gate {}
impl MemPolicy for Gate {
    pub fn admit(self, size: i64, align: i64) -> bool {
        let slot = uninit[i64]()
        return slot.assume_init() == size
    }
    pub fn record(self, size: i64, align: i64, success: bool) -> void {}
}
"""),
}


def check(compiler, directory, name, source):
    path = directory / f"{name}.kova"
    path.write_text(f"package probe_{name}\n{source}\n{MAIN}", encoding="utf-8")
    result = subprocess.run([compiler, "check", path, "--format=json"], cwd=directory,
                            capture_output=True, text=True, timeout=60,
                            env=dict(os.environ, Z3_BIN=str(directory / "absent-z3")), encoding="utf-8")
    data = json.loads(result.stdout)
    codes = [d["code"] for part in [data, *data.get("targets", [])]
             for d in part.get("diagnostics", [])]
    return result.returncode, codes


def main():
    compiler = Path(sys.argv[1]).resolve()
    with tempfile.TemporaryDirectory() as temp:
        directory = Path(temp)
        (directory / "relay.kova").write_text(
            "package relay\nimport std.mem.{PoolMgr}\npub type Handle = PoolMgr\n", encoding="utf-8")
        (directory / "generic_relay.kova").write_text(
            "package generic_relay\nimport std.mem.{MemManager}\n"
            "pub fn clean[T: MemManager](m: T) -> void { unsafe { m.reset() } }\n",
            encoding="utf-8")
        for name, (expected, source) in CASES.items():
            rc, codes = check(compiler, directory, name, source)
            actual = rc, [code for code in codes if code.startswith("E")]
            assert actual == (int(bool(expected)), expected.split()), (name, actual)

        # Suppress both HIR lint rules on the very function under test.
        # W0961 witnesses the pass running in the positive control.
        on = check(compiler, directory, "lint_on", LINT_PROBE)
        off = check(compiler, directory, "lint_off", LINT_PROBE.replace(
            "fn release", "@allow(W0960, W0961)\nfn release"))
        assert on[0] == off[0] == 1 and sorted(on[1]) == ["E0223", "W0961"], (on, off)
        assert off[1] == ["E0223"], (on, off)


if __name__ == "__main__":
    main()
