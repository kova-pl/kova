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

from migrated_l3.compiler_sidecar import stage_shared_bridge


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
    shutil.copytree(ROOT / "compiler", stage1)
    for tree in ("std", "runtime", "x", "core"):
        shutil.copytree(ROOT / tree, work / tree)
    source = FIXTURES / name
    entry = stage1 / name
    shutil.copyfile(source, entry)
    response = build / "keel_backend_libs.rsp"
    if not response.is_file():
        response = build.parent / response.name
    response = Path(os.environ.get("KEEL_BACKEND_RSP", response)).resolve()
    env = {**os.environ, "KEEL_BACKEND_RSP": str(response),
           "KEEL_INSTALLED_ROOT": str(work), "KEEL_STD_DIR": str(work / "std"),
           "KOVA_STD_DIR": str(work / "std")}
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
    (work / "dep.kova").write_text("package dep\npub fn value() -> i64 { return 42 }\n")
    source = b"import dep.{value}\nfn main() -> i64 { let v: String = value(); return 0 }\n"
    for alias in ("-", "<stdin>", "/dev/stdin", "/dev/fd/0", "/proc/self/fd/0"):
        output = invoke(compiler, ["check", alias, "--emit-sema-json"], work, source=source, status=1)
        diagnostic, = json.loads(output)["diagnostics"]
        assert diagnostic["code"] == "E0202" and diagnostic["file"] == "<stdin>", diagnostic
        assert "expected String, found i64" in diagnostic["message"], diagnostic
    invoke(compiler, ["check", "-", "--emit-sema-json"], work, source=b"")
    large = b"// " + (b"x" * (1 << 20)) + b"\nfn main() -> void {}\n"
    invoke(compiler, ["check", "-"], work, source=large)


def compile_fail_blocks(compiler, work, fixture, cwd, *, support=()):
    for block in fixture.read_text().split("// BEGIN compile-fail ")[1:]:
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
            path.write_text("\n".join(lines) + "\n")
        output = invoke(compiler, ["check", directory / "main.kova", "--format=json"], cwd, status=1)
        report = json.loads(output)
        diagnostics = report.get("diagnostics", [])
        for target in report.get("targets", []):
            diagnostics.extend(target["diagnostics"])
        codes = {item["code"] for item in diagnostics}
        assert set(expected) <= codes, (name, expected, output)


def main():
    compiler = Path(sys.argv[1]).resolve()
    build = compiler.parent
    case = sys.argv[2]
    with TemporaryDirectory(prefix="v044-", dir=build) as directory:
        work = Path(directory)
        if case == "word-width":
            word_width(compiler, work)
        elif case == "stdin":
            stdin_cli(compiler, work)
        elif case == "managers":
            fixture = ROOT / "tests/fixtures/custom_managers_demo.kova"
            invoke(compiler, ["run", fixture], work)
            compile_fail_blocks(compiler, work, fixture, work)
        elif case == "sql-compile-fail":
            demo = ROOT / "examples/sql_demo"
            support = [demo / f"{name}.kova" for name in ("engine", "file", "parser", "sql", "storage", "wal")]
            compile_fail_blocks(compiler, work, demo / "std_sql_comprehensive.kova", ROOT, support=support)
        elif case == "fs-streaming-compile-fail":
            fixture = ROOT / "tests/conformance/fs_streaming_file_p0.kova"
            compile_fail_blocks(compiler, work, fixture, ROOT)
        elif case == "diag_type_name_stdin_test.kova":
            diag_type_name_stdin(Path(sys.argv[3]).resolve(), work)
        else:
            compiler_fixture(compiler, build, work, case)


if __name__ == "__main__":
    main()
