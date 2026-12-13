import json
import re
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


compiler = Path(sys.argv[1]).resolve()


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def run(args, cwd, env, expect=0):
    command = [str(arg) for arg in args]
    result = subprocess.run(command, cwd=cwd, env=env, text=True, capture_output=True, timeout=90)
    if result.returncode != expect:
        raise AssertionError(f"{command} exited {result.returncode}, expected {expect}\n"
                             f"{result.stdout}{result.stderr}")
    return result


def check_declaration_annotation_layout(source, *expected):
    """Assert annotations are standalone lines, adjacent to their targets."""
    lines = source.splitlines()
    seen = []
    for index, line in enumerate(lines):
        match = re.match(r"(\s*)@([A-Za-z_][A-Za-z0-9_.]*)", line)
        if not match:
            continue
        indent, name = match.groups()
        rest = line[match.end():].lstrip()
        if rest.startswith("("):
            depth = 0
            quote = None
            escaped = False
            for offset, char in enumerate(rest):
                if quote:
                    if escaped:
                        escaped = False
                    elif char == "\\":
                        escaped = True
                    elif char == quote:
                        quote = None
                elif char in ('"', "'"):
                    quote = char
                elif char == "(":
                    depth += 1
                elif char == ")":
                    depth -= 1
                    if not depth:
                        assert not rest[offset + 1:].strip(), (index + 1, line)
                        break
            else:
                continue
        else:
            assert not rest, (index + 1, line)
        seen.append(name)
        cursor = index + 1
        while cursor < len(lines):
            target = lines[cursor]
            assert target.strip(), (index + 1, line, "blank line before target")
            nested = re.match(r"(\s*)@[A-Za-z_][A-Za-z0-9_.]*", target)
            if nested and nested.group(1) == indent:
                cursor += 1
                continue
            assert re.match(
                r"\s*(?:(?:pub\s+)?(?:comptime\s+)?(?:extern\s+\"[^\"]+\"\s+)?"
                r"(?:fn|struct|enum|impl|trait)\s+[A-Za-z_][A-Za-z0-9_]*"
                r"|(?:pub\s+)?[A-Za-z_][A-Za-z0-9_]*\s*(?::|,|\())", target
            ), (index + 1, line, target)
            assert len(target) - len(target.lstrip()) == len(indent), (index + 1, line, target)
            break
        else:
            raise AssertionError((index + 1, line, "annotation has no declaration"))
    for name in expected:
        assert name in seen, (name, seen)


def test_native_project(work, env):
    root = work / "project"
    root.mkdir()
    run([compiler, "init", root], work, env)
    manifest = root / "mod.kova"
    text = manifest.read_text()
    text = text.replace("capabilities: []", "capabilities: [.proc]")
    text = text.replace("{", '{\n    links_native: Some("z"),', 1)
    write(manifest, text)

    apple = sys.platform == "darwin"
    apple_sources = ', b.path("glue/objective.m"), b.path("glue/objective_plus.mm")' if apple else ""
    platform_libraries = ('app.link_system_library("framework:Foundation")\n'
                          '    app.link_system_library("Foundation.framework")') if apple else 'app.link_system_library("m")'
    write(root / "build.kova", f"""
pub fn build(mut b: Build) -> void {{
    let enable = b.option[bool]("native", "Build the native implementation", false)
    let app = b.add_exe("project", b.path("src/main.kova"))
    if enable {{
        let generator = b.add_system_cmd([{json.dumps(sys.executable)}, "generate.py", "two words"])
        let generated = generator.add_output_file("generated.c")
        app.add_c_source_files([b.path("glue/main.c"), b.path("glue/plus.cpp"),
                                b.path("glue/extra.cc"), generated{apple_sources}], ["-DADJUSTMENT=3"])
        app.add_include_path(b.path("include files"))
        {platform_libraries}
    }}
}}
""")
    write(root / "generate.py", """
from pathlib import Path
import sys
assert sys.argv[1] == "two words"
Path(sys.argv[2]).write_text("int generated(void) { return 7; }\\n")
""")
    write(root / "include files" / "answer.h", "#define ANSWER 10\n")
    write(root / "glue/main.c", """
#include "answer.h"
#include <math.h>
int native_value(void) {
    volatile double angle = 0;
    return ANSWER + ADJUSTMENT + (int)cos(angle);
}
""")
    write(root / "glue/plus.cpp", """
#include <string>
extern "C" int cpp_value(void) { std::string text("hello"); return (int)text.size(); }
""")
    write(root / "glue/extra.cc", 'extern "C" int cc_value(void) { return 4; }\n')
    if apple:
        write(root / "glue/objective.m", """
#import <Foundation/Foundation.h>
int objc_value(void) { return (int)[@"Keel" length]; }
""")
        write(root / "glue/objective_plus.mm", """
#import <Foundation/Foundation.h>
#include <string>
extern "C" int objcxx_value(void) { return (int)[@"Keel" length] + (int)std::string("c++").size(); }
""")
    objc_declarations = 'extern "C" fn objc_value() -> i32\nextern "C" fn objcxx_value() -> i32\n' if apple else ""
    objc_values = " + objc_value() + objcxx_value()" if apple else ""
    write(root / "src/main.kova", f"""
package project
extern "C" fn native_value() -> i32
extern "C" fn cpp_value() -> i32
extern "C" fn cc_value() -> i32
extern "C" fn generated() -> i32
extern "C" fn zlibVersion() -> i64
{objc_declarations}
fn main() -> i64 {{
    let version = unsafe {{ zlibVersion() }}
    if version == 0 {{ return 99 }}
    return unsafe {{ (native_value() + cpp_value() + cc_value() + generated(){objc_values}) as i64 }}
}}
""")
    binary = root / "program"
    command = [compiler, "build", root, "-Dnative=true", "-o", binary]
    expected = 41 if apple else 30
    run(command, work, env)
    run([binary], work, env, expect=expected)
    cache = root / ".kova-cache/native"
    original = {path.name: path.stat().st_mtime_ns for path in cache.glob("*.o")}
    assert len(original) == (6 if apple else 4), original
    run(command, work, env)
    assert {path.name: path.stat().st_mtime_ns for path in cache.glob("*.o")} == original
    write(root / "include files" / "answer.h", "#define ANSWER 11\n")
    run(command, work, env)
    run([binary], work, env, expect=expected + 1)


