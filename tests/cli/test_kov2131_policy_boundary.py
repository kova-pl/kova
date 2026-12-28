"""Check independent consumers. Never execute a forged provider or raw operation."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile


IMPORTS = """import std.mem.{MemManager, MemPolicy, PoolMgr, PolicyMgr,
    custom_mem_alloc, custom_mem_destroy, custom_mem_used}
"""
CALLBACK = """struct Gate { pool: PoolMgr, backing: dyn MemManager }
impl MemPolicy for Gate {
    pub fn admit(self, size: i64, align: i64) -> bool {
        ADMISSION
        return true
    }
    pub fn record(self, size: i64, align: i64, success: bool) -> void {
        METER
    }
}
fn adapt(pool: PoolMgr, policy: Gate) -> PolicyMgr { return PolicyMgr.new(pool, policy) }
"""
OPERATIONS = (
    "self.backing.reset()",
    "self.pool.reset()",
    "self.pool.destroy()",
    "let _ = self.pool.free_slot(size)",
    "let _ = custom_mem_alloc(size, size, align)",
    "custom_mem_destroy(size)",
    "let _ = custom_mem_used(size)",
)
FORGERY = """import std.mem.{MemManager, MemPolicy}
struct PolicyMgr {}
impl MemPolicy for PolicyMgr {
    pub fn admit(self, size: i64, align: i64) -> bool { return true }
    pub fn record(self, size: i64, align: i64, success: bool) -> void {}
}
impl MemManager for PolicyMgr {
    pub fn alloc_bytes(self, size: i64, align: i64) -> i64 { return size }
    pub fn reset(self) -> void {}
    pub fn used_bytes(self) -> i64 { return 0 }
}
"""


def probe(compiler, root, name, body, denied=None, code="E0223"):
    path = root / f"{name}.kova"
    source = f"package {name}\n{body}\nfn main() -> i64 {{ return 0 }}\n"
    path.write_text(source, encoding="utf-8")
    result = subprocess.run([compiler, "check", path, "--format=json"], cwd=root,
                            capture_output=True, text=True, timeout=60)
    data = json.loads(result.stdout)
    errors = [(item["code"], item["line"], Path(item["file"]).resolve())
              for part in [data, *data.get("targets", [])]
              for item in part.get("diagnostics", []) if item["code"].startswith("E")]
    expected = []
    if denied:
        line = source[:source.index(denied)].count("\n") + 1
        expected.append((code, line, path.resolve()))
    if (result.returncode, errors) != (int(bool(expected)), expected):
        raise AssertionError((name, expected, result.stdout, result.stderr))


def run_packages(compiler, packages, consumer):
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        (root / "mod.kova").write_text('Mod { name: "boundary", paths: ["src"] }\n')
        for name, body in packages.items():
            folder = root / "src" / name
            folder.mkdir(parents=True)
            (folder / f"{name}.kova").write_text(f"package {name}\n{body}")
        path = root / "src" / "main.kova"
        path.write_text("package main\n" + consumer)
        return subprocess.run([compiler, "run", "--opt=0", path], cwd=root, check=True,
                              stdout=subprocess.PIPE, text=True, timeout=90).stdout


def same_names(compiler):
    packages = {}
    for name, value in (("first", 11), ("second", 22)):
        packages[name] = f"""
pub trait Probe {{ pub fn read(self) -> i64 }}
pub struct Item {{ pub value: i64 }}
impl Probe for Item {{
    pub fn read(self) -> i64 {{ return self.value + {value} }}
}}
fn dispatch(item: dyn Probe) -> i64 {{ return item.read() }}
pub fn read_{name}() -> i64 {{ return dispatch(Item {{ value: 1 }}) }}
"""
    run_packages(compiler, packages, """
import first.{read_first}
import second.{read_second}
fn main() -> i64 {
    assert_eq(read_first(), 12)
    assert_eq(read_second(), 23)
    return 0
}
""")


POLICY = """
import std.mem.{MemPolicy}
pub struct Gate { pub limit: i64 }
impl MemPolicy for Gate {
    pub fn admit(self, size: i64, align: i64) -> bool { return size <= self.limit }
    pub fn record(self, size: i64, align: i64, success: bool) -> void {}
}
"""


def imported_policy(compiler):
    run_packages(compiler, {"gates": POLICY}, """
