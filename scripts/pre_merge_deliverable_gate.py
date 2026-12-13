#!/usr/bin/env python3
"""Run deterministic Pre-R1 checks on the committed changes between two refs.

For Wasm, build kova and keel_rt_wasm with the pinned toolchain SDK. Set
KOVA_GATE_BUILD_DIR to a build or installed Kova SDK from --head if it is
outside the checkout's build directories (or --head is not the checked-out ref).
"""

from __future__ import annotations

import argparse
import ast
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from functools import cached_property
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile


WASM_DIRS = ("runtime/wasm/", "runtime/obs/", "runtime/crypto/", "std/core/")
WASM_CODE = (
    "runtime/native/rt_wasm_*", "runtime/abi/include/keel/runtime/rt_wasm*",
    "compiler/*wasm*", "src/codegen/*wasm*", "compiler/backend/llvm/bridge/llvm_bridge.*",
)
COLD_DIRS = ("bootstrap/", "runtime/sync/", "runtime/abi/")
COLD_FILES = {"CMakeLists.txt", "cmake/prepare_stage0_std.py", "scripts/ci_cache_helper.py"}
WORKFLOW_DIR = ".github/workflows/"
CPP_SUFFIXES = {".cpp", ".cc", ".cxx"}
LOCAL_STRINGS = ("192.168." + "5.4", "Cat" + "Pot", "/Users" + "/", "/private" + "/var")
L0_BUDGET = 8192
L0_WARNING = 7800
WASM_TEST = "tests/wasm/test_wasm_cli.mjs"
SEED_STUBS = "bootstrap/seed_wait_stubs.c"
WAIT_EXPORTS = "runtime/sync/wait_core_exports"
PREPARATION = "cmake/prepare_stage0_std.py"
MANIFEST_NAME = r"(?:mod\.kova|keel\.mod)"
MOD_HEADER = re.compile(r"\A(?:\s|//[^\n]*|/\*[\s\S]*?\*/)*(?:(?:pub\s+)?const\s+\w+\s*(?::\s*Mod\s*)?=\s*)?Mod\s*\{")


class GateError(Exception):
    """A check could not be completed."""


@dataclass
class Verdict:
    checks_run: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.failures


@dataclass
class RevisionRange:
    root: Path
    base: str
    head: str

    def git(self, *args: str) -> bytes:
        return git(self.root, *args)

    @cached_property
    def merge_base(self) -> str:
        return self.git("merge-base", self.base, self.head).decode().strip()

    def diff(self, *options: str) -> bytes:
        return self.git("diff", "--no-ext-diff", "--no-textconv", *options,
                        f"{self.merge_base}..{self.head}", "--")

    def read(self, path: str) -> str:
        return self.git("show", f"{self.head}:{path}").decode("utf-8", "replace")

    def paths(self, *prefixes: str) -> list[str]:
        return split_paths(self.git("ls-tree", "-r", "--name-only", "-z", self.head, "--", *prefixes))

    def extract(self, directory: Path, *paths: str) -> None:
        archive = self.git("archive", "--format=zip", self.head, "--", *paths)
        with zipfile.ZipFile(io.BytesIO(archive)) as snapshot:
            snapshot.extractall(directory)


def git(root: Path, *args: str) -> bytes:
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True)
    if result.returncode:
        raise GateError(result.stderr.decode(errors="replace").strip() or f"git {args[0]} failed")
    return result.stdout


def split_paths(output: bytes) -> list[str]:
    return [os.fsdecode(path) for path in output.split(b"\0") if path]


def check_hygiene(revisions: RevisionRange, verdict: Verdict) -> None:
    # A moved C++ file also introduces a new C++ path.
    added = split_paths(revisions.diff("--name-only", "-z", "--no-renames", "--diff-filter=A"))
    for path in added:
        if PurePosixPath(path).suffix.lower() in CPP_SUFFIXES:
            verdict.failures.append(f"hygiene: Strict De-C++ forbids new source {path}")

    patch = revisions.diff("--unified=0", "--no-color", "--no-renames").decode(errors="replace")
    in_hunk = False
    for line in patch.splitlines():
        if line.startswith("diff --git "):
            in_hunk = False
        elif not in_hunk and line.startswith("+++ "):
            path = line[4:].removeprefix("b/")
        elif line.startswith("@@ "):
            in_hunk = True
            number = int(re.search(r" \+(\d+)", line)[1])
        elif in_hunk and line.startswith(("+", " ")):
            for forbidden in LOCAL_STRINGS:
                if line.startswith("+") and forbidden in line:
                    verdict.failures.append(f"hygiene: {path}:{number} adds {forbidden!r}")
            number += 1

    result = subprocess.run(
        ["git", "-C", str(revisions.root), "diff", "--no-ext-diff", "--check",
         f"{revisions.merge_base}..{revisions.head}", "--"], capture_output=True, text=True,
    )
    if result.returncode:
        verdict.failures.extend(
            f"hygiene: git diff --check: {line}"
            for line in (result.stdout + result.stderr).splitlines() if line
        )
        if not (result.stdout or result.stderr):
            verdict.failures.append("hygiene: git diff --check failed")


