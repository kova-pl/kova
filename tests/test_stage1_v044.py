"""Exercise the v0.4.4 compiler changes through the public Stage-1 entry points."""

import difflib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from migrated_l3.compiler_sidecar import stage_distribution_compiler, stage_shared_bridge
from stage_stage1_test_harness import stage_fixture, stage_whitebox


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/stage1_conformance"


def invoke(compiler, args, cwd, *, source=None, env=None, status=0):
    result = subprocess.run(
        [compiler, *args], cwd=cwd, env=env, input=source,
        capture_output=True, timeout=600,
    )
    stdout = result.stdout.decode("utf-8", errors="replace")
    stderr = result.stderr.decode("utf-8", errors="replace")
    assert result.returncode == status, (args, result.returncode, stdout, stderr)
    return stdout


def backend_libraries(response):
    lines = iter(response.read_text(encoding="utf-8").splitlines())
    for line in lines:
        if line == "-rpath":
            yield "--link-lib=-Wl,-rpath," + next(lines)
        elif line:
            yield "--link-lib=" + (shlex.split(line)[0] if line.startswith('"') else line)


def compiler_fixture(compiler, build, work, name):
    stage1 = work / "compiler"
    source = FIXTURES / name
    if name == "obs_agent_stream_test.kova":
        # This fixture exercises the current slice-based observability API.
        shutil.copytree(ROOT / "compiler", stage1)
        for tree in ("std", "runtime", "x", "core"):
            shutil.copytree(ROOT / tree, work / tree)
        compiler = stage_distribution_compiler(compiler, work)
        entry = stage1 / name
        shutil.copyfile(source, entry)
        paths = dict(KEEL_INSTALLED_ROOT=str(work), KEEL_STD_DIR=str(work / "std"),
                     KOVA_STD_DIR=str(work / "std"))
    else:
        compiler, paths = stage_whitebox(compiler, work)
        entry = stage_fixture(work, source)
    response = build / "keel_backend_libs.rsp"
    if not response.is_file():
        response = build.parent / response.name
    response = Path(os.environ.get("KEEL_BACKEND_RSP", response)).resolve()
    env = {**os.environ, **paths, "KEEL_BACKEND_RSP": str(response)}
    expectation = source.with_suffix(".stdout")
    if expectation.is_file():
        actual = invoke(compiler, ["run", entry], stage1, env=env).replace("\r\n", "\n")
        expected = expectation.read_text(encoding="utf-8")
        assert actual == expected, "".join(difflib.unified_diff(
            expected.splitlines(keepends=True), actual.splitlines(keepends=True),
            fromfile="expected", tofile="actual",
        ))
    else:
        # The test command links and runs its harness in a temporary subdirectory.
        if stage_shared_bridge(compiler, work / "program"):
            env.update(TMPDIR=str(work), TEMP=str(work), TMP=str(work))
            if os.name == "nt":
                env["PATH"] = str(work) + os.pathsep + env.get("PATH", "")
        invoke(compiler, ["test", entry, "--opt=0", *backend_libraries(response)], stage1, env=env)


def diag_type_name_stdin(harness, work):
    (work / "diag_stdin_dep.kova").write_text(
        "package diag_stdin_dep\npub fn value() -> i64 { return 42 }\n", encoding="utf-8"
    )
    payload = "package stdin\r\nfn main() -> void {}\n// 中文\n".encode("utf-8")
    invoke(harness, ["diag-type-name-stdin"], work, source=payload,
           env={**os.environ, "KEEL_TEST_PIPED_STDIN": "text"})


def word_width(compiler, work):
    fixture = FIXTURES / "target_usize_width_test.kova"
    invoke(compiler, ["test", fixture], work)
    for bits in (32, 64):
        target = f"wasm{bits}-unknown-unknown"
        output = work / f"word-width-{bits}.wasm"
        invoke(compiler, ["build", fixture, f"--target={target}", "-o", output], work)
        assert output.read_bytes().startswith(b"\x00asm"), output


def stdin_cli(compiler, work):
    (work / "dep.kova").write_text("package dep\npub fn value() -> i64 { return 42 }\n", encoding="utf-8")
    source = b"import dep.{value}\nfn main() -> i64 { let v: String = value(); return 0 }\n"
    for alias in ("-", "<stdin>", "/dev/stdin", "/dev/fd/0", "/proc/self/fd/0"):
        output = invoke(compiler, ["check", alias, "--emit-sema-json"], work, source=source, status=1)
        diagnostic, = json.loads(output)["diagnostics"]
        assert diagnostic["code"] == "E0202" and diagnostic["file"] == "<stdin>", diagnostic
        assert "expected String, found i64" in diagnostic["message"], diagnostic
    invoke(compiler, ["check", "-", "--emit-sema-json"], work, source=b"")
    large = b"// " + (b"x" * (1 << 20)) + b"\nfn main() -> void {}\n"
    invoke(compiler, ["check", "-"], work, source=large)


