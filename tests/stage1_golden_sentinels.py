#!/usr/bin/env python3
"""Run the Stage-0 retirement sentinels against the public Stage-1 compiler."""

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "stage1_conformance"
MANIFEST = Path(__file__).with_name("stage1_golden_manifest.json")
SENTINEL_COUNT = 228
# Sorted invocation identities from the expanded parity gate.
SENTINEL_INVENTORY_SHA256 = "f9ca948aab8441d716f505cbb1e9c6adb9643d5c8d59ea0f25be65953a90059d"
WORK_PREFIX = "@work/"
LOCATION = r"(.+):([1-9][0-9]*):([1-9][0-9]*)"
ERROR = r"error\[([^\]]*)\]:"
INLINE_ERROR = re.compile(LOCATION + ": " + ERROR)
ERROR_HEADER = re.compile(ERROR)
ARROW_LOCATION = re.compile(r"  --> " + LOCATION + "$")
EXTENSION_LAYOUTS = ("nested-source", "flat-source", "nested-bmeta", "flat-bmeta")


def relative_path(value):
    path = Path(value)
    return bool(value and not path.is_absolute() and not path.anchor
                and "\\" not in value and ":" not in value and ".." not in path.parts
                and value == path.as_posix() and value != ".")


def invocation_key(case):
    return (case["command"], case["source"], case.get("cwd", ""), case.get("variant", ""),
            case.get("env", {}).get("KEEL_LOG", "0"))


def load_manifest():
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    cases = manifest["cases"]
    if len(cases) != SENTINEL_COUNT:
        raise ValueError(f"expected {SENTINEL_COUNT} sentinels, found {len(cases)}")

    seen = set()
    for case in cases:
        command, source = case["command"], case["source"]
        if command not in {"run", "check", "test", "build"} or not relative_path(source.removeprefix(WORK_PREFIX)):
            raise ValueError(f"invalid command or source in {case!r}")
        if not source.startswith(WORK_PREFIX) and not (ROOT / source).is_file():
            raise ValueError(f"fixture is missing: {source}")
        cwd = case.get("cwd", "")
        if cwd and not relative_path(cwd):
            raise ValueError(f"invalid working directory for {source}: {cwd!r}")
        variant = case.get("variant", "")
        if source == "@work/extension-imports/src/main.kova":
            if variant not in EXTENSION_LAYOUTS:
                raise ValueError(f"invalid extension layout: {variant!r}")
        elif variant:
            raise ValueError(f"unexpected variant for {source}: {variant!r}")
        env = case.get("env", {})
        if env not in ({}, {"KEEL_LOG": "0"}, {"KEEL_LOG": "1"}, {"KEEL_PREVIEWS": ""}):
            raise ValueError(f"invalid environment for {source}: {env!r}")
        # Default values supplied explicitly describe the same invocation.
        key = invocation_key(case)
        if key in seen:
            raise ValueError(f"duplicate sentinel: {key}")
        seen.add(key)

        status, stdout = case["exit"], case["stdout"]
        if type(status) is not int or not 0 <= status <= 255 or not isinstance(stdout, str):
            raise ValueError(f"invalid exit status or stdout for {source}")
        diagnostic = case["diagnostic"]
        if status:
            code, file, line, column = diagnostic or (None,) * 4
            if (not re.fullmatch(r"E[0-9]+", code or "")
                    or not relative_path((file or "").removeprefix(WORK_PREFIX))
                    or not all(type(pos) is int and pos > 0 for pos in (line, column))):
                raise ValueError(f"expected a primary diagnostic and span for {source}")
        elif diagnostic is not None:
            raise ValueError(f"unexpected diagnostic for successful case {source}")
    inventory = json.dumps(sorted(seen), separators=(",", ":")).encode("utf-8")
    if hashlib.sha256(inventory).hexdigest() != SENTINEL_INVENTORY_SHA256:
        raise ValueError("sentinel inventory differs from the frozen parity corpus")
    return manifest


def write_fixture(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content.encode("utf-8"))


def copy_fixture(source, destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)


def compile_metadata(compiler, source, output, work, env):
    result = invoke(compiler, ["check", source, "--emit-bmeta"], work, env)
    if result.returncode or not result.stdout:
        raise ValueError(f"metadata setup for {source} failed (exit {result.returncode}): "
                         f"{result.stderr.decode('utf-8', errors='replace')}")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(result.stdout)


