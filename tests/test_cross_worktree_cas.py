"""Exercise shared CAS with two relocated source trees and compiler copies.

Run with python3 tests/test_cross_worktree_cas.py path/to/build/kova.
"""

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


REPO = Path(__file__).resolve().parents[1]
TRACE_PREFIX = "[cache-trace] "


def run(command, cwd, env, expected=0):
    result = subprocess.run(
        command, cwd=cwd, env=env, capture_output=True, text=True, timeout=120, check=False,
    )
    assert result.returncode == expected, (command, result.returncode, result.stdout, result.stderr)
    return result


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def write_project(root):
    write(root / "mod.kova", 'Mod { name: "relocated", paths: ["src"] }\n')
    packages = ("alpha", "beta", "gamma", "delta")
    for package in packages:
        functions = [f"fn {package}_{i}() -> i64 {{ return {i} }}" for i in range(8)]
        total = " + ".join(f"{package}_{i}()" for i in range(8))
        imports = ""
        if package == "alpha":
            imports = "".join(f"import {dep}.{{{dep}_total}}\n" for dep in packages[1:])
            total += " + beta_total() + gamma_total() + delta_total() - 84"
        write(
            root / f"src/{package}/{package}.kova",
            f"package relocated.{package}\n" + imports + "\n".join(functions)
            + f"\npub fn {package}_total() -> i64 {{ return {total} }}\n",
        )
    write(
        root / "src/main.kova",
        "\n".join(f"import {package}" for package in packages)
        + "\nimport std.cas_fixture.{standard_value}\nimport x.cas_fixture.{extension_value}\n"
        + "fn main() -> i64 {\n"
        + "    let unconsumed = 0\n"
        + "    let total = alpha_total() + beta_total() + gamma_total() + delta_total()\n"
        + '    assert_msg(total >= 112, "unexpected fixture result")\n'
        + "    return total + standard_value() + extension_value()\n}\n",
    )


def checkout_env(work, compiler, checkout, shared):
    suffix = checkout.name.removeprefix("wt-")
    standard = work / f"std-{suffix}"
    shutil.copytree(REPO / "std", standard)
    write(standard / "cas_fixture/cas_fixture.kova",
          "package std.cas_fixture\npub fn standard_value() -> i64 { return 1 }\n")
    toolchain = work / f"toolchain-{suffix}"
    (toolchain / "std").mkdir(parents=True)
    write(toolchain / "x/cas_fixture/cas_fixture.kova",
          "package x.cas_fixture\npub fn extension_value() -> i64 { return 2 }\n")
    binary = toolchain / "bin" / compiler.name
    binary.parent.mkdir()
    shutil.copy2(compiler, binary)
    env = {
        **os.environ,
        "KOVA_CACHE_DIR": str(shared),
        "KEEL_CACHE_DIR": "",
        "KEEL_GLOBAL_CACHE_DIR": "",
        "KOVA_LOCAL_CACHE_DIR": "",
        "KEEL_LOCAL_CACHE_DIR": "",
        "KOVA_STD_DIR": str(standard),
        "KEEL_STD_DIR": str(standard),
        "KEEL_SOURCE_ROOT": str(toolchain),
        "KEEL_INSTALLED_ROOT": str(toolchain),
        "KEEL_RT_LIB": str(compiler.parent / "libkeel_rt.a"),
        "KEEL_CACHE_ACCEL": "1",
        "KEEL_NO_CACHE": "0",
        "KEEL_FRONTEND_CACHE": "1",
        "KEEL_CGU_CACHE": "1",
        "KEEL_CGU_COUNT": "4",
        "KEEL_NOOP_FASTPATH": "0",
        "KOVA_CACHE_TRACE": "1",
    }
    for var in ("DYLD_LIBRARY_PATH", "LD_LIBRARY_PATH"):
        existing = os.environ.get(var)
        env[var] = str(compiler.parent) + (os.pathsep + existing if existing else "")
    return binary, env


def cache_root_precedence(compiler, work, env, shared):
    alias = work / "cache-alias"
    alias.symlink_to(shared, target_is_directory=True)
    env = {
        **env, "KOVA_CACHE_DIR": str(alias), "KEEL_CACHE_DIR": str(work / "legacy"),
        "KEEL_GLOBAL_CACHE_DIR": str(work / "older"), "HOME": str(work / "home"),
    }
    for name, expected in (
        ("KOVA_CACHE_DIR", shared),
        ("KEEL_CACHE_DIR", work / "legacy"),
        ("KEEL_GLOBAL_CACHE_DIR", work / "older"),
        ("HOME", work / "home/.cache/kova"),
    ):
        result = run([compiler, "cache", "info", "--format=json"], work, env)
        info = json.loads(result.stdout)
        assert (info["global_cache"], info["cache_source"]) == (str(expected), name), info
        if name == "KOVA_CACHE_DIR":
            assert "conflicting cache roots" in result.stderr and str(shared) in result.stderr, result.stderr
        env[name] = ""


def cache_trace(result, root):
    trace = [json.loads(line.removeprefix(TRACE_PREFIX)) for line in result.stderr.splitlines()
             if line.startswith(TRACE_PREFIX)]
    assert trace, result.stderr
    assert all(row["cache_root"] == root for row in trace), trace
    return trace


