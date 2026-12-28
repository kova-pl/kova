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


def main(compiler):
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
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