def legacy_metadata_for_host(document):
    # The frozen Stage-0 payload declares a target for its aligned struct.
    # Both supported architectures use the same 64-bit field layouts here.
    summary = document["summary"]
    layout = summary["target_layout"]
    machine = platform.machine().lower()
    layout["target_arch"] = {"arm64": "aarch64", "amd64": "x86_64"}.get(machine, machine)
    layout["target_os"] = {"darwin": "macos", "win32": "windows"}.get(sys.platform, sys.platform)
    body = json.dumps(summary, separators=(",", ":")).encode("utf-8")
    fingerprint = 14695981039346656037
    for byte in body:
        fingerprint = ((fingerprint ^ byte) * 1099511628211) & ((1 << 64) - 1)
    document["fingerprint"] = document["semantic_fingerprint"] = f"{fingerprint:016x}"
    return json.dumps(document, separators=(",", ":")) + "\n"


def prepare_extension_imports(project, variant, metadata):
    flat = project / "x/probe.kova"
    nested = project / "x/probe/probe.kova"
    write_fixture(project / "src/main.kova", """package app
import x.probe.{ExtensionProbe}
pub fn read_probe(probe: ExtensionProbe) -> i64 { return probe.value }
""")
    probe = "package x.probe\npub struct ExtensionProbe { pub value: i64 }\n"
    if variant == "nested-source":
        write_fixture(flat, "package x.probe\n")
        write_fixture(nested, probe)
    elif variant == "flat-source":
        write_fixture(flat, probe)
    else:
        output = nested if variant == "nested-bmeta" else flat
        write_fixture(output.with_suffix(".bmeta"), metadata)
        write_fixture(project / "probe-source.kova", probe)


def stage_bundled_compiler(compiler, destination):
    from migrated_l3.compiler_sidecar import stage_shared_bridge

    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as staging:
        staged = Path(staging) / destination.name
        with compiler.open("rb") as source, staged.open("wb") as output:
            shutil.copyfileobj(source, output)
            output.flush()
            os.fsync(output.fileno())
        shutil.copymode(compiler, staged)
        stage_shared_bridge(compiler, destination)
        os.replace(staged, destination)


def prepare_bundled_extension(compiler, work, project):
    bundle = work / "extension-bundle"
    if os.name == "nt":
        shutil.copytree(ROOT / "std", bundle / "std")
    else:
        (bundle / "std").symlink_to(ROOT / "std", target_is_directory=True)
        (bundle / "lib").symlink_to(compiler.parent, target_is_directory=True)
    write_fixture(bundle / "x/bundle_probe/bundle_probe.kova",
                  "package x.bundle_probe\npub fn bundled_answer() -> i64 { return 42 }\n")
    write_fixture(work / "extension-caller/x/bundle_probe/bundle_probe.kova",
                  "package x.bundle_probe\n")
    write_fixture(project / "mod.kova", 'Mod {name: "bundled_extension", version: "0.1.0"}\n')
    write_fixture(project / "src/main.kova", """package bundled_extension
import x.bundle_probe.{bundled_answer}
pub fn main() -> i64 {
    return bundled_answer() - 42
}
""")
    return bundle / "bin" / compiler.name


def prepare_x_dependency(compiler, work, project, env):
    dependency = work / "x-dependency"
    write_fixture(project / "mod.kova",
                  'Mod {name: "x_alias", version: "0.1.0", deps: {x: {package: "x_dependency", path: "../x-dependency"}}}\n')
    write_fixture(dependency / "mod.kova", 'Mod {name: "x_dependency", version: "0.1.0"}\n')
    write_fixture(dependency / "src/lib.kova", "package x_dependency\npub fn x_answer() -> i64 { return 42 }\n")
    write_fixture(dependency / "src/pg.kova", "package x_dependency.pg\npub fn x_pg_answer() -> i64 { return 42 }\n")
    write_fixture(project / "src/main.kova", """package x_alias
import x
import x.pg
pub fn main() -> i64 {
    return x_answer() - x_pg_answer()
}
""")
    result = invoke(compiler, ["fetch", project], work, env)
    if result.returncode:
        raise ValueError(f"dependency setup failed (exit {result.returncode}): "
                         f"{result.stderr.decode('utf-8', errors='replace')}")


