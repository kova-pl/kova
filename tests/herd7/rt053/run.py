"""Validate the RT053 projections and run herd7 on each model and control."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

HERE = Path(__file__).resolve().parent


def herd_binary():
    candidates = [shutil.which("herd7"), "/opt/homebrew/bin/herd7",
                  *Path.home().glob(".opam/*/bin/herd7")]
    return next((p for p in candidates if p and os.access(p, os.X_OK)), None)


def projections():
    rows = json.loads((HERE / "manifest.json").read_text())
    indexed = {r["file"]: r for r in rows}
    if len(rows) != len(indexed) or set(indexed) != {p.name for p in HERE.glob("*.litmus")}:
        raise ValueError("duplicate or missing manifest entry")
    if {r["slice"] for r in rows} != {f"s{i}" for i in range(1, 9)}:
        raise ValueError("missing slice (S0 has ABI tests only)")
    for name, row in indexed.items():
        source = (HERE / name).read_text()
        # Ask for the forbidden witness even in files written as ~exists.
        source = re.sub(r"^~exists", "exists", source, flags=re.M)
        if (source.split()[0] != row["architecture"] or name.split("_")[0] != row["slice"]
                or not source.rstrip().endswith("exists " + row["forbidden"])):
            raise ValueError(f"{name} does not match manifest")
        control = row["positive_control"]
        if row["expected"] != ("Sometimes" if name.endswith("_weak.litmus") else "Never"):
            raise ValueError(f"unexpected classification for {name}")
        yield name, source, row["expected"]
        if row["expected"] == "Sometimes":
            continue
        if "file" in control:
            other = indexed[control["file"]]
            if other["expected"] != "Sometimes" or other["forbidden"] != row["forbidden"]:
                raise ValueError(f"invalid control for {name}")
            continue
        weak = source
        for old, new in control["replace"].items():
            if old not in weak:
                raise ValueError(f"stale control for {name}")
            weak = weak.replace(old, new)
        if weak == source:
            raise ValueError(f"missing control for {name}")
        yield name.replace(".litmus", "_weak.litmus"), weak, "Sometimes"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--all", action="store_true", help="run the entire suite (default)")
    parser.add_argument("--require-positive-controls", action="store_true",
                        help="always enabled, including for local runs")
    parser.add_argument("--require-herd7", action="store_true")
    args = parser.parse_args()
    cases = list(projections())
    print(f"Validated {len(cases)} projections including positive controls")
    herd = herd_binary()
    if not herd:
        print("Herd7 unavailable. No observations verified.")
        return 1 if args.require_herd7 else 77
    with tempfile.TemporaryDirectory() as tmp:
        for name, source, expected in cases:
            path = Path(tmp) / name
            path.write_text(source)
            proc = subprocess.run([herd, path], capture_output=True, text=True, timeout=240)
            observed = re.findall(r"^Observation\s+(\S+)\s+(\w+)", proc.stdout, re.M)
            if proc.returncode or observed != [(source.split()[1], expected)]:
                print(name, "expected", expected, proc.stdout, proc.stderr)
                return 1
            print(name, expected)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
