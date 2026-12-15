"""Exercise the real import table with the installed SDK's Vec."""
from pathlib import Path
import os
import subprocess
import tempfile

root = Path(__file__).resolve().parents[2]/"compiler"
source = (root/"state_core.kova").read_text()
for file in root.rglob("*.kova"):
    text = file.read_text()
    assert "st_package_imports(" not in text, file
    if file.name != "state_core.kova":
        assert ".package_imports" not in text, file


def block(name):
    pos = source.index(name)
    return source[pos:source.index("\n}", pos)+2] + "\n"


program = "package table_probe\n\nimport std.collections.{Vec}\n"
program += block("struct PackageImport {")
program += block("struct PackageImportTable {")
program += block("fn record_package_import(")
program += """
fn main() -> i64 {
    let mut table = PackageImportTable { rows: Vec[PackageImport].new() }
    let mut i: i64 = 0
    while i < 257 {
        let id = record_package_import(mut table, PackageImport {
            module: 4, position: i, end: i + 1, owner: "p", path: "p",
            binding: "q", item: "q", compat_module: -1, distribution: false,
        })
        assert_eq(id, i)
        assert_eq(table.rows.len(), i + 1)
        i += 1
    }
    let initial = table.rows.len()
    for j in 0..initial {
        let binding = table.rows.index_get(j)
        let new_id = record_package_import(mut table, PackageImport {
            module: 5, position: binding.position, end: binding.end,
            owner: binding.owner, path: binding.path, binding: binding.binding,
            item: binding.item, compat_module: binding.compat_module,
            distribution: binding.distribution,
        })
        assert_eq(new_id, initial + j)
    }
    assert_eq(table.rows.len(), 514)
    for k in 0..initial {
        assert_eq(table.rows.index_get(k).position, k)
        assert_eq(table.rows.index_get(k).module, 4)
        assert_eq(table.rows.index_get(initial + k).position, k)
        assert_eq(table.rows.index_get(initial + k).module, 5)
    }
    return 0
}
"""
with tempfile.TemporaryDirectory() as d:
    main = Path(d)/'main.kova'
    main.write_text(program)
    exe = Path(d)/'test'
    kova = os.environ.get('KOVA','kova')
    subprocess.run([kova,'check',str(main)],check=True)
    for mode in ([],['--release']):
        subprocess.run([kova,'build',str(main),'-o',str(exe),*mode],check=True)
        subprocess.run([str(exe)],check=True)
        print(mode or 'default','257 original + 257 generated records passed')