def relative_import_root(compiler, work):
    project = work / "app"
    nested = project / "nested"
    nested.mkdir(parents=True)
    entry = project / "main.kova"
    entry.write_text(
        "package app\nimport nested.consumer\nfn main() -> i64 { return consume() }\n",
        encoding="utf-8",
    )
    (nested / "consumer.kova").write_text(
        "package app\nimport scan\nfn consume() -> i64 { return app_scan() }\n",
        encoding="utf-8",
    )

    text = work / "std" / "text"
    text.mkdir(parents=True)
    (text / "text.kova").write_text(
        "package std.text\nimport scan\npub fn package_probe() -> i64 { return scanner_probe() }\n",
        encoding="utf-8",
    )
    extension = project / "x" / "probe"
    extension.mkdir(parents=True)
    (extension / "probe.kova").write_text(
        "package x.probe\nimport helper\npub fn package_probe() -> i64 { return 42 }\n",
        encoding="utf-8",
    )
    (extension / "helper.kova").write_text(
        "package probe\nimport scan\nfn helper_probe() -> i64 { return scanner_probe() }\n",
        encoding="utf-8",
    )

    env = {**os.environ, "KOVA_STD_DIR": str(text.parent), "KEEL_INSTALLED_ROOT": str(work)}
    for module, owner, sibling in (
        ("std.text", "std.text", text / "scan.kova"),
        ("x.probe", "probe", extension / "scan" / "scan.kova"),
    ):
        (project / "scan.kova").write_text(
            f"package app\nimport {module}.{{package_probe}}\n"
            "fn app_scan() -> i64 { return package_probe() }\n",
            encoding="utf-8",
        )
        sibling.parent.mkdir(parents=True, exist_ok=True)
        sibling.write_text(
            f"package {owner}\npub fn scanner_probe() -> i64 {{ return 42 }}\n",
            encoding="utf-8",
        )
        invoke(compiler, ["check", entry], project, env=env)
        # Keep the importing module in source form and install only scan's metadata.
        metadata = invoke(compiler, ["check", sibling, "--emit-bmeta"], project, env=env)
        compiled = sibling.with_suffix(".bmeta")
        compiled.write_text(metadata, encoding="utf-8")
        sibling.unlink()
        invoke(compiler, ["check", entry], project, env=env)

        compiled.unlink()
        output = invoke(compiler, ["check", entry, "--emit-sema-json"], project, env=env, status=1)
        diagnostic, = json.loads(output)["diagnostics"]
        assert diagnostic["code"] == "E0151", (module, diagnostic)
        assert "cannot resolve imported module `scan`" in diagnostic["message"], (module, diagnostic)


def relative_import_order(compiler, work):
    project = work / "order" / "x"
    extension = project / "probe"
    scan = extension / "scan" / "scan.kova"
    scan.parent.mkdir(parents=True)
    (extension / "probe.kova").write_text("package x.probe\nimport scan\n", encoding="utf-8")
    scan.write_text("package probe\nimport helper\n", encoding="utf-8")
    (project / "helper.kova").write_text("package app\n", encoding="utf-8")
    (project / "plain").mkdir()
    (project / "plain" / "consumer.kova").write_text("package app\nimport helper\n", encoding="utf-8")

    entry = project / "main.kova"
    env = {**os.environ, "KEEL_INSTALLED_ROOT": str(work)}
    # Both routes resolve to probe/scan/scan.kova.
    orders = (("probe.scan", "x.probe"), ("x.probe", "probe.scan"))
    for order in orders:
        entry.write_text(
            f"package app\nimport {order[0]}\nimport {order[1]}\nimport plain.consumer\n"
            "fn main() -> i64 { return 0 }\n",
            encoding="utf-8",
        )
        output = invoke(compiler, ["check", entry, "--emit-sema-json"], project, env=env, status=1)
        diagnostic, = json.loads(output)["diagnostics"]
        assert diagnostic["code"] == "E0151", (order, diagnostic)
        assert diagnostic["file"] == "probe/scan/scan.kova", (order, diagnostic)
        assert "cannot resolve imported module `helper`" in diagnostic["message"], (order, diagnostic)

        sibling = scan.with_name("helper.kova")
        sibling.write_text("package probe\n", encoding="utf-8")
        invoke(compiler, ["check", entry], project, env=env)
        sibling.unlink()