def test_imported_native_package(work, env):
    # A native-only change must relink even on a whole-program frontend hit.
    env = {**env, "KEEL_FRONTEND_CACHE": "1"}
    root = work / "consumer"
    root.mkdir()
    run([compiler, "init", root], work, env)
    package = work / "x/wave_native"
    write(package / "wave_native.kova", """
package x.wave_native
extern "C" fn wave_native_value() -> i32
@io
pub fn value() -> i32 { return unsafe { wave_native_value() } }
""")
    native = package / "native/impl.c"
    write(native, "int wave_native_value(void) { return 42; }\n")
    write(package / "mod.kova", 'Mod { name: "wave_native", links_native: Some("z"), }\n')
    write(root / "src/main.kova", """
package consumer
import x.wave_native.{value}
fn main() -> i64 { return value() as i64 }
""")
    binary = root / "consumer.bin"
    command = [compiler, "build", root, "-o", binary]
    run(command, work, env)
    run([binary], work, env, expect=42)
    write(native, "int wave_native_value(void) { return 43; }\n")
    warm = run(command, work, env)
    assert "whole-program frontend cache hit" in warm.stderr, warm.stderr
    run([binary], work, env, expect=43)
    write(native, '#error "unimported native package should not compile"\n')
    write(root / "src/main.kova", "package consumer\nfn main() -> i64 { return 0 }\n")
    run(command, work, env)


def test_library_and_test_artifacts(work, env):
    root = work / "artifacts"
    root.mkdir()
    run([compiler, "init", root, "--lib"], work, env)
    build = root / "build.kova"
    write(build, """
pub fn build(mut b: Build) -> void {
    let shared = b.option[bool]("shared", "Build a dynamic library", false)
    let library = if shared {
        b.add_lib(name: "nativepack", root: b.path("src/lib.kova"), linkage: .dynamic)
    } else {
        b.add_lib(name: "nativepack", root: b.path("src/lib.kova"), linkage: .static)
    }
    library.add_c_source_files([b.path("glue/library.c")], [])
    let tests = b.add_test("custom", b.path("checks/custom.kova"))
    tests.add_c_source_files([b.path("glue/test.c")], [])
}
""")
    write(root / "glue/library.c", "int packaged_value(void) { return 19; }\n")
    write(root / "glue/test.c", "int native_test_value(void) { return 23; }\n")
    custom_test_source = """
extern "C" fn native_test_value() -> i32
@test("native source on test artifact")
fn native_source_on_test_artifact() -> void {
    assert_eq(unsafe { native_test_value() } as i64, 23)
}
"""
    check_declaration_annotation_layout(custom_test_source, "test")
    write(root / "checks/custom.kova", custom_test_source)
    run([compiler, "build", root], work, env)
    out = root / "kova-out/lib"
    symbols = run(["nm", "-g", out / "libnativepack.a"], work, env).stdout
    assert "packaged_value" in symbols and "native_test_value" not in symbols, symbols
    run([compiler, "build", root, "-Dshared=true"], work, env)
    ext = "dylib" if sys.platform == "darwin" else "so"
    symbols = run(["nm", "-g", out / f"libnativepack.{ext}"], work, env).stdout
    assert "packaged_value" in symbols, symbols
    run([compiler, "test", root], work, env)


def test_generated_root(work, env):
    root = work / "generated_root"
    write(root / "mod.kova", 'Mod { name: "generated_root", capabilities: [.proc], }\n')
    write(root / "build.kova", f"""
pub fn build(mut b: Build) -> void {{
    let generator = b.add_system_cmd([{json.dumps(sys.executable)}, "generate.py"])
    let source = generator.add_output_file("main.kova")
    let native = generator.add_output_file("value.c")
    let app = b.add_exe("app", source)
    app.add_c_source_files([native], [])
}}
""")
    write(root / "generate.py", '''
from pathlib import Path
import sys
with Path("invocations.txt").open("a") as invocations:
    invocations.write("generate\\n")
Path(sys.argv[1]).write_text(\'''extern "C" fn generated_value() -> i32
fn main() -> i64 { return unsafe { generated_value() } as i64 }
\''')
Path(sys.argv[2]).write_text("int generated_value(void) { return 17; }\\n")
''')
    binary = root / "generated_app"
    run([compiler, "build", root, "-o", binary], work, env)
    run([binary], work, env, expect=17)
    assert (root / "invocations.txt").read_text() == "generate\n"