def prepare_case(compiler, case, work, env, frozen_metadata):
    source = case["source"]
    if not source.startswith(WORK_PREFIX):
        path = ROOT / source
        return compiler, path, path

    relative = Path(source.removeprefix(WORK_PREFIX))
    path = work / relative
    scenario = relative.parts[0]
    project = work / scenario
    if scenario == "issue6-bmeta":
        fixture = FIXTURES / "core_i6_bmeta"
        compile_metadata(compiler, fixture / "api.kova", project / "api.bmeta", work, env)
        copy_fixture(fixture / path.name, path)
    elif scenario == "struct-defaults-bmeta":
        fixture = FIXTURES / "struct_field_defaults_cross_pkg"
        copy_fixture(fixture / "lib.kova", project / "lib.kova")
        compile_metadata(compiler, project / "lib.kova", project / "lib.bmeta", work, env)
        (project / "lib.kova").rename(project / "lib.source")
        copy_fixture(fixture / path.name, path)
    elif scenario == "struct-defaults-bmeta-forms":
        fixture = FIXTURES / "struct_field_defaults_bmeta_forms"
        copy_fixture(fixture / "main.kova", path)
        metadata = path.with_name("lib.bmeta")
        if path.parent.name == "stage0":
            write_fixture(metadata, frozen_metadata["struct_defaults"])
        else:
            library = project / "lib.kova"
            copy_fixture(fixture / "lib.kova", library)
            compile_metadata(compiler, library, metadata, work, env)
    elif scenario == "external":
        copy_fixture(FIXTURES / "pos_context_mem.kova", path)
    elif scenario == "path with spaces":
        copy_fixture(ROOT / "examples" / path.name, path)
    elif scenario == "extension-imports":
        prepare_extension_imports(project, case["variant"], frozen_metadata["extension_imports"])
        return compiler, path, path
    elif scenario == "bundled-extension":
        return prepare_bundled_extension(compiler, work, project), path, path
    elif scenario == "x-alias":
        prepare_x_dependency(compiler, work, project, env)
        return compiler, path, path
    else:
        raise ValueError(f"unknown generated fixture: {source}")
    return compiler, path, relative


def invoke(compiler, arguments, cwd, env):
    return subprocess.run([compiler, *arguments], cwd=cwd, env=env, capture_output=True, timeout=60)


def diagnostic_path(file, base, work):
    path = (base / file).resolve()
    if path.is_relative_to(work):
        return WORK_PREFIX + path.relative_to(work).as_posix()
    if path.is_relative_to(ROOT):
        return path.relative_to(ROOT).as_posix()
    return path.as_posix()


def diagnostics(stderr, base, work):
    pending = None
    for text in stderr.splitlines():
        header = ERROR_HEADER.match(text)
        inline = INLINE_ERROR.match(text)
        if (header or inline) and pending is not None:
            yield [pending, None, None, None]
            pending = None
        if inline:
            file, line, column, code = inline.groups()
            yield [code, diagnostic_path(file, base, work), int(line), int(column)]
        elif header:
            pending = header[1]
        elif pending is not None and (location := ARROW_LOCATION.match(text)):
            file, line, column = location.groups()
            yield [pending, diagnostic_path(file, base, work), int(line), int(column)]
            pending = None
    if pending is not None:
        yield [pending, None, None, None]


def run_case(compiler, case, work, env, frozen_metadata):
    env = {**env, "TMPDIR": str(work), "TMP": str(work), "TEMP": str(work),
           "KEEL_LOCAL_CACHE_DIR": str(work / "local-cache"), **case.get("env", {})}
    compiler, path, argument = prepare_case(compiler, case, work, env, frozen_metadata)
    if not path.is_file() and not (case["command"] == "build" and path.is_dir()):
        raise ValueError(f"fixture is missing: {path}")
    result = invoke(compiler, [case["command"], argument], work / case.get("cwd", ""), env)
    stderr = result.stderr.decode("utf-8", errors="replace")
    found = list(diagnostics(stderr, path.parent, work))
    primary = found[0] if found else None
    stdout = result.stdout
    if os.name == "nt":
        stdout = stdout.replace(b"\r\n", b"\n")

    failures = []
    if result.returncode != case["exit"]:
        failures.append(f"exit {result.returncode}, expected {case['exit']}")
    if stdout != case["stdout"].encode("utf-8"):
        failures.append(f"stdout {stdout!r}, expected {case['stdout'].encode('utf-8')!r}")
    if primary != case["diagnostic"]:
        failures.append(f"primary diagnostic {primary!r}, expected {case['diagnostic']!r}")
    if case.get("diagnostic_text", "") not in stderr:
        failures.append(f"missing diagnostic text {case['diagnostic_text']!r}")
    if case.get("marked_diagnostics"):
        code = case["diagnostic"][0]
        required = {line for line, text in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
                    if text.endswith(f"// expect {code}")}
        actual = {line for actual_code, file, line, _ in found
                  if actual_code == code and file == case["source"]}
        if not required or required - actual:
            failures.append(f"missing {code} at marked lines {sorted(required - actual)}")
    if failures and stderr:
        failures.append(stderr.rstrip())
    return failures


