"""Exercise loader and analysis cache operations with no driver linked."""
import pytest


@pytest.mark.parametrize("opt", [0, 2])
def test_request_local_cache_port(kova, opt):
    source = kova.source("main.kova", """
package kova_stage1
import stage1.frontend_cache_port
import stage1.frontend_sources
import stage1.storage.vec.{DomainVec}

fn bind(record: DomainVec[String]) -> FrontendCachePort {
    return FrontendCachePort {
        mode: || { record.len() },
        patch_file: || { record.index_get(0) },
        changed_package: || { "pkg" },
        project_signatures: || { true },
        bmeta: |path| { path + ".bmeta" },
        imports: |path| { path },
        note_loaded: |project, path, source, bmeta, projected| {
            assert(project == 7 && path == "file" && source == "input" && bmeta.text == "meta" && !projected)
            record.push(path)
        },
        record_imports: |path, display, imports| { record.push(path + display + imports) },
        record_dependency: |path, dependency| { record.push(path + dependency) },
        record_surface: |file, source, surface, shape, headers| { record.push(file + source + surface + shape + headers) },
        builtin_fallback: |name| { record.push(name) },
        store_package: |name, files, functions, has_main, body| {
            record.push(name + files + functions + body)
            has_main
        },
    }
}

fn main() {
    assert(frontend_cache_mode(None) == 0)
    assert(frontend_cache_store_package(None, "", "", "", 1, "") == 0)
    let rows = DomainVec[String].new()
    defer rows.drop()
    let port = Some(bind(rows))
    frontend_cache_note_loaded(port, 7, "file", "input", HpbBmetaRead { text: "meta" }, false)
    assert(frontend_cache_mode(port) == 1)
    assert(frontend_cache_patch_file(port) == "file")
    assert(frontend_cache_changed_package(port) == "pkg")
    assert(frontend_cache_project_signatures(port))
    assert(frontend_cache_bmeta(port, "x") == "x.bmeta")
    assert(frontend_cache_imports(port, "y") == "y")
    frontend_cache_record_imports(port, "1", "2", "3")
    frontend_cache_record_dependency(port, "4", "5")
    frontend_cache_record_surface(port, "6", "7", "8", "9", "a")
    frontend_cache_builtin_fallback(port, "test")
    assert(frontend_cache_store_package(port, "b", "c", "d", 1, "e") == 1)
    assert(frontend_cache_mode(port) == 6)
    assert(rows.index_get(1) == "123" && rows.index_get(2) == "45")
    assert(rows.index_get(3) == "6789a" && rows.index_get(4) == "test")
    assert(rows.index_get(5) == "bcde")
    let other = DomainVec[String].new()
    defer other.drop()
    let second = Some(bind(other))
    frontend_cache_builtin_fallback(second, "other")
    assert(frontend_cache_mode(second) == 1)
    assert(frontend_cache_mode(port) == 6)
}
""")
    kova.run("run", source, f"--opt={opt}", "--verify-llvm")
