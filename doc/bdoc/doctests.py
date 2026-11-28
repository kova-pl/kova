"""Extract and verify examples with the existing Keel doctest tools."""

from collections import defaultdict
from hashlib import sha256
import math
from pathlib import Path
import subprocess
import sys

from tools.doc.doctest.extract import extract

from .bundle import decode_json
from .schema import (
    BundleError, diagnostic_key, example_id, example_key, example_owner,
    nullable_string, require,
)
from .sources import point

SUFFIXES = {".keel", ".markdown", ".md"}
RUNNER = Path(__file__).with_name("_doctest_runner.py").resolve()


def extract_examples(sources, files, ranges):
    examples = []
    for path in sorted(files):
        for example in extract(Path(path), sources.text(path)):
            start = example.location
            span = point(path, start.line, start.column)
            if example.lines:
                end = example.lines[-1]
                span["end_line"] = end.location.line
                span["end_col"] = end.location.column + len(end.text.encode("utf-8"))
            examples.append({
                "id": example_id(span),
                "symbol_id": example_owner(span, ranges),
                "source_span": span,
                "code": "\n".join(line.text for line in example.lines),
                "mode": example.options.mode,
                "isolation": example.options.isolation,
                "expected": example.options.expected,
                "error": example.error,
                "result": None,
            })
    return sorted(examples, key=example_key)


def diagnostic_location(sources, item):
    try:
        return sources.span(point(item["file"], item["line"], item["column"]))
    except (ValueError, OSError):
        # Generated and external dependency locations have no checkout-relative span.
        return None


def verify_examples(sources, examples, package_roots, *, compiler, timeout):
    require(type(timeout) in (int, float) and 0 < timeout < math.inf,
            "doctest timeout must be finite and positive")
    if not examples:
        return
    locations = {example_key(example): example for example in examples}
    require(len(locations) == len(examples), "duplicate doctest locations")
    groups = defaultdict(dict)
    for location, example in locations.items():
        groups[package_roots[location[0]]][location] = example
    command = [sys.executable, "-B", str(RUNNER), "--timeout", str(timeout)]
    if compiler is not None:
        command.extend(["--compiler", str(compiler)])

    results = []
    for package_root in sorted(groups, key=lambda root: str(root or "")):
        locations = groups[package_root]
        files = sorted({path for path, _, _ in locations})
        group_command = command.copy()
        if package_root is not None:
            group_command.extend(["--package-root", str(package_root)])
        group_command.extend(str(sources.root / path) for path in files)
        results.extend(verify_group(sources, locations, group_command))
    for example, result in results:
        example["result"] = result


def verify_group(sources, locations, command):
    process = subprocess.run(command, capture_output=True, check=False)
    if process.returncode not in (0, 1):
        raise BundleError("doctest runner failed: " + process.stderr.decode("utf-8", "replace").strip())
    report = decode_json(process.stdout)
    counts = dict(checked=0, passed=0, failed=0, skipped=0)
    try:
        for item in report["examples"]:
            path = sources.normalize(item["file"])
            example = locations.pop((path, item["line"], item["column"]))
            digest = sha256(example["code"].encode("utf-8")).hexdigest()
            require(item["code_sha256"] == digest, f"doctest code changed after extraction: {example['id']}")
            for field in ("mode", "isolation", "expected", "error"):
                require(item[field] == example[field], "doctest report options disagree with extraction")
            diagnostics = []
            for diagnostic in item["diagnostics"]:
                code = diagnostic["code"]
                nullable_string(code, "diagnostic code")
                diagnostics.append({"code": code, "source_span": diagnostic_location(sources, diagnostic)})
            status = item["status"]
            require(status in {"passed", "failed", "skipped"}, "invalid doctest report status")
            counts[status] += 1
            counts["checked"] += status != "skipped"
            yield example, {"status": status, "diagnostics": sorted(diagnostics, key=diagnostic_key)}
        require(not locations and report["summary"] == counts
                and process.returncode == int(counts["failed"] > 0),
                "doctest report did not account for every extracted example")
    except (KeyError, TypeError) as error:
        raise BundleError("doctest report disagrees with extracted examples") from error