def test_command_only_install(work, env):
    root = work / "command_install"
    write(root / "mod.kova", 'Mod { name: "command_install", capabilities: [.proc], }\n')
    write(root / "build.kova", f"""
pub fn build(mut b: Build) -> void {{
    let command = b.add_system_cmd([{json.dumps(sys.executable)}, "generate.py"])
    let output = command.add_output_file("payload.txt")
    b.add_install_file(output, "share/payload.txt")
}}
""")
    write(root / "generate.py", """
from pathlib import Path
import sys
Path(sys.argv[1]).write_text(Path("input.txt").read_text())
""")
    installed = root / "kova-out/share/payload.txt"
    for payload in ["first build\n", "second build\n"]:
        write(root / "input.txt", payload)
        run([compiler, "build", root], work, env)
        assert installed.read_text() == payload


def test_command_consumes_artifacts(work, env):
    root = work / "artifact_command"
    write(root / "mod.kova", 'Mod { name: "artifact_command", capabilities: [.proc], }\n')
    write(root / "build.kova", f"""
pub fn build(mut b: Build) -> void {{
    let tool = b.add_exe("generator", b.path("tools/generator.kova"))
    tool.add_c_source_files([b.path("tools/value.c")], ["-DGENERATED_VALUE=29"])
    let generate = b.add_system_cmd([{json.dumps(sys.executable)}, "consume.py", "generator"])
    generate.add_file_arg(tool.emitted_bin())
    let source = generate.add_output_file("main.kova")
    let app = b.add_exe("artifact_command", source)
    b.install_artifact(app)
    let report = b.add_system_cmd([{json.dumps(sys.executable)}, "consume.py", "artifact_command"])
    report.add_file_arg(app.emitted_bin())
    let payload = report.add_output_file("report.txt")
    b.add_install_file(payload, "share/report.txt")
}}
""")
    write(root / "tools/generator.kova", """
extern "C" fn tool_value() -> i32
fn main() -> i64 { return unsafe { tool_value() } as i64 }
""")
    write(root / "tools/value.c", "int tool_value(void) { return GENERATED_VALUE; }\n")
    write(root / "consume.py", """
from pathlib import Path
import subprocess
import sys
name, binary, output = sys.argv[1:]
assert Path(binary).parts[-3:] == (".kova-cache", "exe", name), binary
value = subprocess.run([binary]).returncode
assert value == 29, value
if name == "generator":
    Path(output).write_text(f"fn main() -> i64 {{ return {value} }}\\n")
else:
    Path(output).write_text(f"artifact exited {value}\\n")
""")
    output = root / "custom output"
    run([compiler, "build", root, "-o", output], work, env)
    run([output], work, env, expect=29)
    assert (root / "kova-out/share/report.txt").read_text() == "artifact exited 29\n"


def test_shared_test_root(work, env):
    root = work / "shared_test_root"
    write(root / "mod.kova", 'Mod { name: "shared_test_root", }\n')
    write(root / "build.kova", """
pub fn build(mut b: Build) -> void {
    let first = b.add_test("first", b.path("checks/shared.kova"))
    first.add_c_source_files([b.path("glue/first.c")], ["-DVALUE=11"])
    let second = b.add_test("second", b.path("checks/shared.kova"))
    second.add_c_source_files([b.path("glue/second.c")], ["-DVALUE=22"])
}
""")
    for name, value in [("first", 11), ("second", 22)]:
        write(root / f"glue/{name}.c", f"""
#include <stdio.h>
int test_value(void) {{ puts("native artifact {name}"); return VALUE - {value}; }}
""")
    shared_test_source = """
extern "C" fn test_value() -> i32
@test("shared test root")
fn shared_test_root() -> void {
    assert_eq(unsafe { test_value() } as i64, 0)
}
"""
    check_declaration_annotation_layout(shared_test_source, "test")
    write(root / "checks/shared.kova", shared_test_source)
    result = run([compiler, "test", root], work, env)
    assert result.stdout.count("native artifact first") == 1, result.stdout
    assert result.stdout.count("native artifact second") == 1, result.stdout


def test_explicit_native_sources(work, env):
    root = work / "explicit"
    write(root / "mod.kova", 'Mod { name: "explicit", }\n')
    write(root / "build.kova", """
pub fn build(mut b: Build) -> void {
    b.add_exe("app", b.path("src/main.kova"))
    let tests = b.add_test("custom", b.path("checks/custom.kova"))
    tests.add_c_source_files([b.path("native/test.c")], ["-DTEST_ARTIFACT"])
}
""")
    write(root / "src/main.kova", "fn main() -> i64 { return 0 }\n")
    write(root / "native/test.c", """
#ifndef TEST_ARTIFACT
#error "this source belongs to the test artifact"
#endif
int test_value(void) { return 23; }
""")
    explicit_test_source = """
extern "C" fn test_value() -> i32
@test("explicit native input")
fn explicit_native_input() -> void {
    assert_eq(unsafe { test_value() } as i64, 23)
}
"""
    check_declaration_annotation_layout(explicit_test_source, "test")
    write(root / "checks/custom.kova", explicit_test_source)
    run([compiler, "build", root], work, env)
    run([compiler, "test", root], work, env)