def positive_jobs(value):
    jobs = int(value)
    if jobs < 1:
        raise argparse.ArgumentTypeError("jobs must be at least 1")
    return jobs


def shard_number(value):
    index, separator, count = value.partition("/")
    if not separator or not index.isdecimal() or not count.isdecimal():
        raise argparse.ArgumentTypeError("shard must be an index/count pair")
    index, count = int(index), int(count)
    if not 1 <= index <= count <= SENTINEL_COUNT:
        raise argparse.ArgumentTypeError("shard index/count is out of range")
    return index, count


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kova", type=Path, help="public Stage-1 compiler")
    parser.add_argument("--jobs", type=positive_jobs,
                        default=os.environ.get("KEEL_SENTINEL_JOBS", str(min(4, os.cpu_count() or 1))),
                        help="subprocess workers (defaults to KEEL_SENTINEL_JOBS or up to 4 CPUs)")
    parser.add_argument("--shard", type=shard_number, default=(1, 1),
                        help="run this one-based index/count slice of the golden cases")
    args = parser.parse_args()
    compiler = args.kova.resolve()
    if not compiler.is_file() or not os.access(compiler, os.X_OK):
        parser.error(f"missing compiler executable: {compiler}")
    try:
        manifest = load_manifest()
        frozen_metadata = {
            "struct_defaults": legacy_metadata_for_host(manifest["legacy_struct_defaults_bmeta"]),
            "extension_imports": json.dumps(manifest["legacy_extension_bmeta"], separators=(",", ":")) + "\n",
        }
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.error(f"invalid golden manifest: {error}")

    index, count = args.shard
    cases = sorted(manifest["cases"], key=invocation_key)[index - 1::count]
    passed = 0
    with TemporaryDirectory(prefix="keel-stage1-golden-") as temporary:
        temporary = Path(temporary).resolve()
        global_cache = os.environ.get("KEEL_GLOBAL_CACHE_DIR")
        # Resolve relative paths before spawning subprocesses in per-case directories.
        cache = Path(global_cache).resolve() if global_cache else temporary / "global-cache"
        # KEEL_CACHE_DIR takes precedence over the shared CAS root.
        env = {**os.environ, "KEEL_LOG": "0", "KEEL_PREVIEWS": "",
               "KEEL_CACHE_DIR": "", "KEEL_GLOBAL_CACHE_DIR": str(cache)}

        # Forked children can inherit a writer until exec, even after the parent
        # closes it. Publish every bundled compiler before any worker can fork.
        staging_errors = {}
        for index, case in enumerate(cases, 1):
            if case["source"].removeprefix(WORK_PREFIX).split("/", 1)[0] != "bundled-extension":
                continue
            try:
                stage_bundled_compiler(compiler, temporary / str(index) / "extension-bundle" / "bin" / compiler.name)
            except OSError as error:
                staging_errors[index] = str(error)

        def run_item(item):
            index, case = item
            work = temporary / str(index)
            if index in staging_errors:
                return [staging_errors[index]]
            try:
                work.mkdir(exist_ok=True)
                return run_case(compiler, case, work, env, frozen_metadata)
            except (OSError, ValueError, subprocess.TimeoutExpired) as error:
                return [str(error)]

        with ThreadPoolExecutor(max_workers=args.jobs) as executor:
            # map yields in case order even when workers finish out of order.
            results = executor.map(run_item, enumerate(cases, 1))
            for case, failures in zip(cases, results):
                if failures:
                    context = {key: case[key] for key in ("cwd", "variant", "env") if key in case}
                    label = f"{case['command']} {case['source']}"
                    if context:
                        label += f" {context}"
                    print(f"FAIL {label}", *failures, sep="\n  ", file=sys.stderr)
                else:
                    passed += 1
    print(f"{passed}/{len(cases)} Stage-1 golden sentinels passed", flush=True)
    return int(passed != len(cases))


if __name__ == "__main__":
    sys.exit(main())