def wasm_inputs(revisions: RevisionRange) -> tuple[Path, Path]:
    override = os.environ.get("KOVA_GATE_BUILD_DIR")
    if override:
        directories = [Path(override).resolve()]
    else:
        if revisions.git("rev-parse", "HEAD").decode().strip() != revisions.head:
            raise GateError("set KOVA_GATE_BUILD_DIR to a build or Kova SDK produced from --head")
        directories = [revisions.root]
        for pattern in ("build*", "out", "sdk-v2"):
            for parent in sorted(revisions.root.glob(pattern)):
                if parent.is_dir():
                    directories.extend((parent, *sorted(p for p in parent.iterdir() if p.is_dir())))
    suffix = ".exe" if os.name == "nt" else ""
    for directory in directories:
        for subdirectory in ("", "self-hosted-bin", "stage1-bin", "bin"):
            compiler = directory / subdirectory / f"kova{suffix}"
            if not compiler.is_file() or not os.access(compiler, os.X_OK):
                continue
            for runtime in (compiler.parent, compiler.parent.parent / "lib", directory / "lib", directory):
                has_core = any((runtime / name).is_file() for name in
                               ("libkeel_rt_micro_wasm32_pic.a", "libkeel_rt_core_wasm32.a"))
                if has_core and (runtime / "libkeel_rt_math_wasm32_pic.a").is_file():
                    return compiler, runtime
    raise GateError(
        "missing Stage-1 kova or wasm32 core/PIC math archives. Configure a build with the "
        "sdk-v2 toolchain, run cmake --build <build-dir> --target kova keel_rt_wasm, "
        "and set KOVA_GATE_BUILD_DIR=<build-dir> (or to the installed Kova SDK)"
    )


def run_logged(command: list[str], cwd: Path, *, env: dict[str, str] | None = None) -> tuple[int, str]:
    with tempfile.TemporaryFile() as log:
        result = subprocess.run(command, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT,
                                timeout=600)
        log.seek(max(0, log.tell() - 65536))
        tail = log.read().decode(errors="replace").splitlines()[-80:]
    return result.returncode, "\n".join(tail)


def check_wasm(revisions: RevisionRange, verdict: Verdict) -> None:
    compiler, runtime = wasm_inputs(revisions)
    node = shutil.which("node") or shutil.which("nodejs")
    if node is None:
        raise GateError("install Node.js with node:test and Response support")
    with tempfile.TemporaryDirectory(prefix="kova-gate-wasm-") as temporary:
        root = Path(temporary)
        revisions.extract(root, "tests/wasm", "std", "runtime", "core", "x")
        env = {**os.environ, "STD_DIR": str(root / "std"), "KEEL_SOURCE_ROOT": str(root),
               "KEEL_WASM_RUNTIME_DIR": str(runtime),
               "FORCE_COLOR": "0", "NODE_OPTIONS": ""}
        status, output = run_logged(
            [node, "--test-reporter=tap", str(root / WASM_TEST), "layered-1", str(compiler)],
            root, env=env,
        )
    sizes = [int(size) for size in re.findall(r"L0 raw/gzip bytes: .*?total \d+/(\d+)", output)]
    sizes.extend(int(size) for size in re.findall(r"L0 gzip: (\d+)", output))
    if sizes:
        size = max(sizes)
        if size > L0_BUDGET:
            verdict.failures.append(f"wasm_l0: layered L0 is {size:,} B gzip (limit {L0_BUDGET:,} B)")
        elif size > L0_WARNING:
            verdict.warnings.append(f"wasm_l0: layered L0 is {size:,} B gzip (target {L0_WARNING:,} B)")
    if status:
        raise GateError(f"layered-1 failed (exit {status}); check the --head build and Wasm toolchain\n{output}")
    if not sizes or not re.search(r"^\s*ok \d+ - layered SHA-512, zeroize, and AES-GCM\s*$",
                                  output, re.MULTILINE):
        raise GateError("layered-1 did not report both the L0 size and a passing crypto export test; "
                        "use a Stage-1 compiler built from --head")