def test_incremental_package_cache(work, env):
    root = work / "incremental"
    write(root / "mod.kova", 'Mod { name: "incremental", }\n')
    write(root / "src/main.kova", """
package incremental
import leaf
import other
fn main() -> i64 { return leaf_value() + other_value() }
""")
    base = root / "src/base/base.kova"
    write(base, """
package base
pub struct Base { pub value: i64, }
pub fn make_base() -> Base { return Base { value: 7 } }
""")
    write(root / "src/middle/middle.kova", """
package middle
import base
pub struct Middle { pub base: Base, }
pub fn make_middle() -> Middle { return Middle { base: make_base() } }
""")
    leaf = root / "src/leaf/leaf.kova"
    write(leaf, """
package leaf
import middle
fn bias() -> i64 { return 2 }
pub fn leaf_value() -> i64 { return make_middle().base.value + bias() }
""")
    other = root / "src/other/other.kova"
    write(other, "package other\npub fn other_value() -> i64 { return 3 }\n")
    env = {**env, "KEEL_FRONTEND_CACHE": "1", "KEEL_CGU_CACHE": "1", "KEEL_CGU_COUNT": "4"}
    kir = work / "incremental.kir"
    exe = work / "incremental-app"

    def build(source, checksum, *, reference=False):
        build_env = {**env, "KEEL_FRONTEND_CACHE": "0"} if reference else env
        result = run([compiler, "build", source, "-o", exe, "--timings", "--format=json",
                      f"--emit-kir={kir}"], work, build_env)
        run([exe], work, build_env, expect=checksum)
        for line in result.stdout.splitlines():
            data = json.loads(line)
            if "frontend_whole_hits" in data:
                return data, result.stderr
        raise AssertionError(f"missing compiler timings\n{result.stdout}{result.stderr}")

    build(root, 12)
    write(leaf, leaf.read_text().replace("return 2", "return 4", 1))
    timings, trace = build(root, 14)
    assert timings["frontend_patch_hits"] == 1, (timings, trace)
    assert "projection CAS hit for middle" in trace, trace
    assert timings["frontend_package_hits"] == 4, (timings, trace)
    assert timings["frontend_package_misses"] == 1, (timings, trace)
    patched = kir.read_bytes()
    build(root, 14, reference=True)
    assert kir.read_bytes() == patched

    write(leaf, leaf.read_text().replace("return 4", "return 5", 1))
    write(other, other.read_text().replace("return 3", "return 4", 1))
    timings, trace = build(root, 16)
    assert timings["frontend_patch_hits"] == 2, (timings, trace)
    assert timings["frontend_package_hits"] == 3, (timings, trace)

    # The pad changes the layout of Middle too, even though its source
    # remains byte-identical. A stale caller would read the pad as value.
    write(base, base.read_text().replace("{ pub value:", "{ pub pad: i64, pub value:")
              .replace("{ value: 7", "{ pad: 99, value: 7"))
    timings, trace = build(root, 16)
    assert timings["frontend_patch_hits"] == 0, (timings, trace)
    assert timings["frontend_invalidations"] == 1, (timings, trace)
    rebuilt = kir.read_bytes()
    build(root, 16, reference=True)
    assert kir.read_bytes() == rebuilt

    mirror = work / "incremental-mirror"
    shutil.copytree(root, mirror, ignore=shutil.ignore_patterns(".kova-cache"))
    timings, trace = build(mirror, 16)
    assert timings["frontend_whole_hits"] == 1, (timings, trace)
    assert timings["cgu_hits"] == timings["cgu_total"] == 4, (timings, trace)
    assert timings["kir_deserialize_us"] == 0, (timings, trace)

    entries = list((Path(env["KEEL_CACHE_DIR"]) / "frontend-v1/entries").glob("*/*.json"))
    record = max(entries, key=lambda path: path.stat().st_mtime_ns).read_bytes()
    entry = json.loads(record.split(b"\n", 1)[1] if record.startswith(b"keel.cache.v2\t") else record)
    assert entry["format"] == "keel.frontend.v2", entry
    assert any(pkg["name"] == "incremental" for pkg in entry["packages"]), entry
    digest = entry["kir"]
    snapshot = Path(env["KEEL_CACHE_DIR"]) / f"frontend-v1/kir/{digest[:2]}/{digest}.kbir"
    original = snapshot.read_bytes()
    assert original.startswith(b"KBIR\x02\x01\0\0"), original[:16]
    snapshot.chmod(0o600)
    snapshot.write_bytes(original[:11])
    timings, trace = build(mirror, 16)
    assert timings["frontend_whole_hits"] == 0, (timings, trace)
    assert "invalid frontend snapshot or manifest; rebuilding" in trace, trace
    assert snapshot.read_bytes() == original

    metadata = next(pkg["bmeta"] for pkg in entry["packages"] if pkg["name"] == "middle")
    projection = Path(env["KEEL_CACHE_DIR"]) / f"cas/{metadata[:2]}/{metadata}"
    original = projection.read_bytes()
    projection.chmod(0o600)
    projection.write_bytes(original[:-1])
    mirror_leaf = mirror / leaf.relative_to(root)
    write(mirror_leaf, mirror_leaf.read_text().replace("return 5", "return 6", 1))
    timings, trace = build(mirror, 17)
    assert timings["frontend_patch_hits"] == 0 and timings["frontend_invalidations"] == 1, (timings, trace)
    assert "projection CAS miss for middle" in trace, trace
    assert projection.read_bytes() == original