import gates.{Gate}
import std.mem.{ByteSize, MemPolicy, PolicyMgr, QuotaArenaMgr}
fn main() -> i64 {
    let arena = QuotaArenaMgr.create(ByteSize.b(1024))
    let gate = Gate { limit: 16 }
    let manager = PolicyMgr.new(arena, gate)
    assert_eq(manager.alloc_bytes(32, 8), 0)
    assert_eq(manager.used_bytes(), 0)
    if manager.alloc_bytes(16, 8) == 0 { return 1 }
    unsafe { arena.destroy() }
    return 0
}
""")


def shared_record(compiler):
    output = run_packages(compiler, {"meter": """
import std.mem.{MemPolicy}
pub fn observe[T](policy: dyn MemPolicy, value: T) -> T {
    policy.record(17, 8, true)
    return value
}
"""}, """
import meter.{observe}
import std.mem.{MemPolicy}
struct Meter { expected: i64 }
impl MemPolicy for Meter {
    pub fn admit(self, size: i64, align: i64) -> bool { return false }
    pub fn record(self, size: i64, align: i64, success: bool) -> void {
        if size == self.expected && align == 8 && success { println("recorded") }
    }
}
fn main() -> i64 {
    let meter = Meter { expected: 17 }
    assert_eq(observe[i64](meter, 42), 42)
    return 0
}
""")
    if output.splitlines().count("recorded") != 1:
        raise AssertionError(output)


def shared_dispatch(compiler):
    run_packages(compiler, {"reader": """
pub trait Probe {
    pub fn first(self) -> i64
    pub fn read(self) -> i64
}
pub fn sample[T](item: dyn Probe, value: T) -> T {
    assert_eq(item.read(), 17)
    return value
}
"""}, """
import reader.{Probe, sample}
struct Item { value: i64 }
impl Probe for Item {
    pub fn first(self) -> i64 { return 0 }
    pub fn read(self) -> i64 { return self.value }
}
fn main() -> i64 {
    let item = Item { value: 17 }
    assert_eq(sample[i64](item, 42), 42)
    return 0
}
""")


def manager_bounds(compiler):
    run_packages(compiler, {"gates": POLICY}, """
import gates.{Gate}
import std.mem.{ByteSize, MemManager, MemPolicy, PolicyMgr, QuotaArenaMgr}
fn usage[T: MemManager](manager: T) -> i64 { return manager.used_bytes() }
fn erased(manager: dyn MemManager) -> i64 { return usage(manager) }
fn main() -> i64 {
    let arena = QuotaArenaMgr.create(ByteSize.b(1024))
    let gate = Gate { limit: 32 }
    let inner = PolicyMgr.new(arena, gate)
    let outer = PolicyMgr.new(inner, gate)
    assert_eq(usage(inner), 0)
    assert_eq(usage(outer), 0)
    assert_eq(erased(outer), 0)
    unsafe { arena.destroy() }
    return 0
}
""")


def main(compiler):
    same_names(compiler)
    imported_policy(compiler)
    shared_record(compiler)
    shared_dispatch(compiler)
    manager_bounds(compiler)
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        probe(compiler, root, "untrusted_policy", """
trait MemPolicy { pub fn observe(self) -> void }
fn require_plain[T: NoDrop](value: T) -> void {}
fn reject(policy: dyn MemPolicy) -> void { require_plain(policy) }
""", "require_plain(policy)", "E0210")
        probe(compiler, root, "std.mem.extension", FORGERY, "package ", "E0925")
        probe(compiler, root, "std_mem_extension", FORGERY, "impl MemManager")
        for site in ("ADMISSION", "METER"):
            other = "METER" if site == "ADMISSION" else "ADMISSION"
            template = IMPORTS + CALLBACK.replace(other, "")
            for index, op in enumerate(OPERATIONS):
                name = f"probe_{site.lower()}_{index}"
                probe(compiler, root, name, template.replace(site, op), op)
                # Each operation requires its own lexical unsafe region.
                local = "unsafe { " + op + " }"
                probe(compiler, root, name + "_local", template.replace(site, local))
            escape = "let release = custom_mem_destroy"
            probe(compiler, root, "escape_" + site.lower(),
                  template.replace(site, "unsafe { " + escape + " }"), escape)


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve())
