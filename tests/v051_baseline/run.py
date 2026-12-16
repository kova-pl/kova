"""Run the real compiler. Report semantic gaps without accepting arbitrary rejections."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import tempfile

from cases import CASES
from tooling import compare_interfaces


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def invoke(args, cwd, env, data=None):
    result = subprocess.run(args, input=data, cwd=cwd, env=env, timeout=120, capture_output=True)
    return {"exit": result.returncode, "stdout": result.stdout.decode(), "stderr": result.stderr.decode()}


def diagnostics(result):
    for line in (result["stdout"] + "\n" + result["stderr"]).splitlines():
        if not line.startswith("{"):
            continue
        obj = json.loads(line)
        if "diagnostics" in obj:
            return obj["diagnostics"]
        if "targets" in obj:
            return [d for t in obj["targets"] for d in t["diagnostics"]]
    return []


def verdict(case, rec):
    for phase in ("check", "build"):
        result = rec[phase]
        errors = [d for d in diagnostics(result) if d.get("severity") == "error"]
        if case.error:
            fragment, reason = case.error
            if result["exit"] == 0:
                return phase + ":missing-rejection"
            if result["exit"] != 1:
                return phase + ":tool-error"
            if any(d["code"].startswith("E01") for d in errors):
                return phase + ":syntax"
            if not any(Path(d["file"]).name == "main.kova"
                       and d["line"] in range(1, len(case.source.splitlines()) + 1)
                       and fragment in case.source.splitlines()[d["line"] - 1]
                       and re.search(reason, d["code"] + " " + d["message"], re.I)
                       for d in errors):
                return phase + ":wrong-rejection"
        elif result["exit"] or errors:
            return phase + ":rejected"
    if not case.error:
        ran = rec["run"]
        if ran["exit"] != 42 or tuple(ran["stdout"].splitlines()) != case.output:
            return "run:mismatch"
    return "pass"


def measure(case, cli, directory, env):
    directory.mkdir()
    src = directory / "main.kova"
    src.write_text(case.source)
    if case.library:
        (directory / "lib.kova").write_text(case.library)
    binary = directory / "app"
    record = {"input": vars(case)}
    tooling = case.name in ("scalar", "overlap")
    if tooling:
        env = dict(env, KOVA_STAGE_MEM_TRACE="1")
    for phase in ("check", "build"):
        args = [cli, phase, src, "--format=json", "--timings"]
        if phase == "build":
            args += ["--opt=0", "--backend=llvm", "-o", binary]
        record[phase] = invoke(args, directory, env)
    if not case.error and record["build"]["exit"] == 0:
        record["run"] = invoke([binary], directory, env)
    record["status"] = verdict(case, record)
    if tooling:
        record["tooling"] = compare_interfaces(cli, src, env, record, invoke, diagnostics)
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("--root", type=Path, help="distribution root, default compiler/../..")
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--case", action="append", choices=[c.name for c in CASES])
    parser.add_argument("--observe", action="store_true", help="collect gaps instead of failing on them")
    args = parser.parse_args()
    cli = args.compiler.resolve(strict=True)
    root = args.root.resolve() if args.root else cli.parent.parent
    files = [root / "bootstrap.lock", root / "build/stage1-seed-bin/verified-seed.bc",
             root / "build/libkeel_rt.a", root / "build/libkova_rt_core.a"]
    with tempfile.TemporaryDirectory(prefix="kova-m0d-") as tmp:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("KOVA_", "KEEL_"))}
        env.update(KEEL_INSTALLED_ROOT=str(root), KEEL_SOURCE_ROOT=str(root),
                   KOVA_STD_DIR=str(root / "std"), KEEL_STD_DIR=str(root / "std"),
                   KEEL_GLOBAL_CACHE_DIR=tmp + "/cache", KEEL_FRONTEND_CACHE="0", KEEL_CGU_CACHE="0")
        report = {"platform": platform.platform(), "compiler": digest(cli),
                  "version": invoke([cli, "--version"], root, env),
                  "hashes": {str(p.relative_to(root)): digest(p) for p in files},
                  "cases": {}}
        for case in CASES:
            if args.case and case.name not in args.case:
                continue
            rec = measure(case, cli, Path(tmp) / case.name, env)
            report["cases"][case.name] = rec
            print(case.name, rec["status"], rec.get("tooling", {}).get("checks", ""), flush=True)
        args.report.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
        if not args.observe and any(r["status"] != "pass" or r.get("tooling", {}).get("status") == "gap"
                                    for r in report["cases"].values()):
            raise SystemExit(1)


if __name__ == "__main__":
    main()