def test_package_patch_builtin_shadowing(work, env):
    root = work / "builtin-shadowing"
    write(root / "mod.kova", 'Mod { name: "builtin_shadowing", }\n')
    write(root / "src/main.kova", """
package builtin_shadowing
import caller
import sibling
fn main() -> i64 { return caller_value() + sibling_value() }
""")
    caller = root / "src/caller/caller.kova"
    sibling = root / "src/sibling/sibling.kova"
    write(caller, "package caller\npub fn caller_value() -> i64 { return 1 }\n")
    write(sibling, """
package sibling
fn assert(value: bool) -> i64 { return if value { 2 } else { 0 } }
pub fn sibling_value() -> i64 { return assert(true) }
""")
    env = {**env, "KEEL_FRONTEND_CACHE": "1"}
    command = [compiler, "build", root, "--format=json"]
    run(command, work, env)
    write(caller, caller.read_text().replace("return 1", "assert(true)\n    return 1"))
    write(sibling, sibling.read_text().replace("{ 2 }", "{ 3 }"))

    warm = run(command, work, env, expect=1)
    cold = run(command, work, {**env, "KEEL_FRONTEND_CACHE": "0"}, expect=1)
    assert "package patch candidate: caller" in warm.stderr, warm.stderr
    assert "package patch candidate: sibling" in warm.stderr, warm.stderr
    assert "program-wide declaration shadows builtin assert" in warm.stderr, warm.stderr
    assert warm.stdout == cold.stdout, (warm.stdout, cold.stdout)
    assert '"E0211"' in warm.stdout, warm.stdout


def test_package_patch_json_diagnostics(work, env):
    root = work / "patch-diagnostics"
    write(root / "mod.kova", 'Mod { name: "patch_diagnostics", }\n')
    write(root / "src/main.kova", """
package patch_diagnostics
import first
import second
fn main() -> i64 { return first_value() + second_value() }
""")
    packages = {}
    for name in ("first", "second"):
        source = root / f"src/{name}/{name}.kova"
        source_text = f"""
package {name}
@deprecated(note: "use a constant")
fn {name}_legacy() -> i64 {{ return 1 }}
pub fn {name}_value() -> i64 {{ return 1 }}
"""
        check_declaration_annotation_layout(source_text, "deprecated")
        write(source, source_text)
        packages[name] = source

    env = {**env, "KEEL_FRONTEND_CACHE": "1"}
    command = [compiler, "build", root, "--timings", "--format=json"]

    def build(build_env):
        result = run(command, work, build_env)
        records = [json.loads(line) for line in result.stdout.splitlines()]
        envelopes = [record for record in records if "diagnostics" in record]
        assert len(envelopes) == 1, (result.stdout, result.stderr)
        assert envelopes[0]["error_count"] == 0, envelopes[0]
        timings, = [record for record in records if "frontend_patch_hits" in record]
        return envelopes[0], timings

    initial, _ = build(env)
    assert initial["diagnostics"] == [], initial
    for name, source in packages.items():
        write(source, source.read_text().replace(
            f"fn {name}_value() -> i64 {{ return 1 }}",
            f"fn {name}_value() -> i64 {{ return {name}_legacy() }}"))

    patched, timings = build(env)
    assert timings["frontend_patch_hits"] == 2, timings
    assert patched["file"] == initial["file"], patched
    warnings = patched["diagnostics"]
    assert [(warning["severity"], warning["code"]) for warning in warnings] == [
        ("warning", "W0110"), ("warning", "W0110")], warnings
    assert "`first_legacy`" in warnings[0]["message"], warnings
    assert "`second_legacy`" in warnings[1]["message"], warnings

    # The first package can patch, then the second package changes its surface.
    first = packages["first"]
    second = packages["second"]
    write(first, first.read_text().replace("return first_legacy()", "return first_legacy() + 1"))
    write(second, second.read_text() + "\nfn added() -> i64 { return 1 }\n")
    retried, timings = build(env)
    assert timings["frontend_patch_hits"] == 0 and timings["frontend_invalidations"] == 1, timings
    reference, _ = build({**env, "KEEL_FRONTEND_CACHE": "0"})
    assert retried == reference, (retried, reference)


