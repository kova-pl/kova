"""Assert registration and successful execution of the Windows mTLS test."""

import argparse
import json
from pathlib import Path
import subprocess
import sys
import xml.etree.ElementTree as ET


NAME = "kova_obsd_windows_mtls_gate"
COMPLETION = "obsd_mtls_tests: authenticated control and rejection checks passed"
RUNNER = (Path(__file__).resolve().parents[1] / "dwu/054/run_tests.py").resolve()


def check_inventory(tests, require_windows=False):
    matches = [test for test in tests if test["name"] == NAME]
    if len(matches) != 1:
        raise ValueError(f"expected exactly one {NAME}, found {len(matches)}")
    test = matches[0]
    properties = {p["name"]: p["value"] for p in test.get("properties", [])}
    if properties.get("DISABLED"):
        raise ValueError(f"{NAME} is disabled")
    command = test.get("command", [])
    if (len(command) < 5 or command[1] != "-B" or
            Path(command[2]).resolve() != RUNNER):
        raise ValueError(f"{NAME} does not invoke the native mTLS suite runner")
    if require_windows and "--require-windows" not in command[5:]:
        raise ValueError(f"{NAME} lacks the native Windows requirement")


def check_report(path, require_windows=False):
    cases = ET.parse(path).getroot().findall("testcase")
    if len(cases) != 1 or cases[0].get("name") != NAME:
        raise ValueError("CTest did not execute exactly one obsd_mtls_tests case")
    case = cases[0]
    if (case.get("status") not in (None, "run") or
            any(case.find(tag) is not None for tag in ("skipped", "failure", "error"))):
        raise ValueError(f"{NAME} was skipped or failed")
    output = case.findtext("system-out", "")
    marker = COMPLETION + (" (Windows)" if require_windows else "")
    if marker not in output:
        raise ValueError(f"{NAME} did not report completed control and rejection checks")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build-dir", type=Path, required=True)
    parser.add_argument("--ctest", default="ctest")
    parser.add_argument("--config", default="Release")
    parser.add_argument("--require-windows", action="store_true")
    args = parser.parse_args()
    if args.require_windows and sys.platform != "win32":
        parser.error("Windows acceptance requires native Windows execution")
    try:
        base = [args.ctest, "--test-dir", str(args.build_dir.resolve()), "-C", args.config,
                "--no-tests=error", "-R", f"^{NAME}$"]
        listing = subprocess.run(base + ["--show-only=json-v1"], check=True,
                                 capture_output=True, text=True, timeout=30)
        check_inventory(json.loads(listing.stdout)["tests"], args.require_windows)
        report = args.build_dir.resolve() / "obsd_mtls.junit.xml"
        report.unlink(missing_ok=True)
        result = subprocess.run(base + ["--output-on-failure", "--output-junit", str(report)],
                                timeout=150)
        if result.returncode:
            raise ValueError(f"CTest failed with exit code {result.returncode}")
        check_report(report, args.require_windows)
    except (ValueError, KeyError, OSError, ET.ParseError, subprocess.SubprocessError) as error:
        print(f"obsd Windows gate: {error}", file=sys.stderr)
        return 1
    print("obsd Windows gate: 1 executed mTLS test, 0 failures, 0 skipped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
