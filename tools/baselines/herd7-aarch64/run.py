"""Optional herd7 AArch64 model runner for KOV-1938.

The runner validates the pinned tool and model lock before launching an
explicitly supplied herd7. It never downloads tools, never uses the network,
and never treats model evidence as hardware evidence.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid


HERE = Path(__file__).resolve().parent
DEFAULT_MANIFEST = HERE / "manifest-v1.json"
STATUSES = ("ok", "missing_tool", "bad_model", "timeout", "parse_error")
EXIT_CODES = {
    "ok": 0,
    "bad_model": 1,
    "timeout": 1,
    "parse_error": 1,
    "missing_tool": 3,
}
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
INCLUDE_RE = re.compile(r'^\s*include\s+"([^"]+)"\s*$')
STATE_COUNT_RE = re.compile(r"^\s*States\s+(\d+)\s*$")
WITNESSES_RE = re.compile(
    r"^\s*Positive:\s*(\d+)\s+Negative:\s*(\d+)\s*$", re.I)
OBSERVATION_RE = re.compile(
    r"^\s*Observation\s+(\S+)\s+(Never|Sometimes|Always)\s+(\d+)\s+(\d+)\s*$",
    re.I)


class ManifestError(ValueError):
    pass


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def make_run_id() -> str:
    return f"kov1938-{uuid.uuid4().hex}"


def _as_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def load_manifest(path: Path | str = DEFAULT_MANIFEST) -> dict:
    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ManifestError(f"cannot read manifest: {error}") from error
    if not isinstance(document, dict):
        raise ManifestError("manifest must be a JSON object")
    if document.get("schema") != "kova.herd7-aarch64.manifest.v1":
        raise ManifestError("unexpected manifest schema")
    if document.get("ticket") != "KOV-1938":
        raise ManifestError("manifest must record ticket KOV-1938")
    if not re.fullmatch(r"[0-9a-f]{40}", document.get("base_commit", "")):
        raise ManifestError("manifest base_commit must be a full 40-digit digest")
    source = document.get("source") or {}
    source_fields = (
        "repository", "tag", "commit", "archive_url", "archive_sha256", "license")
    if not all(isinstance(source.get(key), str) and source[key] for key in source_fields):
        raise ManifestError(
            "manifest source must pin repository, tag, commit, archive, and license")
    if not re.fullmatch(r"[0-9a-f]{40}", source["commit"]):
        raise ManifestError("source commit must be a full 40-digit digest")
    if not SHA256_RE.match(source["archive_sha256"]):
        raise ManifestError("source archive_sha256 must be a lowercase SHA-256 digest")
    tool = document.get("tool") or {}
    if (tool.get("name"), tool.get("version"), tool.get("version_argv")) != (
            "herd7", source["tag"], ["-version"]):
        raise ManifestError(
            "tool name/version/version_argv must agree with the pinned source")
    expected_version = f"{source['tag']}, Rev: {source['commit']}"
    if tool.get("expected_version_line") != expected_version:
        raise ManifestError("expected_version_line must equal the pinned herd7 -version line")
    accepted_versions = tool.get("accepted_version_lines")
    if (not isinstance(accepted_versions, list)
            or expected_version not in accepted_versions
            or accepted_versions != [expected_version, f"{source['tag']}, Rev: exported"]):
        raise ManifestError(
            "accepted_version_lines must allow the pinned commit and exported tarball build")
    model = document.get("model") or {}
    if (model.get("name"), model.get("library_path"), model.get("entry")) != (
            "AArch64", "herd/libdir", "aarch64.cat"):
        raise ManifestError("manifest must pin the AArch64 herd/libdir model")
    invocation = model.get("invocation") or {}
    if invocation.get("argv") != [
            "-cat", "{model_root}/aarch64.cat", "{litmus}", "-o", "{output_dir}"]:
        raise ManifestError("manifest must pin the exact herd7 model invocation")
    if invocation.get("output_glob") != "{output_dir}/*.dot":
        raise ManifestError("manifest must pin the raw diagram output glob")
    files = model.get("files")
    if not isinstance(files, list) or not files:
        raise ManifestError("manifest model.files must be a nonempty list")
    entries = {}
    expected_fields = {"path", "role", "version", "bytes", "sha256", "includes"}
    for file_record in files:
        if not isinstance(file_record, dict) or set(file_record) != expected_fields:
            raise ManifestError(f"model file fields must be exactly {sorted(expected_fields)}")
        relative = file_record["path"]
        if (not isinstance(relative, str) or not relative
                or Path(relative).is_absolute() or ".." in Path(relative).parts):
            raise ManifestError(f"model path must stay inside its root: {relative}")
        if relative in entries:
            raise ManifestError(f"duplicate model path: {relative}")
        if file_record["role"] not in {"entry", "include"}:
            raise ManifestError(f"bad model role: {relative}")
        if file_record["version"] != source["tag"]:
            raise ManifestError(f"model version for {relative} must match source tag")
        if not isinstance(file_record["bytes"], int) or file_record["bytes"] < 0:
            raise ManifestError(f"bad model byte count: {relative}")
        if not isinstance(file_record["sha256"], str) or not SHA256_RE.match(file_record["sha256"]):
            raise ManifestError(f"invalid model digest: {relative}")
        if (not isinstance(file_record["includes"], list)
                or any(not isinstance(item, str) for item in file_record["includes"])):
            raise ManifestError(f"bad include list: {relative}")
        if len(set(file_record["includes"])) != len(file_record["includes"]):
            raise ManifestError(f"duplicate include in {relative}")
        entries[relative] = file_record
    entry_name = model["entry"]
    if entry_name not in entries or entries[entry_name]["role"] != "entry":
        raise ManifestError("aarch64.cat must be the sole entry")
    if sum(record["role"] == "entry" for record in files) != 1:
        raise ManifestError("manifest must contain exactly one entry")
    for relative, file_record in entries.items():
        for include in file_record["includes"]:
            if include not in entries:
                raise ManifestError(f"{relative} includes unlocked file {include}")
    reachable, pending = {entry_name}, [entry_name]
    while pending:
        current = pending.pop()
        for include in entries[current]["includes"]:
            if include not in reachable:
                reachable.add(include)
                pending.append(include)
    if reachable != set(entries):
        orphans = sorted(set(entries) - reachable)
        raise ManifestError(f"unreachable model files: {orphans}")
    visiting, visited = set(), set()

    def visit(relative: str) -> None:
        if relative in visiting:
            raise ManifestError(f"include cycle at {relative}")
        if relative in visited:
            return
        visiting.add(relative)
        for include in entries[relative]["includes"]:
            visit(include)
        visiting.remove(relative)
        visited.add(relative)

    visit(entry_name)
    budget = document.get("budget") or {}
    if set(budget) != {"timeout_seconds", "memory_mib", "wall_timeout_seconds"}:
        raise ManifestError("budget fields are incomplete")
    if not all(isinstance(budget[key], int) and budget[key] > 0
               for key in ("timeout_seconds", "memory_mib")):
        raise ManifestError("timeout_seconds and memory_mib must be positive integers")
    if (not isinstance(budget["wall_timeout_seconds"], (int, float))
            or budget["wall_timeout_seconds"] <= 0):
        raise ManifestError("wall_timeout_seconds must be positive")
    raw = document.get("raw_output") or {}
    if (raw.get("schema") != "kova.herd7-aarch64.raw.v1"
            or raw.get("record_schema") != "kova.herd7-aarch64.raw-record.v1"
            or raw.get("format") != "JSON Lines"
            or raw.get("fields") != ["schema", "kind", "run_id", "stream", "seq", "text"]
            or raw.get("kind") != "model"
            or raw.get("hardware_verified") is not False):
        raise ManifestError("raw output contract must remain model-only JSON Lines")
    return document


def find_model_root(executable: str | None, libdir: Path | None) -> Path | None:
    if libdir is not None:
        return libdir
    if not executable:
        return None
    resolved = Path(executable).resolve()
    candidates = (
        resolved.parent / "libdir",
        resolved.parent / "herd" / "libdir",
        resolved.parent.parent / "lib" / "herd" / "libdir",
    )
    return next((candidate for candidate in candidates if candidate.is_dir()), None)


def _actual_includes(path: Path) -> set[str]:
    includes = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        match = INCLUDE_RE.match(line)
        if match:
            includes.add(match.group(1))
    return includes


def verify_model(model: dict, model_root: Path | None) -> tuple[list[dict], list[str]]:
    records, errors = [], []
    if model_root is None:
        for expected in model["files"]:
            records.append({
                "path": expected["path"],
                "role": expected["role"],
                "sha256": None,
                "expected_sha256": expected["sha256"],
                "present": False,
            })
        return records, []
    root = model_root.resolve()
    for expected in model["files"]:
        relative = expected["path"]
        candidate = (model_root / relative).resolve()
        present, actual = False, None
        try:
            candidate.relative_to(root)
        except ValueError:
            errors.append(f"{relative}: path escapes model root")
        else:
            if candidate.is_file():
                present = True
                actual = sha256_file(candidate)
                if actual != expected["sha256"]:
                    errors.append(
                        f"{relative}: digest {actual} != {expected['sha256']}")
                if candidate.stat().st_size != expected["bytes"]:
                    errors.append(f"{relative}: byte count differs from the pinned source")
            else:
                errors.append(f"{relative}: model file is missing")
        records.append({
            "path": relative,
            "role": expected["role"],
            "sha256": actual,
            "expected_sha256": expected["sha256"],
            "present": present,
        })
    for expected in model["files"]:
        candidate = (model_root / expected["path"]).resolve()
        if not candidate.is_file():
            continue
        try:
            actual = _actual_includes(candidate)
        except (OSError, UnicodeError) as error:
            errors.append(f"{expected['path']}: cannot read model file: {error}")
            continue
        pinned = set(expected["includes"])
        if actual != pinned:
            errors.append(
                f"{expected['path']}: includes {sorted(actual)} != pinned {sorted(pinned)}")
    return records, errors


def parse_report(stdout: str, expected: str) -> tuple[dict, list[str]]:
    state_count = None
    witness = None
    observations = []
    for line in stdout.splitlines():
        state_match = STATE_COUNT_RE.match(line)
        if state_match:
            state_count = int(state_match.group(1))
            continue
        witness_match = WITNESSES_RE.match(line)
        if witness_match:
            witness = (int(witness_match.group(1)), int(witness_match.group(2)))
            continue
        observation_match = OBSERVATION_RE.match(line)
        if observation_match:
            observations.append({
                "test": observation_match.group(1),
                "outcome": observation_match.group(2).capitalize(),
                "positive": int(observation_match.group(3)),
                "negative": int(observation_match.group(4)),
            })
    if observations:
        main = observations[-1]
        outcome = {
            "herd_outcome": main["outcome"],
            "state_count": state_count,
            "observation_positive": main["positive"],
            "observation_negative": main["negative"],
            "witness_positive": witness[0] if witness else None,
            "witness_negative": witness[1] if witness else None,
            "observations": observations,
        }
    else:
        outcome = {
            "herd_outcome": None,
            "state_count": state_count,
            "observation_positive": None,
            "observation_negative": None,
            "witness_positive": witness[0] if witness else None,
            "witness_negative": witness[1] if witness else None,
            "observations": [],
        }
    errors = []
    if not observations:
        errors.append("herd7 stdout has no Observation line")
    if witness is None:
        errors.append("herd7 stdout lacks Positive/Negative witness counts")
    if state_count is None:
        errors.append("herd7 stdout lacks a States count")
    if errors:
        return outcome, errors
    main = observations[-1]
    if main["outcome"] not in {"Never", "Sometimes", "Always"}:
        errors.append(f"unknown herd7 observation: {main['outcome']}")
    if expected == "forbidden":
        if main["outcome"] != "Never":
            errors.append(
                f"expected forbidden outcome, observed {main['outcome']} "
                f"observation=({main['positive']}, {main['negative']})")
    elif expected == "allowed":
        if main["outcome"] == "Never":
            errors.append(
                f"expected allowed outcome, observed {main['outcome']} "
                f"observation=({main['positive']}, {main['negative']})")
    else:
        errors.append(f"unknown expected outcome: {expected}")
    return outcome, errors


def base_report(manifest: dict, run_id: str, requested: str | None) -> dict:
    return {
        "schema": "kova.herd7-aarch64.report.v1",
        "status": "missing_tool",
        "run_id": run_id,
        "source_revision": {
            "ticket": manifest["ticket"],
            "base_commit": manifest["base_commit"],
        },
        "tool": {
            "name": "herd7",
            "requested_path": requested,
            "version": manifest["tool"]["version"],
            "version_line": None,
            "expected_line": manifest["tool"]["expected_version_line"],
        },
        "model": {
            "name": "AArch64",
            "entry": "aarch64.cat",
            "model_root": None,
            "files": [],
            "digest_status": "unverified",
        },
        "budget": {
            "timeout_seconds": manifest["budget"]["timeout_seconds"],
            "memory_mib": manifest["budget"]["memory_mib"],
            "wall_timeout_seconds": manifest["budget"]["wall_timeout_seconds"],
            "elapsed_seconds": None,
            "exceeded": "none",
        },
        "invocation": {"argv": [], "cwd": None},
        "litmus": {
            "path": None,
            "sha256": None,
            "expected": "forbidden",
            "test": None,
        },
        "outcome": {
            "herd_outcome": None,
            "state_count": None,
            "observation_positive": None,
            "observation_negative": None,
            "witness_positive": None,
            "witness_negative": None,
            "observations": [],
        },
        "raw": {
            "schema": "kova.herd7-aarch64.raw.v1",
            "capture_path": None,
            "stdout_sha256": None,
            "stderr_sha256": None,
            "records": [],
        },
        "evidence": {"kind": "model", "hardware_verified": False},
        "diagnostics": [],
    }


def append_raw(report: dict, run_id: str, stdout: str, stderr: str) -> None:
    stdout = _as_text(stdout)
    stderr = _as_text(stderr)
    for stream, text in (("stdout", stdout), ("stderr", stderr)):
        for seq, line in enumerate(text.splitlines()):
            report["raw"]["records"].append({
                "schema": "kova.herd7-aarch64.raw-record.v1",
                "kind": "model",
                "run_id": run_id,
                "stream": stream,
                "seq": seq,
                "text": line,
            })
    report["raw"]["stdout_sha256"] = sha256_bytes(stdout.encode("utf-8"))
    report["raw"]["stderr_sha256"] = sha256_bytes(stderr.encode("utf-8"))


def finalize(report: dict, capture: Path | None, errors: list[str]) -> tuple[dict, list[str]]:
    report["diagnostics"] = list(errors)
    if capture is not None:
        report["raw"]["capture_path"] = str(capture)
        capture.parent.mkdir(parents=True, exist_ok=True)
        capture.write_text(
            json.dumps(report, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    return report, errors


def _clamp_limit(value: int, hard: int, infinity: int) -> int:
    if hard == infinity:
        return value
    if value == infinity or value > hard:
        return hard
    return value


def _apply_process_limits(budget: dict, *, resource_module=None,
                          platform: str | None = None) -> None:
    """Best-effort rlimits for the child pre-exec hook.

    Darwin rejects RLIMIT_AS and any request above the current hard limit with
    ValueError/OSError. Requests are clamped to the hard limit, RLIMIT_AS is
    skipped on Darwin, and every rejection is swallowed: an exception escaping
    preexec_fn aborts the launch as ``subprocess.SubprocessError``.
    """
    if resource_module is None:
        import resource as resource_module
    if platform is None:
        platform = sys.platform
    infinity = getattr(resource_module, "RLIM_INFINITY", None)
    cpu = budget["timeout_seconds"]
    requested = [("RLIMIT_CPU", cpu, cpu + 1)]
    if platform != "darwin":
        memory = budget["memory_mib"] * 1024 * 1024
        requested.append(("RLIMIT_AS", memory, memory))
    for name, soft, hard in requested:
        res = getattr(resource_module, name, None)
        if res is None:
            continue
        try:
            _, current_hard = resource_module.getrlimit(res)
        except (ValueError, OSError):
            continue
        if infinity is not None:
            soft = _clamp_limit(soft, current_hard, infinity)
            hard = _clamp_limit(hard, current_hard, infinity)
        try:
            resource_module.setrlimit(res, (soft, hard))
        except (ValueError, OSError):
            pass


def _posix_preexec(budget: dict):
    def preexec() -> None:
        _apply_process_limits(budget)

    return preexec


def _run_process(argv: list[str], cwd: Path, budget: dict,
                 timeout: float) -> subprocess.CompletedProcess:
    preexec = _posix_preexec(budget) if os.name == "posix" else None

    return subprocess.run(
        argv,
        cwd=cwd,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=timeout,
        check=False,
        preexec_fn=preexec,
    )


def _budget_exceeded(result: subprocess.CompletedProcess) -> str | None:
    if os.name == "posix":
        sigxcpu = getattr(signal, "SIGXCPU", None)
        if sigxcpu is not None and result.returncode == -sigxcpu:
            return "timeout"
    output = f"{_as_text(result.stdout)}\n{_as_text(result.stderr)}".lower()
    if any(token in output for token in (
            "memoryerror", "cannot allocate memory", "out of memory")):
        return "memory"
    return None


def classify(executable: str | None, model: dict, model_root: Path | None,
             manifest: dict, litmus: Path | None, expected: str,
             capture: Path | None) -> tuple[dict, list[str]]:
    run_id = make_run_id()
    report = base_report(manifest, run_id, executable)
    report["model"]["model_root"] = str(model_root) if model_root else None
    report["litmus"]["expected"] = expected
    resolved = None
    if executable:
        candidate = Path(executable)
        if candidate.is_file():
            resolved = str(candidate.resolve())
        else:
            resolved = shutil.which(executable)
    if resolved is None:
        report["status"] = "missing_tool"
        report["model"]["files"], model_errors = verify_model(model, model_root)
        if model_root is not None:
            report["model"]["digest_status"] = "mismatch" if model_errors else "verified"
        return finalize(report, capture, ["herd7 executable not found"])
    report["tool"]["requested_path"] = resolved
    report["model"]["files"], model_errors = verify_model(model, model_root)
    if model_root is None:
        report["status"] = "bad_model"
        return finalize(
            report, capture,
            ["model root not provided; pass --libdir or place aarch64.cat beside herd7"])
    report["model"]["digest_status"] = "mismatch" if model_errors else "verified"
    if model_errors:
        report["status"] = "bad_model"
        return finalize(report, capture, model_errors)
    if litmus is None or not litmus.is_file():
        report["status"] = "parse_error"
        return finalize(report, capture, ["litmus file is missing"])
    report["litmus"] = {
        "path": str(litmus),
        "sha256": sha256_file(litmus),
        "expected": expected,
        "test": litmus.stem,
    }
    invocation = manifest["model"]["invocation"]["argv"]
    values = {
        "model_root": str(model_root),
        "litmus": str(litmus.resolve()),
        "output_dir": ".",
    }
    report["invocation"]["argv"] = [
        resolved, *[piece.format(**values) for piece in invocation]]
    start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="kov1938-herd7-") as directory:
        output_dir = Path(directory)
        values["output_dir"] = str(output_dir)
        report["invocation"] = {
            "argv": [resolved, *[piece.format(**values) for piece in invocation]],
            "cwd": str(output_dir),
        }
        version_argv = [piece.format() for piece in manifest["tool"]["version_argv"]]
        try:
            version_result = _run_process(
                [resolved, *version_argv], output_dir,
                manifest["budget"], manifest["budget"]["timeout_seconds"])
        except subprocess.TimeoutExpired as timeout:
            report["status"] = "timeout"
            report["budget"]["exceeded"] = "timeout"
            append_raw(report, run_id, _as_text(timeout.stdout), _as_text(timeout.stderr))
            report["budget"]["elapsed_seconds"] = round(time.monotonic() - start, 3)
            return finalize(report, capture, ["herd7 version probe exceeded the timeout budget"])
        except OSError as error:
            report["status"] = "missing_tool"
            return finalize(report, capture, [f"cannot execute herd7: {error}"])
        report["budget"]["elapsed_seconds"] = round(time.monotonic() - start, 3)
        version_line = _as_text(version_result.stdout or version_result.stderr).strip()
        report["tool"]["version_line"] = version_line
        exceeded = _budget_exceeded(version_result)
        if exceeded:
            report["status"] = "timeout"
            report["budget"]["exceeded"] = exceeded
            append_raw(report, run_id, version_result.stdout, version_result.stderr)
            return finalize(
                report, capture,
                [f"herd7 version probe exceeded the {exceeded} budget"])
        if version_result.returncode != 0:
            report["status"] = "missing_tool"
            append_raw(report, run_id, version_result.stdout, version_result.stderr)
            return finalize(
                report, capture,
                [f"herd7 version probe exited {version_result.returncode}"])
        if version_line not in manifest["tool"]["accepted_version_lines"]:
            report["status"] = "missing_tool"
            append_raw(report, run_id, version_result.stdout, version_result.stderr)
            return finalize(
                report, capture,
                [f"herd7 version {version_line!r} does not match "
                 f"{manifest['tool']['accepted_version_lines']!r}"])
        try:
            result = _run_process(
                report["invocation"]["argv"], output_dir,
                manifest["budget"], manifest["budget"]["wall_timeout_seconds"])
        except subprocess.TimeoutExpired as timeout:
            report["status"] = "timeout"
            report["budget"]["exceeded"] = "wall_timeout"
            append_raw(report, run_id, _as_text(timeout.stdout), _as_text(timeout.stderr))
            report["budget"]["elapsed_seconds"] = round(time.monotonic() - start, 3)
            return finalize(report, capture, ["herd7 exceeded the wall-clock budget"])
        except OSError as error:
            report["status"] = "missing_tool"
            report["budget"]["elapsed_seconds"] = round(time.monotonic() - start, 3)
            return finalize(report, capture, [f"cannot execute herd7: {error}"])
        report["budget"]["elapsed_seconds"] = round(time.monotonic() - start, 3)
        append_raw(report, run_id, result.stdout, result.stderr)
        exceeded = _budget_exceeded(result)
        if exceeded:
            report["status"] = "timeout"
            report["budget"]["exceeded"] = exceeded
            return finalize(report, capture, [f"herd7 exceeded the {exceeded} budget"])
        if result.returncode != 0:
            report["status"] = "parse_error"
            return finalize(report, capture, [f"herd7 exited {result.returncode}"])
        parsed, parse_errors = parse_report(result.stdout, expected)
        report["outcome"] = parsed
        report["status"] = "ok" if not parse_errors else "parse_error"
        return finalize(report, capture, parse_errors)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--herd7", default=None, help="explicit herd7 executable")
    parser.add_argument("--libdir", type=Path, default=None,
                        help="root containing aarch64.cat and its includes")
    parser.add_argument("--litmus", type=Path, default=None,
                        help="single AArch64 litmus test")
    parser.add_argument("--expect", choices=("allowed", "forbidden"), default="forbidden")
    parser.add_argument("--capture", type=Path, default=None,
                        help="write the JSON report")
    parser.add_argument("--json", action="store_true", help="print only the JSON report")
    args = parser.parse_args(argv)
    try:
        manifest = load_manifest(args.manifest)
    except ManifestError as error:
        parser.error(str(error))
    executable = args.herd7 or os.environ.get("HERD7") or shutil.which("herd7")
    libdir = args.libdir or (
        Path(os.environ["HERD7_LIBDIR"]) if os.environ.get("HERD7_LIBDIR") else None)
    model_root = find_model_root(executable, libdir)
    report, errors = classify(executable, manifest["model"], model_root,
                              manifest, args.litmus, args.expect, args.capture)
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(f"KOV-1938 herd7 AArch64: status={report['status']} "
              f"run={report['run_id']} evidence={report['evidence']['kind']}")
        for error in errors:
            print(f"  {error}", file=sys.stderr)
    return EXIT_CODES[report["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