def test_check_without_text_kir(work, env):
    source = work / "check-without-text-kir" / "main.kova"
    write(source, "package check_kir\npub fn main() -> i64 { return 0 }\n")
    env = {**env, "KEEL_FRONTEND_CACHE": "0"}
    command = [compiler, "check", source, "--timings", "--format=json"]

    checked = run(command, work, env)
    timings = json.loads(checked.stdout.splitlines()[-1])
    assert timings["kir_materialization_skipped"] is True, timings

    kir = work / "checked.kir"
    with_kir = [f"--emit-kir={kir}"]
    materialized = run([*command, *with_kir], work, env)
    timings = json.loads(materialized.stdout.splitlines()[-1])
    assert timings["kir_materialization_skipped"] is False, timings
    assert kir.read_text().startswith("KIR 2\n")

    # Direct PIR builds also avoid text KIR unless the caller requests it.
    program = work / "check-kir-program"
    build = [compiler, "build", source, "--timings", "--format=json", "-o", program]
    for flags, skipped in (([], True), (with_kir, False)):
        built = run([*build, *flags], work, env)
        timings = json.loads(built.stdout.splitlines()[-1])
        assert timings["kir_materialization_skipped"] is skipped, timings
        run([program], work, env)

    metadata = [compiler, "check", source, "--emit-bmeta"]
    assert run(metadata, work, env).stdout == run([*metadata, *with_kir], work, env).stdout

    analysis = work / "check-analysis.json"
    export = [compiler, "check", source, f"--emit-analysis={analysis}"]
    run(export, work, env)
    skipped = analysis.read_bytes()
    run([*export, *with_kir], work, env)
    assert analysis.read_bytes() == skipped

    sema = [compiler, "check", source, "--emit-sema-json"]
    snapshot = run(sema, work, env).stdout
    assert json.loads(snapshot)["body_facts_available"] is True, snapshot
    assert run([*sema, *with_kir], work, env).stdout == snapshot


def test_check_diagnostic_parity(work, env):
    tests = Path(__file__).resolve().parent
    fixtures = {
        "stage1_conformance/neg_sema_type.kova": "E0202",
        "stage1_conformance/core_i5_neg_move_defer.kova": "E0208",
        "stage1_conformance/core_i6_neg_no_alloc.kova": "E0219",
        "conformance/effect_bc03_callback_negative.kova": "E0238",
        "stage1_conformance/v05_neg_bind_unique_target_e0935.kova": "E0920",
        "stage1_conformance/core_i5_neg_view_escape.kova": "E0920",
        "stage1_conformance/v05_neg_bind_mut_forbidden_e0995.kova": "E0995",
    }
    env = {**env, "KEEL_FRONTEND_CACHE": "0"}
    for fixture, code in fixtures.items():
        command = [compiler, "check", tests / fixture, "--json"]
        checked = run(command, work, env, expect=1)
        materialized = run([*command, f"--emit-kir={work / 'negative.kir'}"], work, env, expect=1)
        diagnostics = json.loads(checked.stdout)["targets"][0]["diagnostics"]
        assert [d["code"] for d in diagnostics] == [d["code"] for d in json.loads(materialized.stdout)["targets"][0]["diagnostics"]], fixture
        assert any(item["severity"] == "error" and item["code"] == code for item in diagnostics), diagnostics


def test_check_snapshot_cache(work, env):
    root = work / "check-snapshot"
    source = root / "main.kova"
    write(source, "package check_snapshot\nfn main() -> i64 { return 0 }\n")
    cache = work / "check-cache"
    env = {**env, "KEEL_CACHE_DIR": str(cache)}
    command = [compiler, "check", source]
    cold = run(command, work, env)
    warm = run(command, work, env)
    assert warm.stdout == cold.stdout
    assert "frontend check snapshot hit" in warm.stderr, warm.stderr

    report, = (cache / "frontend-v1/check-reports").glob("*/*.kchk")
    original = report.read_bytes()
    assert original.startswith(b"KCHK\x01\x01\0\0"), original[:16]
    truncated = report.with_suffix(".truncated")
    truncated.write_bytes(original[:-1])
    truncated.replace(report)
    recovered = run(command, work, env)
    assert "invalid frontend check snapshot; rechecking" in recovered.stderr, recovered.stderr
    assert recovered.stdout == cold.stdout
    assert report.read_bytes() == original

    write(source, source.read_text().replace("return 0", 'return "invalid"'))
    broken = run(command, work, env, expect=1)
    reference = run(command, work, {**env, "KEEL_FRONTEND_CACHE": "0"}, expect=1)
    assert "frontend check snapshot hit" not in broken.stderr
    assert broken.stdout == reference.stdout

    write(source, """
package check_snapshot
@deprecated(note: "use a constant")
fn legacy() -> i64 { return 1 }
fn main() -> i64 { return legacy() }
""")
    for _ in range(2):
        warned = run(command, work, env)
        assert "warning[W0110]" in warned.stderr, warned.stderr
        assert "frontend check snapshot hit" not in warned.stderr, warned.stderr

    cold = run([*command, "--json"], work, env)
    assert [item["code"] for item in json.loads(cold.stdout)["targets"][0]["diagnostics"]] == ["W0110"]
    warm = run([*command, "--json"], work, env)
    assert warm.stdout == cold.stdout, (cold.stdout, warm.stdout)
    assert "frontend check snapshot hit" in warm.stderr, warm.stderr

    timed = run([*command, "--format=json", "--timings"], work, env)
    diagnostic, timing = timed.stdout.splitlines()
    assert diagnostic + "\n" == cold.stdout, timed.stdout
    timing = json.loads(timing)
    assert timing["check_cache_hits"] == 1, timing
    assert timing["kir_materialization_skipped"] is True, timing
    assert timing["load_lex_us"] == timing["sema_emit_kir_us"] == 0, timing

    write(source, source.read_text().replace("return legacy()", 'return "invalid"'))
    broken = run([*command, "--json", "--timings"], work, env, expect=1)
    reference = run([*command, "--json"], work, {**env, "KEEL_FRONTEND_CACHE": "0"}, expect=1)
    diagnostic, timing = broken.stdout.splitlines()
    assert diagnostic + "\n" == reference.stdout, broken.stdout
    assert json.loads(timing)["check_cache_hits"] == 0, timing


