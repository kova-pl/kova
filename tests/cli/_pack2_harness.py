"""Shared fixtures for Milestone B Giant-P1-Pack2 unittest suites."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping

REPO_ROOT = Path(__file__).resolve().parents[2]
BASELINE_ROOT = REPO_ROOT / "tools" / "baselines" / "pack2"


def resolve_kova_bin() -> Path:
    candidates = []
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin:
        candidates.append(Path(env_bin))
    candidates.extend(
        [
            REPO_ROOT / "build" / "kova",
            REPO_ROOT / "build-release" / "kova",
            Path("/tmp/v-gp1b/kova"),
        ]
    )
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    raise unittest.SkipTest("KOVA_BIN is unset and no usable build/kova was found")


@dataclass
class CommandResult:
    argv: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str

    @property
    def output(self) -> str:
        return self.stdout + self.stderr

    def json(self) -> object:
        text = self.stdout.strip()
        if not text:
            raise AssertionError(f"command produced no JSON: {self.argv}")
        return json.loads(text)

    def assert_ok(self) -> None:
        if self.returncode != 0:
            raise AssertionError(
                f"command failed ({self.returncode}): {' '.join(self.argv)}\n"
                f"{self.output[-4000:]}"
            )


class KovaPack2Runner:
    """One temporary workspace per suite; probes are compiled in batches."""

    def __init__(self, kova_bin: Path | None = None) -> None:
        self.kova_bin = Path(kova_bin) if kova_bin else resolve_kova_bin()
        self._tmp = tempfile.TemporaryDirectory(prefix="kova-pack2-")
        self.workdir = Path(self._tmp.name)

    def cleanup(self) -> None:
        self._tmp.cleanup()

    def path(self, relative: str) -> Path:
        target = self.workdir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        return target

    def write(self, relative: str, text: str) -> Path:
        target = self.path(relative)
        target.write_text(text, encoding="utf-8")
        return target

    def _run(
        self,
        args: Iterable[str],
        *,
        timeout: float = 15.0,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        argv = tuple(str(part) for part in args)
        merged_env = os.environ.copy()
        merged_env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
        if env:
            merged_env.update(env)
        completed = subprocess.run(
            argv,
            cwd=self.workdir,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=merged_env,
        )
        return CommandResult(argv, completed.returncode, completed.stdout, completed.stderr)

    def run_check_json(self, source: str | Path, *extra: str) -> CommandResult:
        return self._run(
            [self.kova_bin, "check", "--format", "json", *extra, str(source)]
        )

    def run_query(self, *args: str) -> CommandResult:
        return self._run([self.kova_bin, "query", *args, "--json"])

    def run_api_diff(self, old: str | Path, new: str | Path) -> CommandResult:
        return self._run([self.kova_bin, "api-diff", str(old), str(new)])

    def compile_and_run(
        self,
        source: str | Path,
        *,
        target: str | None = None,
        timeout: float = 15.0,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        argv: list[str] = [str(self.kova_bin), "run"]
        if target:
            argv.extend(["--target", target])
        argv.append(str(source))
        return self._run(argv, timeout=timeout, env=env)


class DiffOracle:
    """Exact-downstream comparator shared by the five pack2 suites."""

    def __init__(self, baseline_name: str | None = None) -> None:
        self.baseline: dict = {}
        if baseline_name:
            path = BASELINE_ROOT / baseline_name
            self.baseline = json.loads(path.read_text(encoding="utf-8"))

    @staticmethod
    def compare_const_native_wasm(
        const: object, native: object, wasm: object | None = None
    ) -> None:
        if native != const:
            raise AssertionError(f"native output differs from const:\n{native!r}\n!=\n{const!r}")
        if wasm is not None and wasm != const:
            raise AssertionError(f"wasm32 output differs from const:\n{wasm!r}\n!=\n{const!r}")

    def assert_matches(self, actual: object, key: str | None = None) -> None:
        expected = self.baseline if key is None else self.baseline[key]
        if actual != expected:
            raise AssertionError(
                f"baseline mismatch for {key or '<root>'}:\n"
                f"actual={actual!r}\nexpected={expected!r}"
            )

    @staticmethod
    def assert_diag_code(result: CommandResult, code: str) -> None:
        if not re.search(rf"\bE{re.escape(code.lstrip('E'))}\b", result.output):
            raise AssertionError(f"missing diagnostic {code}:\n{result.output[-4000:]}")


STRUCT_DECL = re.compile(
    r"(?m)^\s*(?:pub\s+)?struct\s+\w+(?:\s*<[^>{}]*>)?\s*\{\s*(?P<body>[^{}]*)\}"
)
MUTATING_CLOSURE = re.compile(r"(?m)^\s*(?P<lhs>\w+)\s*=\s*(?P<rhs>[^\n]*)\|")


def lint_seed_compat(source: str) -> list[str]:
    """Conservative static checks for the 0.5.0 seed grammar."""
    errors: list[str] = []
    for match in STRUCT_DECL.finditer(source):
        body = match.group("body")
        for entry in body.split(","):
            field = entry.strip()
            if not field:
                continue
            if ":" not in field and "=" not in field:
                line = source[: match.start("body")].count("\n") + 1
                errors.append(f"struct field omits default near line {line}: {field!r}")
    for match in MUTATING_CLOSURE.finditer(source):
        rhs = match.group("rhs")
        if "mut" not in match.group("lhs") and "mut" not in rhs:
            continue
        errors.append(
            "mutating closure must use mut || syntax near: "
            f"{match.group('lhs')} = {rhs.strip()}"
        )
    return errors


def assert_seed_compat(source: str) -> None:
    errors = lint_seed_compat(source)
    if errors:
        raise AssertionError("0.5.0 seed compatibility errors:\n" + "\n".join(errors))


def load_baseline(name: str) -> dict:
    return json.loads((BASELINE_ROOT / name).read_text(encoding="utf-8"))


class Pack2TestCase(unittest.TestCase):
    """Auto-manages the shared runner; subclasses may override kova_bin."""

    kova_bin: Path | None = None

    @classmethod
    def setUpClass(cls) -> None:
        cls.runner = KovaPack2Runner(cls.kova_bin)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.runner.cleanup()
