"""Exercise the real import table with the compiler's domain-owned storage."""
from pathlib import Path
import os
import subprocess
import tempfile

root = Path(__file__).resolve().parents[2]/"compiler"
source = (root/"state_core.kova").read_text()
for file in root.rglob("*.kova"):
    text = file.read_text()
    for name in ("st_package_imports", "st_lazy_imports", "st_bind_locals", "st_test_todos"):
        assert name + "(" not in text, file
    if file.name != "state_core.kova":
        assert ".package_imports" not in text and "st_sub_imports(" not in text, file


def block(name):
    pos = source.index(name)
    return source[pos:source.index("\n}", pos)+2] + "\n"


program = "package table_probe\n\nimport stage1.storage.vec.{DomainVec}\n"
program += "import stage1.test_manifest.{TestTodoCase, test_todo_selector}\n"
program += block("struct PackageImport {")
program += block("struct PackageImportTable {")
program += block("struct LazyImport {")
program += block("struct ImportSubState {")
program += """
extern "C" fn calloc(count: i64, width: i64) -> i64
extern "C" fn free(ptr: i64)
struct InputScope { imports: *mut ImportSubState, }
fn st_sub_imports(st: InputScope) -> *mut ImportSubState { return st.imports }
"""
for operation in ("package_import_count", "package_import_at", "append_package_import",
                  "lazy_import_count", "lazy_import_at", "append_lazy_import", "drop_lazy_imports",
                  "append_test_todo", "test_todo_count", "test_todo_at"):
    program += block("fn " + operation + "(")
program += """
fn main() -> i64 {
    let raw = unsafe { calloc(1, builtin.size_of[ImportSubState]()) }
    let address = unsafe { ptr.from_addr[*mut ImportSubState](builtin.lossy_to[usize](raw)) }
    unsafe { *address = ImportSubState {
        lazy_imports: DomainVec[LazyImport].new(),
        package_imports: PackageImportTable { rows: DomainVec[PackageImport].new() },
        bind_locals: DomainVec[String].new(), test_todos: DomainVec[TestTodoCase].new(),
    } }
    let st = InputScope { imports: address }
    let mut i: i64 = 0
    while i < 257 {
        append_lazy_import(st, LazyImport { module: i, path: "p", binding: "q", item: "" })
        append_test_todo(st, TestTodoCase {
            index: i, name: "sample", reason: "pending", file: "input.kova",
            line: i + 1, col: 3, offset: i * 2, length: 1,
        })
        let id = append_package_import(st, PackageImport {
            module: 4, position: i, end: i + 1, owner: "p", path: "p",
            binding: "q", item: "q", compat_module: -1, distribution: false,
        })
        assert_eq(id, i)
        assert_eq(package_import_count(st), i + 1)
        i += 1
    }
    let initial = package_import_count(st)
    for j in 0..initial {
        let binding = package_import_at(st, j)
        let new_id = append_package_import(st, PackageImport {
            module: 5, position: binding.position, end: binding.end,
            owner: binding.owner, path: binding.path, binding: binding.binding,
            item: binding.item, compat_module: binding.compat_module,
            distribution: binding.distribution,
        })
        assert_eq(new_id, initial + j)
    }
    assert_eq(package_import_count(st), 514)
    assert_eq(lazy_import_count(st), initial)
    assert_eq(test_todo_count(st), initial)
    for k in 0..initial {
        assert_eq(lazy_import_at(st, k).module, k)
        let todo = test_todo_at(st, k)
        assert_eq(todo.index, k)
        assert_eq(todo.line, k + 1)
        assert_eq(todo.offset, k * 2)
        assert_eq(todo.reason, "pending")
        if k == 256 { assert_eq(test_todo_selector(todo.index), "--keel-test-todo=256") }
        assert_eq(package_import_at(st, k).position, k)
        assert_eq(package_import_at(st, k).module, 4)
        assert_eq(package_import_at(st, initial + k).position, k)
        assert_eq(package_import_at(st, initial + k).module, 5)
    }
    drop_lazy_imports(st)
    unsafe { (*address).package_imports.rows.drop() }
    unsafe { (*address).bind_locals.drop() }
    unsafe { (*address).test_todos.drop() }
    unsafe { free(raw) }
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