def test_check_metadata_cache_key(work, env):
    producer = work / "metadata-producer" / "dependency.kova"
    consumer = work / "metadata-consumer" / "main.kova"
    dependency = consumer.with_name("dependency.bmeta")
    write(producer, "package dependency\npub fn value() -> i64 { return 1 }\n")
    write(consumer, "package consumer\nimport dependency\nfn main() -> i64 { return value() }\n")
    env = {**env, "KEEL_CACHE_DIR": str(work / "metadata-cache")}
    metadata = [compiler, "check", producer, "--emit-bmeta"]
    write(dependency, run(metadata, work, env).stdout)

    checked = [compiler, "check", consumer, "--format=json", "--timings"]
    assert json.loads(run(checked, work, env).stdout.splitlines()[-1])["check_cache_hits"] == 0
    assert json.loads(run(checked, work, env).stdout.splitlines()[-1])["check_cache_hits"] == 1

    write(producer, 'package dependency\npub fn value() -> String { return "other" }\n')
    write(dependency, run(metadata, work, env).stdout)
    diagnostic, timing = map(json.loads, run(checked, work, env, expect=1).stdout.splitlines())
    assert diagnostic["error_count"] > 0, diagnostic
    assert timing["check_cache_hits"] == 0, timing


def test_check_bmeta_companion_mutation(work, env):
    harness = (Path(sys.argv[2]).resolve() if len(sys.argv) > 2
               else compiler.parent / "stage1-test-harness" / "stage1-tests")
    assert harness.is_file(), f"build kova_stage1_test_harness before running this suite: {harness}"
    root = work / "bmeta-companion"
    producer = root / "producer" / "dependency.kova"
    consumer = root / "consumer" / "main.kova"
    dependency = consumer.with_name("dependency.bmeta")
    write(producer, """package dependency
const FACTOR = 7
comptime fn scale(value: i64) -> i64 { return value * FACTOR }
comptime fn helper(value: i64) -> i64 { return scale(value) }
pub comptime fn answer(value: i64) -> i64 { return helper(value) }
""")
    write(consumer, """package consumer
import dependency
fn main() -> i64 { return comptime dependency.answer(6) }
""")
    cache = work / "bmeta-companion-cache"
    env = {**env, "KEEL_CACHE_DIR": str(cache), "KOVA_CACHE_GC_INTERVAL_SECONDS": "disabled"}
    dependency.parent.mkdir(parents=True, exist_ok=True)
    with dependency.open("w", encoding="utf-8") as output:
        emitted = subprocess.run([str(compiler), "check", str(producer), "--emit-bmeta"],
                                 cwd=work, env=env, text=True, stdout=output,
                                 stderr=subprocess.PIPE, timeout=90)
    assert emitted.returncode == 0, emitted.stderr
    companion = dependency.with_suffix(".comptime")
    assert companion.is_file(), companion

    std = root / "std"
    std.mkdir(parents=True, exist_ok=True)
    harness_env = {**env, "KEEL_INSTALLED_ROOT": str(std.parent), "KOVA_STD_DIR": str(std),
                   "KEEL_STD_DIR": str(std), "KOVA_CACHE_DIR": str(cache),
                   "KEEL_NO_CACHE": "0", "KEEL_FRONTEND_CACHE": "1", "KEEL_DEBUG_FRONTEND": "1"}
    checked = run([harness, "check-cache-bmeta-mutation", consumer, companion], work, harness_env)
    assert "source differs from frontend fingerprint" in checked.stderr, checked.stderr
    assert json.loads(checked.stdout)["diagnostics"] == [], checked.stdout


def test_check_runtime_cache_key(work, env):
    distribution = work / "distribution"
    dependency = distribution / "runtime" / "cache_test.kova"
    source = work / "runtime-consumer" / "main.kova"
    (distribution / "std").mkdir(parents=True)
    write(dependency, "package rt.cache_test\npub fn value() -> i64 { return 1 }\n")
    write(source, "import rt.cache_test\nfn main() -> i64 { return value() }\n")
    env = {**env, "KEEL_INSTALLED_ROOT": str(distribution), "KEEL_CACHE_DIR": str(work / "runtime-cache")}

    command = [compiler, "check", source, "--json", "--timings"]
    cold, cold_timing = run(command, work, env).stdout.splitlines()
    warm, warm_timing = run(command, work, env).stdout.splitlines()
    assert warm == cold
    assert json.loads(cold_timing)["check_cache_hits"] == 0
    assert json.loads(warm_timing)["check_cache_hits"] == 1

    write(dependency, 'package rt.cache_test\npub fn value() -> String { return "changed" }\n')
    diagnostic, timing = map(json.loads, run(command, work, env, expect=1).stdout.splitlines())
    assert diagnostic["error_count"] > 0, diagnostic
    assert timing["check_cache_hits"] == 0, timing


