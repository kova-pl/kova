"""Shared helpers for the Final Wave B CLI acceptance suites."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
KOVA_BIN = Path(
    os.environ.get("KOVA_BIN", ROOT / "build" / ("kova.exe" if os.name == "nt" else "kova"))
).resolve()


def clean_env(
    extra: dict[str, str] | None = None,
    *,
    no_cache: bool = False,
    strip_z3: bool = False,
) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("KEEL_")}
    env["PYTHONUTF8"] = "1"
    env["KOVA_SOURCE_ROOT"] = str(ROOT)
    env["KOVA_STD_DIR"] = str(ROOT / "std")
    if no_cache:
        env["KOVA_NO_CACHE"] = "1"
    if strip_z3:
        env.pop("Z3_BIN", None)
    if extra:
        env.update(extra)
    return env


def run_kova(
    cwd: Path,
    *args: str,
    env: dict[str, str] | None = None,
    timeout: int = 180,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(KOVA_BIN), *args],
        cwd=cwd,
        env=env or clean_env(),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def build_and_run(
    work: Path,
    source: str,
    extra_build_args: tuple[str, ...] = ("--opt=0",),
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    source_path = work / "main.kova"
    output_path = work / ("main.exe" if os.name == "nt" else "main")
    source_path.write_text(source, encoding="utf-8", newline="\n")
    built = run_kova(
        work,
        "build",
        *extra_build_args,
        str(source_path),
        "-o",
        str(output_path),
        env=env,
    )
    if built.returncode != 0:
        return built
    return subprocess.run(
        [str(output_path)],
        cwd=work,
        env=env or clean_env(),
        capture_output=True,
        text=True,
        timeout=180,
    )


def write_pkg(
    root: Path,
    pkg_name: str,
    files: dict[str, str],
    deps: dict[str, str] | None = None,
) -> Path:
    pkg_root = root / "packages" / pkg_name
    src_root = pkg_root / "src"
    src_root.mkdir(parents=True, exist_ok=True)
    lines = ["Mod {", f'    name: "{pkg_name}",', '    version: "0.1.0",']
    if deps:
        lines.append('    deps: {')
        for name, spec in deps.items():
            lines.append(f'        {name}: "{spec}",')
        lines.append("    },")
    lines.append("}")
    (pkg_root / "mod.kova").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    for rel, text in files.items():
        path = src_root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    return pkg_root


def parse_json_stdout(proc: subprocess.CompletedProcess[str]) -> dict:
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(
            f"invalid JSON (exit {proc.returncode}): {exc}\n"
            f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        ) from exc


def symbol_contracts(data: dict) -> dict[str, dict]:
    rows = data.get("symbols", [])
    out: dict[str, dict] = {}
    for row in rows:
        if isinstance(row, dict) and isinstance(row.get("contract"), dict):
            out[str(row.get("symbol"))] = row["contract"]
    return out


def isolated_env(cache_dir: Path, **extra: str) -> dict[str, str]:
    env = clean_env(no_cache=True)
    env["KOVA_CACHE_DIR"] = str(cache_dir)
    env["KOVA_GLOBAL_CACHE_DIR"] = str(cache_dir)
    env["KOVA_CACHE_GC_INTERVAL_SECONDS"] = "disabled"
    env.update(extra)
    return env


def executable_output(work: Path) -> Path:
    return work / ("main.exe" if os.name == "nt" else "main")


def build_file(work: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return run_kova(work, "build", *args, env=env)


def run_executable(work: Path, exe: Path | None = None, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(exe or executable_output(work))],
        cwd=work,
        env=env or clean_env(),
        capture_output=True,
        text=True,
        timeout=180,
    )


def remove_tree(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)


class FinalWaveBTestCase:
    """Mixin that skips only when the compiler binary has not been built."""

    def require_kova(self) -> None:
        import unittest

        if not KOVA_BIN.is_file():
            raise unittest.SkipTest(f"kova binary not found at {KOVA_BIN}; set KOVA_BIN")

    def tempdir(self, prefix: str = "final-wave-b-") -> Path:
        tmp = tempfile.TemporaryDirectory(prefix=prefix)
        self.addCleanup(tmp.cleanup)
        return Path(tmp.name)
