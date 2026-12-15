#!/usr/bin/env python3
"""Run local non-CTest CI gates. Use --list for coverage and --rerun-failed to resume."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
STATE = Path(tempfile.gettempdir()) / "kova-preflight-state.json"
PYTHON = (sys.executable, "-B")


class Skip(Exception):
    """An optional tool or platform is unavailable."""


def compiler(explicit):
    if explicit:
        return Path(explicit).expanduser().resolve()
    if os.getenv("KOVA_BIN"):
        return Path(os.environ["KOVA_BIN"]).expanduser().resolve()
    name = "kova.exe" if os.name == "nt" else "kova"
    build = ROOT / "build"
    candidates = [build / name, *sorted(build.glob(f"*/{name}"))]
    return next((p.resolve() for p in candidates if p.is_file()), candidates[0])


def raise_stack():
    if sys.platform == "darwin":
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_STACK)
        target = 65520 * 1024
        if hard != resource.RLIM_INFINITY:
            target = min(target, hard)
        if soft != resource.RLIM_INFINITY and soft < target:
            try:
                resource.setrlimit(resource.RLIMIT_STACK, (target, hard))
            except (OSError, ValueError):
                pass


def run(*command, cwd=ROOT, env=None, timeout=300):
    with tempfile.TemporaryFile() as log:
        result = subprocess.run(command, cwd=cwd, env=env, stdout=log,
                                stderr=subprocess.STDOUT, timeout=timeout)
        if result.returncode:
            log.seek(max(0, log.tell() - 32768))
            tail = log.read().decode(errors="replace").splitlines()[-80:]
            raise RuntimeError(f"{subprocess.list2cmdline(command)} exited {result.returncode}\n"
                               + "\n".join(tail))


def gitattributes_lf(kova, work, profile):
    """Check effective Git attributes and tracked text in the index and checkout."""
    if not (ROOT / ".gitattributes").is_file():
        raise RuntimeError("missing .gitattributes")
    rows = subprocess.check_output(["git", "ls-files", "--eol", "-z"], cwd=ROOT)
    errors = []
    for row in os.fsdecode(rows).split("\0"):
        if not row:
            continue
        fields, path = row.split("\t", 1)
        index, tree, *attrs = fields.split()
        if path.lower().endswith((".cmd", ".bat")) or "attr/-text" in attrs:
            continue
        if "eol=lf" not in attrs or {index, tree} & {"i/crlf", "i/mixed", "w/crlf", "w/mixed"}:
            errors.append(f"{path} ({fields.strip()})")
    if errors:
        raise RuntimeError(f"{len(errors)} LF violations\n" + "\n".join(errors[:20]))


def stage1_boundaries(kova, work, profile):
    for audit in ("scripts/audit_stage1_boundaries.py", "scripts/audit_std_core_boundaries.py"):
        if (ROOT / audit).is_file():
            run(*PYTHON, audit)
    run(*PYTHON, "-m", "unittest", "-v", "tests/tooling/test_stage1_boundaries.py",
        "tests/tooling/test_ci_escalation.py", "tests/tooling/test_std_core_boundaries.py")


CHECKS = {
    "gitattributes_lf": gitattributes_lf,
    "stage1_boundaries": stage1_boundaries,
}
FULL_ONLY = set()


def save(path, state):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        json.dump(state, stream, indent=2)
    os.replace(stream.name, path)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kova", help="compiler path (defaults to KOVA_BIN or build tree)")
    parser.add_argument("--profile", choices=("quick", "full"), default="quick")
    parser.add_argument("--only", help="comma-separated check names")
    parser.add_argument("--rerun-failed", action="store_true",
                        help="omit checks already passed in the saved run")
    parser.add_argument("--state-file", type=Path, default=STATE)
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    profiles = {name: ["full"] if name in FULL_ONLY else ["quick", "full"] for name in CHECKS}
    if args.list:
        print(json.dumps(profiles) if args.json else "\n".join(
            f"{name}  {', '.join(values)}" for name, values in profiles.items()))
        return 0

    selected = {name for name in CHECKS if args.profile in profiles[name]}
    if args.only is not None:
        requested = {item.strip() for item in args.only.split(",")}
        if not requested <= selected:
            parser.error(f"unknown or unavailable for {args.profile}: {sorted(requested - selected)}")
        selected = requested

    state = {"root": str(ROOT), "profile": args.profile, "checks": {}}
    if args.rerun_failed and args.state_file.exists():
        try:
            previous = json.loads(args.state_file.read_text(encoding="utf-8"))
            if previous["root"] != str(ROOT) or previous["profile"] != args.profile:
                parser.error("state belongs to a different checkout or profile")
            state["checks"] = dict(previous["checks"])
        except (ValueError, KeyError, TypeError, OSError) as exc:
            parser.error(f"cannot load preflight state: {exc}")
    statuses = state["checks"]
    for name in selected:
        statuses.setdefault(name, "pending")
    save(args.state_file, state)
    raise_stack()
    kova = compiler(args.kova)
    results = {}
    for name, check in CHECKS.items():
        if name not in selected or statuses[name] == "pass":
            continue
        started = time.monotonic()
        try:
            with tempfile.TemporaryDirectory(prefix="kova-preflight-",
                                             ignore_cleanup_errors=os.name == "nt") as tmp:
                detail = check(kova, Path(tmp), args.profile) or ""
            status = "pass"
        except Skip as exc:
            status, detail = "skip", str(exc)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            status, detail = "fail", str(exc)
        seconds = round(time.monotonic() - started, 2)
        statuses[name] = status
        save(args.state_file, state)
        results[name] = dict(status=status, seconds=seconds, detail=detail)
        if not args.json:
            print(f"{status.upper():4} {name} ({seconds}s) {detail}", flush=True)
    if args.json:
        print(json.dumps(dict(profile=args.profile, results=results, checks=statuses)))
    elif not results:
        print("All selected checks already passed.")
    return int(any(statuses[name] == "fail" for name in selected))


if __name__ == "__main__":
    sys.exit(main())