# Exercise the real key computation with a tiny source tree. Comparing a second
# run checks key sensitivity without building a compiler or changing tracked files.
CACHE_PROBE = r"""
from pathlib import Path
import ci_cache_helper as cache

root = Path.cwd()
for filename in (cache.STAGE1_ENTRY, *cache.HARNESS_INPUTS, "bootstrap/stage1_seed.bc"):
    path = root / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("fixture\n", encoding="utf-8")
keys = {"os": "linux", "arch": "x86_64", "build_type": "Release", "native_bridge_key": "fixture"}

def fingerprints():
    return cache.stage1_keys(root, keys, "llvm-23", executable_identity={}, seed_fallback=True)

before = fingerprints()
with (root / "cmake/prepare_stage0_std.py").open("ab") as preparation:
    preparation.write(b"\n# Gate probe: change the cache input\n")
after = fingerprints()
unchanged = [key for key in ("stage1_objects_action_key", "stage1_exe_action_key",
                             "stage1_seed_exe_action_key")
             if key not in before or before[key] == after.get(key)]
if unchanged:
    raise SystemExit("prepare_stage0_std.py must invalidate " + ", ".join(unchanged))
"""


def check_cold_seed(revisions: RevisionRange, verdict: Verdict) -> None:
    seed_source = revisions.read(SEED_STUBS)
    stubs = set(re.findall(r"^\s*(?:bool|int32_t)\s+(keel_wait_\w+)\s*\([^)]*\)\s*\{",
                           seed_source, re.MULTILINE))
    stubs.update(re.findall(r"^\s*SEED_WAIT_STUB\(\s*(?:bool|int32_t)\s*,\s*(keel_wait_\w+)\s*,",
                            seed_source, re.MULTILINE))
    export_paths = [path for path in revisions.paths("runtime/sync") if path.startswith(WAIT_EXPORTS + ".")]
    exports = {
        symbol
        for path in export_paths
        for symbol in re.findall(r'^\s*@export\(\s*(?:symbol\s*:\s*)?"(keel_wait_\w+)"\s*\)',
                                 revisions.read(path), re.MULTILINE)
    }
    if len(exports) < 9:
        verdict.failures.append(f"cold_seed_bootstrap: expected at least 9 Wait Core/CleanupReserve exports, found {len(exports)}")
    for difference, label in ((exports - stubs, "missing seed stubs"), (stubs - exports, "seed stubs without Kova exports")):
        if difference:
            verdict.failures.append(f"cold_seed_bootstrap: {label}: {', '.join(sorted(difference))}")

    with tempfile.TemporaryDirectory(prefix="kova-gate-cache-") as temporary:
        root = Path(temporary)
        revisions.extract(root, "scripts/ci_cache_helper.py", "scripts/bootstrap_lock.py",
                          "scripts/check_cpp_loc_guard.py", "bootstrap.lock", PREPARATION)
        status, output = run_logged([sys.executable, "-I", "-c",
                                     "import sys; sys.path.insert(0, 'scripts')\n" + CACHE_PROBE], root)
    if status:
        raise GateError(f"Stage-1 cache-key probe failed\n{output}")


@dataclass(frozen=True)
class Template:
    path: str
    line: int
    filename: str
    header: str


def python_templates(path: str, source: str) -> list[Template]:
    tree = ast.parse(source, filename=path)
    nodes = list(ast.walk(tree))
    values = {node.targets[0].id: node.value for node in nodes
              if isinstance(node, ast.Assign) and len(node.targets) == 1
              and isinstance(node.targets[0], ast.Name)}
    def resolve(node: ast.expr) -> ast.expr:
        # Follow simple template/path assignments without evaluating source code.
        visited = set()
        while isinstance(node, ast.Name) and node.id in values and node.id not in visited:
            visited.add(node.id)
            node = values[node.id]
        return node

    templates = []
    for call in nodes:
        if not isinstance(call, ast.Call):
            continue
        if isinstance(call.func, ast.Attribute) and call.func.attr in {"write_text", "write_bytes"} and call.args:
            target, content = call.func.value, call.args[0]
        elif len(call.args) >= 2 and (
            isinstance(call.func, ast.Name) and call.func.id in {"write", "write_file"}
            or isinstance(call.func, ast.Attribute) and call.func.attr in {"write", "write_file"}
        ):
            target, content = call.args[:2]
        else:
            continue
        filenames = [node.value for node in ast.walk(resolve(target)) if isinstance(node, ast.Constant)
                     and isinstance(node.value, str) and re.search(rf"(?:^|/){MANIFEST_NAME}$", node.value)]
        if not filenames:
            continue
        content = resolve(content)
        while isinstance(content, ast.BinOp) and isinstance(content.op, (ast.Add, ast.Mod)):
            content = resolve(content.left)
        if isinstance(content, ast.JoinedStr) and content.values:
            content = content.values[0]
        if not isinstance(content, ast.Constant) or not isinstance(content.value, (str, bytes)):
            continue
        header = content.value.decode(errors="replace") if isinstance(content.value, bytes) else content.value
        templates.append(Template(path, content.lineno, PurePosixPath(filenames[-1]).name, header))
    return templates


