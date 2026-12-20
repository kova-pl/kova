#!/usr/bin/env python3
"""Check the 24 serial suspension fixtures in both compiler modes."""

import argparse
from collections import Counter
import json
from pathlib import Path
import re
import subprocess
import tempfile


CODE = "KOV-PERF-004"
FIXTURE = Path(__file__).with_name("task_par_and_perf004_p0.kova").resolve()


def expectations():
    cases = {}
    current = None
    for line_number, line in enumerate(FIXTURE.read_text().splitlines(), 1):
        if line.startswith("// perf-case: "):
            current = line.removeprefix("// perf-case: ")
            if current in cases:
                raise ValueError(f"Duplicate case {current!r}")
            cases[current] = (line_number, Counter())
        if match := re.search(r"// expect KOV-PERF-004 at (\w+)$", line):
            column = line.index("." + match[1]) + 2
            cases[current][1][line_number, column] += 1
    if len(cases) != 24:
        raise ValueError(f"Expected 24 cases, found {len(cases)}")
    return cases


def diagnostics(compiler, enabled):
    command = [str(compiler), "check", str(FIXTURE), "--format=json"]
    if enabled:
        command.append("--warn-serial-suspend")
    with tempfile.TemporaryDirectory(prefix="kov-perf-004-") as directory:
        report = Path(directory) / "report.json"
        errors = Path(directory) / "stderr.log"
        with report.open("wb") as stdout, errors.open("wb") as stderr:
            result = subprocess.run(command, stdout=stdout, stderr=stderr, check=False)
        if result.returncode:
            logs = errors.read_text() + "\n" + report.read_text()
            raise SystemExit("\n".join(logs.splitlines()[-80:]))
        items = json.loads(report.read_text())["targets"][0]["diagnostics"]

    locations = Counter()
    for item in items:
        if item["code"] != CODE:
            continue
        if item["severity"] != "warning" or "std.task.par" not in item["message"]:
            raise SystemExit(f"Unexpected diagnostic format {item}")
        if Path(item["file"]).name != FIXTURE.name:
            raise SystemExit(f"Unexpected diagnostic file {item}")
        locations[item["line"], item["col"]] += 1
    return locations


def check_mode(cases, actual, enabled):
    mode = "enabled" if enabled else "default"
    entries = list(cases.items())
    for index, (name, (start, expected)) in enumerate(entries):
        stop = entries[index + 1][1][0] if index + 1 < len(entries) else float("inf")
        observed = Counter()
        for location in list(actual):
            if start <= location[0] < stop:
                observed[location] = actual.pop(location)
        if not enabled:
            expected = Counter()
        if observed != expected:
            raise SystemExit(
                f"{mode} mode, {name}: expected {dict(expected)}, got {dict(observed)}"
            )
    if actual:
        raise SystemExit(f"{mode} mode, diagnostics outside any case: {dict(actual)}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    compiler = parser.parse_args().compiler.resolve()
    cases = expectations()
    for enabled in (False, True):
        check_mode(cases, diagnostics(compiler, enabled), enabled)
    hits = sum(expected.total() for _, expected in cases.values())
    print(f"24 cases passed in both modes ({hits} opt-in warnings)")


if __name__ == "__main__":
    main()