def compile_fail_blocks(compiler, work, fixture, cwd, *, support=(), require_main_diagnostic=False):
    for block in fixture.read_text(encoding="utf-8").split("// BEGIN compile-fail ")[1:]:
        header, _, tail = block.partition("\n")
        name, *expected = header.split()
        directory = work / name
        directory.mkdir()
        for dependency in support:
            shutil.copy2(dependency, directory)
        source = directory / "main.kova"
        fragments = {}
        for line in tail.split("// END compile-fail", 1)[0].splitlines():
            if line.startswith("// FILE "):
                source = directory / line.removeprefix("// FILE ")
            elif line.startswith("//| "):
                fragments.setdefault(source, []).append(line.removeprefix("//| "))
        for path, lines in fragments.items():
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        output = invoke(compiler, ["check", directory / "main.kova", "--format=json"], cwd, status=1)
        report = json.loads(output)
        diagnostics = report.get("diagnostics", [])
        for target in report.get("targets", []):
            diagnostics.extend(target["diagnostics"])
        if require_main_diagnostic:
            diagnostics = [item for item in diagnostics if Path(item.get("file", "")).name == "main.kova"]
        codes = {item["code"] for item in diagnostics}
        assert set(expected) <= codes, (name, expected, output)


def fs_wasm_target_gate(compiler, work):
    native = work / "native_fs.kova"
    native.write_text(
        'import std.fs.{OsFs}\nfn main() -> i64 {\n'
        '    let fs = OsFs.open(".") catch { return 1 }\n'
        '    fs.destroy()\n    return 0\n}\n',
        encoding="utf-8",
    )
    paths = work / "portable_paths.kova"
    paths.write_text(
        'import std.fs.{path_join, path_basename, path_dirname, path_ext}\n'
        'fn main() -> i64 {\n'
        '    let path = path_join("dir", "file.txt")\n'
        '    return if path_basename(path) == "file.txt" && path_dirname(path) == "dir" && '
        'path_ext(path) == "txt" { 0 } else { 1 }\n}\n',
        encoding="utf-8",
    )
    invoke(compiler, ["check", native], ROOT)
    for target in ("wasm32-unknown-unknown", "wasm64-unknown-unknown", "wasm32-wasip2"):
        target_arg = f"--target={target}"
        invoke(compiler, ["check", paths, target_arg], ROOT)
        output = invoke(compiler, ["check", native, target_arg, "--format=json"], ROOT, status=1)
        assert "OsFs" in output, (target, output)


def main():
    compiler = Path(sys.argv[1]).resolve()
    build = compiler.parent
    case = sys.argv[2]
    # Windows can briefly keep the staged LLVM bridge DLL mapped after exit.
    with TemporaryDirectory(prefix="v044-", dir=build, ignore_cleanup_errors=os.name == "nt") as directory:
        work = Path(directory)
        if case == "word-width":
            word_width(compiler, work)
        elif case == "stdin":
            stdin_cli(compiler, work)
        elif case == "relative-import-root":
            relative_import_root(compiler, work)
            relative_import_order(compiler, work)
        elif case == "managers":
            fixture = ROOT / "tests/fixtures/custom_managers_demo.kova"
            invoke(compiler, ["run", fixture], work)
            compile_fail_blocks(compiler, work, fixture, work)
        elif case == "sql-compile-fail":
            demo = ROOT / "examples/sql_demo"
            support = [demo / f"{name}.kova" for name in ("engine", "file", "parser", "sql", "storage", "wal")]
            compile_fail_blocks(compiler, work, demo / "std_sql_comprehensive.kova", ROOT,
                                support=support, require_main_diagnostic=True)
        elif case == "fs-streaming-compile-fail":
            fixture = ROOT / "tests/conformance/fs_streaming_file_p0.kova"
            compile_fail_blocks(compiler, work, fixture, ROOT)
            fs_wasm_target_gate(compiler, work)
        elif case == "diag_type_name_stdin_test.kova":
            diag_type_name_stdin(Path(sys.argv[3]).resolve(), work)
        else:
            compiler_fixture(compiler, build, work, case)


if __name__ == "__main__":
    main()