def generated_templates(path: str, source: str) -> list[Template]:
    name = PurePosixPath(path).name
    manifest = re.fullmatch(rf"({MANIFEST_NAME})(?:\.(?:in|tmpl|template))?", name)
    if manifest:
        return [Template(path, 1, manifest[1], source)]
    if path.endswith(".py") and re.search(MANIFEST_NAME, source):
        return python_templates(path, source)
    # Recognize literal writes in scripts and here-documents used by the shell fixtures.
    forms = (
        rf"""(?:writeFile(?:Sync)?|write_text|write_file)\([^\n]*?({MANIFEST_NAME})["'`][^\n]*?,\s*(["'`])([\s\S]*?)\2""",
        rf"""(?:printf|echo)\s+(["'])(.*?)\1[^\n]*?>[^\n]*?({MANIFEST_NAME})\b""",
        rf"""cat[^\n]*?>[^\n]*?({MANIFEST_NAME})[^\n]*?<<-?\s*["']?(\w+)["']?[^\n]*\n([\s\S]*?)^\s*\2\s*$""",
        rf"""cat[^\n]*?<<-?\s*["']?(\w+)["']?[^\n]*?>[^\n]*?({MANIFEST_NAME})[^\n]*\n([\s\S]*?)^\s*\1\s*$""",
    )
    templates = []
    for index, form in enumerate(forms):
        for match in re.finditer(form, source, re.MULTILINE):
            filename_group, header_group = ((1, 3), (3, 2), (1, 3), (2, 3))[index]
            filename, header = match[filename_group], match[header_group]
            templates.append(Template(path, source.count("\n", 0, match.start()) + 1, filename, header))
    return templates


def workflow_jobs(source: str) -> list[list[str]]:
    # Read the block-style step lists used in this repo. Preserve run-script
    # indentation and resolve the same step anchors used by the workflows.
    lines = source.splitlines()
    jobs = []
    anchors = {}
    index = 0
    while index < len(lines):
        steps_key = re.fullmatch(r"( +)steps:\s*(?:#.*)?", lines[index])
        index += 1
        if not steps_key:
            continue
        indent = len(steps_key[1])
        steps = []
        while index < len(lines):
            line = lines[index]
            start = re.match(r"^( +)-\s+(\S.*)$", line)
            if line.strip() and len(line) - len(line.lstrip()) <= indent and not start:
                break
            index += 1
            if not start or len(start[1]) < indent:
                continue
            step_indent = len(start[1])
            heading = start[2]
            block = [] if heading.startswith(("&", "*")) else [heading]
            while index < len(lines):
                child = lines[index]
                if child.strip() and len(child) - len(child.lstrip()) <= step_indent:
                    break
                block.append(child[step_indent + 2:])
                index += 1
            step = "\n".join(block)
            if heading.startswith("&"):
                anchors[heading[1:].split()[0]] = step
            if heading.startswith("*"):
                step = anchors.get(heading[1:].split()[0], "")
            steps.append(step)
        jobs.append(steps)
    return jobs


def workflow_errors(steps: list[str]) -> list[str]:
    producers = {}
    errors = []
    for step in steps:
        step_id = re.search(r"^id:\s*([\w-]+)", step, re.MULTILINE)
        if re.search(r"^uses:\s*['\"]?kova-pl/setup-kova@", step, re.MULTILINE):
            inputs = re.search(r"^with:\s*\n((?:[ \t]+[^\n]*\n?)*)", step, re.MULTILINE)
            version = re.search(r"^ +version:\s*([^\n]+)", inputs[1], re.MULTILINE) if inputs else None
            value = version[1].split(" #", 1)[0].strip().strip("'\"") if version else ""
            pin = re.fullmatch(r"\$\{\{\s*steps\.([\w-]+)\.outputs\.([\w-]+)\s*\}\}", value)
            if pin:
                producer = producers.get(pin[1], "")
                if (pin[2] == "stage0_version" and re.search(
                        r"scripts/ci_cache_helper\.py\s+native-keys\b[\s\S]*?--github-output\b", producer)):
                    continue
                if ("bootstrap.lock" in producer and "stage0_version" in producer
                        and "GITHUB_OUTPUT" in producer and f"{pin[2]}=" in producer):
                    continue
            label = step_id[1] if step_id else "setup-kova"
            errors.append(f"{label} must read stage0_version from bootstrap.lock (version: {value or 'missing'})")
        if step_id:
            producers[step_id[1]] = step
    return errors