def test_check_distribution_shadow_cache_key(work, env):
    distribution = work / "shadow-distribution"
    source = work / "shadow-consumer" / "main.kova"
    (distribution / "std").mkdir(parents=True)
    write(source, "import stage1.cache_test\nfn main() -> i64 { return value() }\n")
    write(source.parent / "stage1/cache_test.kova",
          "package stage1.cache_test\npub fn value() -> i64 { return 1 }\n")
    env = {**env, "KEEL_INSTALLED_ROOT": str(distribution), "KEEL_CACHE_DIR": str(work / "shadow-cache")}
    command = [compiler, "check", source, "--json", "--timings"]

    cold, cold_timing = run(command, work, env).stdout.splitlines()
    warm, warm_timing = run(command, work, env).stdout.splitlines()
    assert warm == cold
    assert json.loads(cold_timing)["check_cache_hits"] == 0
    assert json.loads(warm_timing)["check_cache_hits"] == 1

    for directory in ("compiler", "stage1"):
        shadow = distribution / directory / "cache_test.kova"
        write(shadow, 'package stage1.cache_test\npub fn value() -> String { return "shadow" }\n')
        diagnostic, timing = map(json.loads, run(command, work, env, expect=1).stdout.splitlines())
        assert diagnostic["error_count"] > 0, diagnostic
        assert timing["check_cache_hits"] == 0, timing
        shadow.unlink()


def test_scc_package_planning(work, env):
    env = {**env, "KEEL_FRONTEND_CACHE": "1"}
    root = work / "scc-planning"
    write(root / "mod.kova", 'Mod { name: "scc_planning", }\n')
    write(root / "src/main.kova", "package scc_planning\nimport user\nfn main() -> i64 { return value() }\n")
    user = root / "src/user/user.kova"
    dependency = root / "src/zdep/zdep.kova"
    write(user, "package user\nimport zdep\npub fn value() -> i64 { return number() + 1 }\n")
    write(dependency, "package zdep\npub fn number() -> i64 { return 3 }\n")
    command = [compiler, "build", root, "--timings", "--format=json"]
    run(command, work, env)
    write(user, user.read_text().replace("+ 1", "+ 2"))
    write(dependency, dependency.read_text().replace("return 3", "return 4"))
    patched = run(command, work, env)
    assert "scheduled frontend SCC patches: 2" in patched.stderr, patched.stderr
    assert patched.stderr.index("package patch candidate: zdep") < patched.stderr.index("package patch candidate: user")
    timings, = [row for line in patched.stdout.splitlines() if "frontend_patch_hits" in (row := json.loads(line))]
    assert timings["frontend_patch_hits"] == 2, (timings, patched.stderr)

    # Separate modules in a package can close a package SCC while the file
    # import graph stays acyclic.
    helper = root / "src/user/helper.kova"
    write(helper, "package user\npub fn bias() -> i64 { return 5 }\n")
    write(dependency, "package zdep\nimport user.helper\npub fn number() -> i64 { return bias() }\n")
    run(command, work, env)
    write(dependency, dependency.read_text().replace("return bias()", "return bias() + 1"))
    rebuilt = run(command, work, env)
    assert "edited dependency SCC requires a joint frontend pass" in rebuilt.stderr, rebuilt.stderr


def test_live_json_field_table(work, env):
    fixture = Path(__file__).parent / "stage1_conformance/s1_pos_derive_json_wide.kova"
    checked = run([compiler, "check", fixture], work, env)
    assert "JSON derive field table: Wide" in checked.stderr, checked.stderr
    program = work / "derive-field-table"
    built = run([compiler, "build", fixture, "-o", program], work, env)
    assert "JSON derive field table: Wide" in built.stderr, built.stderr
    assert run([program], work, env).stdout == fixture.with_suffix(".stdout").read_text()


with tempfile.TemporaryDirectory(prefix="keel-native-test-") as directory:
    work = Path(directory).resolve()
    env = {**os.environ, "KEEL_CACHE_DIR": str(work / "cache"), "KEEL_DEBUG_FRONTEND": "1",
           "KOVA_CACHE_GC_INTERVAL_SECONDS": "disabled"}
    env.pop("KEEL_GLOBAL_CACHE_DIR", None)
    env.pop("KOVA_CACHE_DIR", None)
    test_native_project(work, env)
    test_imported_native_package(work, env)
    test_library_and_test_artifacts(work, env)
    test_generated_root(work, env)
    test_command_only_install(work, env)
    test_command_consumes_artifacts(work, env)
    test_shared_test_root(work, env)
    test_explicit_native_sources(work, env)
    test_incremental_package_cache(work, env)
    test_package_patch_builtin_shadowing(work, env)
    test_package_patch_json_diagnostics(work, env)
    test_check_without_text_kir(work, env)
    test_check_diagnostic_parity(work, env)
    test_check_snapshot_cache(work, env)
    test_check_metadata_cache_key(work, env)
    test_check_bmeta_companion_mutation(work, env)
    test_check_runtime_cache_key(work, env)
    test_check_distribution_shadow_cache_key(work, env)
    test_scc_package_planning(work, env)
    test_live_json_field_table(work, env)