def build(compiler, env, checkout, cwd, opt, locations, exit_code):
    output = checkout / f"program-{opt}"
    result = run(
        [compiler, "build", checkout, f"--opt={opt}", "-o", output], cwd,
        {**env, "KEEL_KIR_LOCS": locations},
    )
    trace = cache_trace(result, env["KOVA_CACHE_DIR"])
    run([output], cwd, env, expected=exit_code)
    return trace


def only_layer(trace, layer):
    row, = [row for row in trace if row["layer"] == layer]
    return row


def test_cross_worktree(compiler, work):
    first, second = work / "wt-1", work / "wt-10"
    write_project(first)
    shutil.copytree(first, second)
    shared = work / "shared-cache"
    shared.mkdir()
    first_compiler, first_env = checkout_env(work, compiler, first, shared)
    second_compiler, second_env = checkout_env(work, compiler, second, shared)
    cache_root_precedence(first_compiler, work, first_env, shared)

    for opt, locations in ((0, "1"), (2, "2")):
        cold = build(first_compiler, first_env, first, first, opt, locations, 115)
        assert not (second / ".kova-cache").exists()
        warm = build(second_compiler, second_env, second, work, opt, locations, 115)
        front_cold, front_warm = only_layer(cold, "frontend"), only_layer(warm, "frontend")
        assert (front_cold["misses"], front_warm["hits"]) == (1, 1), (cold, warm)
        assert front_cold["key"] == front_warm["key"], (cold, warm)
        cgu_cold, cgu_warm = only_layer(cold, "cgu"), only_layer(warm, "cgu")
        assert (cgu_cold["misses"], cgu_warm["hits"], cgu_warm["misses"]) == (4, 4, 0), (cold, warm)
        assert cgu_cold["key"] == cgu_warm["key"], (cold, warm)
        if opt == 0:
            objects = [path.read_bytes() for path in shared.glob("cas/??/cgu-*.o")]
            assert len(objects) == 4
            # DWARF may store the directory and filename in separate strings.
            for directory, filename in (
                (b"src/alpha", b"alpha.kova"),
                (b"@std/cas_fixture", b"cas_fixture.kova"),
                (b"@toolchain/x/cas_fixture", b"cas_fixture.kova"),
            ):
                assert any(directory in data and filename in data for data in objects), directory
            assert all(marker not in data for data in objects for marker in (
                b"/wt-1", b"/std-1", b"/toolchain-1",
            ))
            shutil.rmtree(second / ".kova-cache")

    old_objects = set(shared.glob("cas/??/cgu-*.o"))
    leaf = second / "src/alpha/alpha.kova"
    write(leaf, leaf.read_text(encoding="utf-8").replace("return 0", "return 10", 1))
    edited = build(second_compiler, second_env, second, work, 2, "2", 125)
    frontend = only_layer(edited, "frontend")
    assert frontend["misses"] == 1 and "src/alpha/alpha.kova" in frontend["hint"], edited
    cgu = only_layer(edited, "cgu")
    assert (cgu["hits"], cgu["misses"]) == (3, 1), edited
    bmeta = [row for row in edited if row["layer"] == "bmeta"]
    assert sum(row["hits"] for row in bmeta) >= 3 and not any(row["misses"] for row in bmeta), edited
    assert len(set(shared.glob("cas/??/cgu-*.o")) - old_objects) == 1

    # Check the same source closure in both checkouts after restoring the edit.
    write(leaf, (first / "src/alpha/alpha.kova").read_text(encoding="utf-8"))
    for checkout, binary, env, hits in (
        (first, first_compiler, first_env, 0), (second, second_compiler, second_env, 1),
    ):
        report = run([binary, "check", "--all-targets", "--format=json", checkout], work, env)
        trace = cache_trace(report, env["KOVA_CACHE_DIR"])
        assert len(trace) == 5 and all(row["layer"] == "frontend" and row["hits"] == hits for row in trace), trace
        assert "unconsumed" in report.stdout and f"{checkout.name}/src/main.kova" in report.stdout, report.stdout


def test_unmapped_source_symlink(compiler, work):
    shared = work / "shared-cache"
    shared.mkdir(parents=True)
    traces = []
    for index, exit_code in ((1, 17), (2, 29)):
        checkout = work / f"wt-{index}"
        external = work / f"external-{index}"
        write(checkout / "mod.kova", 'Mod { name: "symlinked", paths: ["src"] }\n')
        write(checkout / "src/main.kova",
              "import helper.{helper_value}\nfn main() -> i64 { return helper_value() }\n")
        values = checkout / "src/values.kova"
        write(values, "package values\npub fn fixture_value() -> i64 { return 17 }\n")
        helper = external / "helper.kova"
        write(helper, "package helper\nimport values.{fixture_value}\n"
              "pub fn helper_value() -> i64 { return fixture_value() }\n")
        (checkout / "src/helper.kova").symlink_to(helper)
        sibling = external / "values.kova"
        if index == 1:
            # The cold build's sibling is recorded by the checkout scanner.
            sibling.symlink_to(values)
        else:
            write(sibling, f"package values\npub fn fixture_value() -> i64 {{ return {exit_code} }}\n")
        binary, env = checkout_env(work, compiler, checkout, shared)
        traces.extend(build(binary, env, checkout, work, 0, "1", exit_code))

    assert not any(row["hits"] for row in traces if row["layer"] == "frontend"), traces


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="kova-cross-worktree-") as temp:
        work = Path(temp).resolve()
        test_cross_worktree(args.compiler.resolve(), work)
        test_unmapped_source_symlink(args.compiler.resolve(), work / "symlink")


if __name__ == "__main__":
    main()
