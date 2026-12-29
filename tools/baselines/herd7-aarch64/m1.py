"""Offline KOV-1944 differential gate. Only live locked runs can pass."""
import argparse
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time

import run as baseline
from evidence import bindings, envelope, parse_exists
from matrix import HERE, ROOT, digest, read_json, validate


def assess(row, stdout):
    observed = parse_exists(stdout, row["name"], row["predicate"].removeprefix("~"))
    premise = bindings(row["reachable"].split("/\\"))
    witnesses = [s for s in observed["states"] if premise.items() <= s.items()]
    observed["reachable_witnesses"] = witnesses
    if not witnesses:
        return envelope("conflict", "unreachable success/control premise", observed)
    if observed["verdict"] != row["expected"]:
        return envelope("conflict", "expected " + row["expected"], observed)
    return envelope("ok", "matched handwritten model", observed)


def execute(row, lock, executable, libdir, directory):
    # The historical lock case asks ~exists. Run the same body with a positive
    # query so Witnesses and Observation use the same polarity.
    original = ROOT / row["file"]
    text = original.read_text(encoding="utf-8")
    if baseline.sha256_bytes(text.encode("utf-8")) != row["sha256"]:
        raise ValueError("input changed since validation")
    path = directory / (row["name"] + ".litmus")
    path.write_text(text.replace("~exists (", "exists ("), encoding="utf-8", newline="\n")
    expected = "forbidden" if row["expected"] == "Never" else "allowed"
    raw, errors = baseline.classify(executable, lock["model"], libdir, lock, path, expected, None)
    status = raw["status"]
    records = raw["raw"]["records"]
    stdout = "\n".join(r["text"] for r in records if r["stream"] == "stdout") + "\n"
    if status != "ok" and not (status == "parse_error" and raw["outcome"]["observations"]):
        return raw, envelope(status, errors)
    if (raw["model"]["digest_status"] != "verified" or not records
            or any(r["stream"] != "stdout" or r["seq"] != i or r["run_id"] != raw["run_id"]
                   for i, r in enumerate(records))
            or baseline.sha256_bytes(stdout.encode("utf-8")) != raw["raw"]["stdout_sha256"]):
        return raw, envelope("parse_error", "missing, mixed or corrupt capture")
    try:
        return raw, assess(row, stdout)
    except ValueError as error:
        return raw, envelope("parse_error", str(error))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--herd7", default="herd7")
    parser.add_argument("--libdir", type=Path)
    parser.add_argument("--output", type=Path, default=Path("herd7-m1-report.json"))
    args = parser.parse_args()
    start = time.monotonic()
    report = dict(schema="kova.herd7.m1.v1", passed=False, kind="model",
                  hardware={"status": "not-collected"}, cases=[], reviewer=None)
    try:
        data = read_json(HERE / "matrix-v1.json")
        cases = validate(data)
        lock = baseline.load_manifest()
        report.update(matrix=data, matrix_sha256=digest(HERE / "matrix-v1.json"),
                      model=lock["model"], tool=lock["tool"], source=lock["source"])
        executable = shutil.which(args.herd7)
        libdir = baseline.find_model_root(executable, args.libdir)
        if libdir:
            libdir = libdir.resolve()
            os.environ["HERDLIB"] = str(libdir)
        with tempfile.TemporaryDirectory(prefix="herd7-m1-") as directory:
            for row in cases.values():
                raw, evidence = execute(row, lock, executable, libdir, Path(directory))
                report["cases"].append(dict(name=row["name"], raw=raw, evidence=evidence))
                if evidence["model_status"] != "ok":
                    print(row["name"], evidence["detail"], file=sys.stderr)
        report["passed"] = bool(cases) and len(report["cases"]) == len(cases) and all(
            case["evidence"]["model_status"] == "ok" for case in report["cases"])
    except KeyboardInterrupt:
        report["error"] = envelope("cancelled", "interrupted")
    except (ValueError, OSError, KeyError, TypeError, IndexError) as error:
        report["error"] = envelope("infra_error", str(error))
        print(error, file=sys.stderr)
    report["elapsed_seconds"] = round(time.monotonic() - start, 3)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(f"M1 model passed={report['passed']} cases={len(report['cases'])} "
          f"elapsed={report['elapsed_seconds']}s report={args.output}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
