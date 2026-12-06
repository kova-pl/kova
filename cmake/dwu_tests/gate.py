"""Register and audit the explicit DWU suite inventory; never accept an empty run."""

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate manifest key: {key}")
        result[key] = value
    return result


def load_manifest(path, root):
    suites = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_object)
    if not isinstance(suites, dict) or not suites:
        raise ValueError("empty or invalid suite manifest")
    directories = {p.name for p in (root / "tests/dwu").iterdir()
                   if p.is_dir() and re.fullmatch(r"[0-9]{3}", p.name)}
    if directories != suites.keys():
        raise ValueError(f"suite directories differ: unlisted={sorted(directories - suites.keys())}, "
                         f"missing={sorted(suites.keys() - directories)}")
    for name, suite in suites.items():
        if not isinstance(suite, dict) or suite.get("kind") not in {
                "shell", "unittest", "kova", "keel", "external"}:
            raise ValueError(f"invalid suite: {name}")
        files = suite.get("files")
        if not isinstance(files, list) or not files or len(files) != len(set(files)):
            raise ValueError(f"empty or duplicate suite files: {name}")
        for file in files:
            base = (root / "tests/dwu" / name).resolve()
            target = (base / file).resolve()
            if not target.is_relative_to(base) or not target.is_file():
                raise ValueError(f"missing or unsafe suite file: {name}/{file}")
        if suite["kind"] == "external" and not suite.get("reason"):
            raise ValueError(f"external suite needs a reason: {name}")
    if not any(suite["kind"] != "external" for suite in suites.values()):
        raise ValueError("zero runnable suites")
    return suites


def registration_matches(test, root, manifest, build):
    command = test.get("command", [])
    if (len(command) < 3 or command[1] != "-B" or
            Path(command[0]).resolve() != Path(sys.executable).resolve() or
            Path(command[2]).resolve() != Path(__file__).resolve()):
        return False
    try:
        args = argument_parser().parse_args(command[3:])
    except (SystemExit, argparse.ArgumentError):
        return False
    if args.source_dir.resolve() != root or args.manifest.resolve() != manifest.resolve():
        return False
    if test["name"] == "keel_dwu_manifest":
        return args.build_dir is not None and args.build_dir.resolve() == build.resolve()
    return args.suite == test["name"].removeprefix("keel_dwu_")


def audit(suites, build, ctest, config, root, manifest):
    if not (build / "CTestTestfile.cmake").is_file():
        raise ValueError(f"missing CTest inventory: {build}/CTestTestfile.cmake")
    command = [ctest, "--test-dir", str(build), "--show-only=json-v1", "--no-tests=error"]
    if config:
        command += ["-C", config]
    result = subprocess.run(command, text=True, capture_output=True)
    if result.returncode:
        raise ValueError(f"CTest inventory failed ({result.returncode}): {result.stdout}{result.stderr}")
    tests = json.loads(result.stdout)["tests"]
    if not tests:
        raise ValueError("zero tests in CTest inventory")
    counts = Counter(test["name"] for test in tests)
    duplicates = sorted(name for name, count in counts.items() if count != 1)
    expected = {f"keel_dwu_{name}" for name, suite in suites.items() if suite["kind"] != "external"}
    expected.add("keel_dwu_manifest")
    actual = {name for name in counts if name.startswith("keel_dwu_")}
    disabled = sorted(test["name"] for test in tests if test["name"] in expected and
                      any(p["name"] == "DISABLED" and p["value"]
                          for p in test.get("properties", [])))
    commands = sorted(test["name"] for test in tests if test["name"] in expected and
                      not registration_matches(test, root, manifest, build))
    if duplicates or expected != actual or disabled or commands:
        raise ValueError(f"CTest manifest mismatch: missing={sorted(expected - actual)}, "
                         f"unexpected={sorted(actual - expected)}, duplicates={duplicates}, "
                         f"disabled={disabled}, commands={commands}")
    print(f"DWU manifest matches {len(expected)} CTest entries")


def run_suite(name, suite, root, compiler, bash):
    base = root / "tests/dwu" / name
    kind = suite["kind"]
    if kind == "shell":
        commands = [[bash, str(base / file)] for file in suite["files"]]
    elif kind == "unittest":
        commands = [[sys.executable, "-B", "-m", "unittest", "discover", "-v",
                     "-s", str(base), "-t", str(base)]]
    elif kind in {"kova", "keel"}:
        if not compiler:
            raise ValueError(f"suite {name} requires --compiler")
        commands = [[compiler, "run", str(base / file)] for file in suite["files"]]
    else:
        raise ValueError(f"suite {name} is registered externally: {suite['reason']}")
    environment = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    if compiler:
        environment.update(KOVA_BIN=compiler, KEELC=compiler)
    # Keep output file-backed: some suites emit large compiler diagnostics.
    with tempfile.TemporaryDirectory(prefix=f"dwu-{name}-") as scratch:
        environment["TMPDIR"] = scratch
        for command in commands:
            with tempfile.TemporaryFile() as output:
                result = subprocess.run(command, cwd=root, env=environment,
                                        stdout=output, stderr=subprocess.STDOUT)
                output.seek(0)
                transcript = output.read().decode("utf-8", errors="replace")
            print(transcript, end="", flush=True)
            if re.search(r"\bRan 0 tests?\b|\b0 tests? (?:passed|ran)\b|No tests were found",
                         transcript, re.IGNORECASE):
                raise ValueError(f"zero-test pass in suite {name}")
            if result.returncode:
                return result.returncode if result.returncode > 0 else 1
            # A shell exit status alone cannot distinguish a completed suite from
            # a no-op. Recognize counts and completion lines used by our runners.
            if kind == "shell" and not re.search(
                    r"^(?:Ran [1-9][0-9]* tests?\b.*|[1-9][0-9]* tests? (?:passed|ran)\b.*|"
                    r"\[PASS\] .+|PASS .+|.+\bPASS|.+\b(?:fixtures|checks) passed(?:[ .(].*)?|"
                    r"Passed [1-9][0-9]* transcripts\b.*)\s*$", transcript, re.MULTILINE):
                raise ValueError(f"no shell test completion in suite {name}: {command[-1]}")
    return 0


def argument_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-dir", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, default=Path(__file__).with_name("suites.json"))
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--list", action="store_true")
    mode.add_argument("--suite")
    mode.add_argument("--build-dir", type=Path)
    parser.add_argument("--compiler", default=os.environ.get("KOVA_BIN") or os.environ.get("KEELC"))
    parser.add_argument("--bash", default="bash")
    parser.add_argument("--ctest", default="ctest")
    parser.add_argument("--config", default="")
    return parser


def main():
    args = argument_parser().parse_args()
    try:
        root = args.source_dir.resolve()
        suites = load_manifest(args.manifest, root)
        if args.list:
            print(";".join(name for name, suite in suites.items() if suite["kind"] != "external"))
        elif args.suite:
            return run_suite(args.suite, suites[args.suite], root, args.compiler, args.bash)
        else:
            audit(suites, args.build_dir, args.ctest, args.config, root, args.manifest)
    except (ValueError, OSError, KeyError, TypeError) as error:
        print(f"DWU gate: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