def check_migration(revisions: RevisionRange, templates: list[Template], verdict: Verdict) -> None:
    lock = json.loads(revisions.read("bootstrap.lock"))
    if not isinstance(lock, dict) or not isinstance(lock.get("stage0_version"), str) or not lock["stage0_version"].strip():
        verdict.failures.append("migration_workflow_lock: bootstrap.lock needs a stage0_version")
    for path in revisions.paths(WORKFLOW_DIR):
        if path.endswith((".yml", ".yaml")):
            errors = dict.fromkeys(error for steps in workflow_jobs(revisions.read(path))
                                   for error in workflow_errors(steps))
            verdict.failures.extend(f"migration_workflow_lock: {path}: {error}" for error in errors)
    for template in templates:
        # mod.kova still has a legacy parser. Generated mod.kova uses the typed syntax.
        if template.filename == "mod.kova" and not MOD_HEADER.match(template.header):
            verdict.failures.append(f"migration_workflow_lock: {template.path}:{template.line}: "
                                    "generated mod.kova must start with Mod {")


def evaluate(revisions: RevisionRange, dry_run: bool, verdict: Verdict) -> None:
    paths = split_paths(revisions.diff("--name-only", "-z", "--no-renames"))
    # Filter deleted paths while selecting generators. Deletions still trigger
    # the path-based gates because they can break the corresponding contracts.
    deleted = set(split_paths(revisions.diff("--name-only", "-z", "--no-renames", "--diff-filter=D")))
    templates = []
    template_errors = []
    for path in paths:
        if path.startswith(("scripts/", "tests/")) and path not in deleted:
            try:
                templates.extend(generated_templates(path, revisions.read(path)))
            except SyntaxError as error:
                template_errors.append(f"migration_workflow_lock: cannot inspect generator {path}: {error}")

    checks = [("hygiene", lambda: check_hygiene(revisions, verdict))]
    if any(path.startswith(WASM_DIRS) or any(fnmatchcase(path, glob) for glob in WASM_CODE)
           for path in paths):
        checks.append(("wasm_l0", lambda: check_wasm(revisions, verdict)))
    if any(path.startswith(COLD_DIRS) or path in COLD_FILES for path in paths):
        checks.append(("cold_seed_bootstrap", lambda: check_cold_seed(revisions, verdict)))
    if templates or template_errors or any(path == "bootstrap.lock" or path.startswith(WORKFLOW_DIR)
                                            for path in paths):
        checks.append(("migration_workflow_lock", lambda: check_migration(revisions, templates, verdict)))

    verdict.checks_run.extend(name for name, _ in checks)
    if not dry_run:
        verdict.failures.extend(template_errors)
        for name, check in checks:
            try:
                check()
            except (GateError, OSError, ValueError, subprocess.TimeoutExpired) as error:
                verdict.failures.append(f"{name}: {error}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="origin/dev/0.4.6")
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--json", action="store_true", help="print the machine-readable verdict")
    parser.add_argument("--dry-run", action="store_true", help="list selected checks without running them")
    args = parser.parse_args()
    verdict = Verdict()
    try:
        root = Path(os.fsdecode(git(Path.cwd(), "rev-parse", "--show-toplevel").rstrip(b"\n")))
        base, head = (git(root, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()
                      for ref in (args.base, args.head))
        evaluate(RevisionRange(root, base, head), args.dry_run, verdict)
    except (GateError, OSError, SyntaxError) as error:
        verdict.failures.append(str(error))

    if args.json:
        report = {"passed": verdict.passed, "checks_run": verdict.checks_run,
                  "failures": verdict.failures, "warnings": verdict.warnings}
        if args.dry_run:
            report["dry_run"] = True
        print(json.dumps(report))
    else:
        status = "Dry run" if args.dry_run else "Passed" if verdict.passed else "Failed"
        print(f"{status} | {', '.join(verdict.checks_run)}")
        for warning in verdict.warnings:
            print(f"WARNING {warning}")
        for failure in verdict.failures:
            print(f"FAIL {failure}")
    return 0 if verdict.passed else 1


if __name__ == "__main__":
    sys.exit(main())
