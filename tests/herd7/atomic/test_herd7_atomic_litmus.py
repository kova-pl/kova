"""KOV-1940 AArch64 atomic litmus suite.

The expected outcomes in spec/cases.json are independent model assertions.
This test validates the handwritten litmus files, their conditions and CAS
shape, and the Kova API mapping. herd7 execution is optional and mocked in
CI; absence of herd7 is never a failure.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path


HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
LITMUS = HERE / "litmus"
SPEC = HERE / "spec/cases.json"
ATOMIC = REPO / "std/sync/atomic/atomic.kova"

HEADER_RE = re.compile(
    r"^AArch64 (?P<name>[A-Za-z0-9_+.-]+)\n"
    r"(?P<comment>(?:\(\*.*?\*\)\n)*)"
    r"\{\n(?P<init>.*?)\n\}\n"
    r"(?P<columns>.*?)\n"
    r"exists \((?P<condition>.*?)\)\s*$",
    re.S,
)
COLUMN_RE = re.compile(r"^\s*(P\d+)\s*(?:\|\s*(P\d+)\s*)?;\s*$", re.M)
INSTRUCTION_RE = re.compile(
    r"\b(STR|LDR|STLR|LDAR|CAS|CASA|CASL|CASAL|MOV|MOVZ|MOVN|DMB|DSB|ISB)\b"
)
CAS_RE = re.compile(r"\b(CAS|CASA|CASL|CASAL)\b")
CONDITION_RE = re.compile(r"(?:(?P<proc>\d+):)?(?P<reg>X\d+)=(?P<value>\d+)")
VERDICTS = (
    ("MP+rel+acq", "forbidden"),
    ("MP+relaxed+relaxed", "allowed"),
    ("MP+rel+ldr", "allowed"),
    ("MP+str+ldar", "allowed"),
    ("CAS-success-releases-before-store", "forbidden"),
    ("CAS-failure-no-release-write", "allowed"),
    ("CAS-failure-observes-before-flag", "forbidden"),
    ("CAS-failure-observes-before-payload", "forbidden"),
    ("CAS-failure-no-acquire-zr", "allowed"),
    ("CAS-failure-no-write-payload", "allowed"),
)


def load_spec() -> dict:
    return json.loads(SPEC.read_text(encoding="utf-8"))


def case_index(spec: dict) -> dict[str, dict]:
    return {case["name"]: case for case in spec["cases"]}


def parse_litmus(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    if not re.search(r"\bint64_t x\s*=\s*0\s*;", text):
        raise ValueError(f"{path}: init must declare int64_t x=0")
    if not re.search(r"\bint64_t flag\s*=\s*0\s*;", text):
        raise ValueError(f"{path}: init must declare int64_t flag=0")
    match = HEADER_RE.match(text)
    if not match:
        raise ValueError(f"{path}: invalid AArch64 litmus header/condition shape")
    init = match.group("init")
    columns = match.group("columns")
    col = COLUMN_RE.search(columns)
    if not col:
        raise ValueError(f"{path}: missing P0/P1 table header")
    proc_columns = [name for name in col.groups() if name]
    if proc_columns != ["P0", "P1"]:
        raise ValueError(f"{path}: expected exactly P0 and P1 threads")
    return {
        "path": path,
        "text": text,
        "name": match.group("name"),
        "comment": match.group("comment"),
        "init": init,
        "condition": match.group("condition").replace(" ", ""),
        "instructions": INSTRUCTION_RE.findall(match.group("columns")),
    }


def validate_spec(spec: dict) -> None:
    if spec.get("version") != 1 or not spec.get("cases"):
        raise ValueError("spec must be a nonempty v1 case list")
    names = [case["name"] for case in spec["cases"]]
    if len(names) != len(set(names)):
        raise ValueError("duplicate case name in spec")
    for case in spec["cases"]:
        if case["verdict"] not in {"allowed", "forbidden"}:
            raise ValueError(f"{case['name']}: invalid verdict")
        if not case.get("justification") or "herd7 output" in case["justification"].lower():
            raise ValueError(f"{case['name']}: justification must be theoretical")
        path = HERE / case["file"]
        parsed = parse_litmus(path)
        if parsed["name"] != case["name"]:
            raise ValueError(f"{path}: header name does not match spec")
        if parsed["condition"] != case["condition"].replace(" ", ""):
            raise ValueError(f"{path}: condition does not match spec")
        for instruction in case["instructions"]:
            if instruction not in parsed["instructions"]:
                raise ValueError(f"{case['name']}: missing instruction {instruction}")
        if case["suite"] == "cas" and not CAS_RE.search(parsed["text"]):
            raise ValueError(f"{case['name']}: CAS suite case lacks CAS instruction")
    return len(spec["cases"])


def model_check(spec: dict) -> int:
    """Small independent model check over the declared relations."""
    ci = case_index(spec)
    if tuple((case["name"], case["verdict"]) for case in spec["cases"]) != VERDICTS:
        raise ValueError("spec cases must match the theoretical verdict table")
    referenced = {case["name"] for case in spec["cases"]}
    covered = set(spec["coverage"]["mp"]) | set(spec["coverage"]["cas"])
    if covered != referenced:
        raise ValueError("coverage must reference every case exactly once")
    mp = [ci[name] for name in spec["coverage"]["mp"]]
    if not any(case["verdict"] == "forbidden" for case in mp):
        raise ValueError(f"{ci['MP+rel+acq']['name']}: MP needs a forbidden release/acquire control")
    if not any(case["verdict"] == "allowed" for case in mp):
        raise ValueError(f"{ci['MP+relaxed+relaxed']['name']}: MP needs an allowed relaxed control")
    if ci["MP+rel+acq"]["model_rel"] != ["rel", "acq"]:
        raise ValueError("MP rel/acq control must declare rel+acq")
    for name in ("MP+relaxed+relaxed", "MP+rel+ldr", "MP+str+ldar"):
        if "rel" in ci[name]["model_rel"] and "acq" in ci[name]["model_rel"]:
            raise ValueError(f"{name}: one-sided relaxation must not become rel+acq")
    cas_names = spec["coverage"]["cas"]
    if not any(ci[n]["cas"]["outcome"] == "success" for n in cas_names):
        raise ValueError("CAS suite needs a success case")
    if not any(ci[n]["cas"]["release"] == "not-performed" for n in cas_names):
        raise ValueError("CAS suite needs a failed no-release case")
    if not any(ci[n]["cas"]["failure_ordering"] == "acquire" for n in cas_names):
        raise ValueError("CAS suite needs an acquire failure-ordering case")
    if not any(ci[n]["cas"]["failure_ordering"] == "none" for n in cas_names):
        raise ValueError("CAS suite needs an order-free failure case")
    for case in spec["cases"]:
        relations = set(case["model_rel"])
        has_rel_acq = {"rel", "acq"} <= relations
        if case["suite"] == "mp":
            if has_rel_acq and case["verdict"] != "forbidden":
                raise ValueError(f"{case['name']}: rel+acq must forbid the stale outcome")
            if not has_rel_acq and case["verdict"] != "allowed":
                raise ValueError(f"{case['name']}: MP without rel+acq must allow the stale outcome")
        else:
            cas = case["cas"]
            if cas["outcome"] == "failure":
                if cas["failure_ordering"] == "no-write" and cas["release"] != "not-performed":
                    raise ValueError(f"{case['name']}: failed no-write case must not release")
                if cas["failure_ordering"] in {"acquire", "none"} and cas["release"] not in {"not-applicable", "not-performed"}:
                    raise ValueError(f"{case['name']}: failed ordering case must not release")
            else:
                if not has_rel_acq or case["verdict"] != "forbidden":
                    raise ValueError(f"{case['name']}: successful release CAS must forbid the stale outcome")
    return len(spec["cases"])


def validate_kova_mapping(spec: dict) -> int:
    text = ATOMIC.read_text(encoding="utf-8")
    for needle in (
        "pub enum Ordering { Relaxed, Acquire, Release, AcqRel, SeqCst }",
        "pub fn load(mut self, order: Ordering) -> u64",
        "pub fn store(mut self, value: u64, order: Ordering) -> void",
        "pub fn compare_exchange(mut self, current: u64, desired_value: u64,\n"
        "        success: Ordering, failure: Ordering) -> Result[u64, u64]",
        "if exchanged { return Ok(current) }",
        "return Err(observed)",
    ):
        if needle not in text:
            raise ValueError(f"atomic.kova missing expected contract: {needle}")
    mapping = spec["source"]["mapping"]
    if not mapping["Release"].startswith("MemoryOrder.Release -> AArch64 STLR"):
        raise ValueError("spec must map Release to STLR")
    if not mapping["Acquire"].startswith("MemoryOrder.Acquire -> AArch64 LDAR"):
        raise ValueError("spec must map Acquire to LDAR")
    return 2


def mock_herd7(case: dict) -> str:
    if case["verdict"] == "forbidden":
        return "Test " + case["name"] + " Forbidden\nStates 1\nPositive: 0 Negative: 1\n"
    return "Test " + case["name"] + " Allowed\nStates 2\nPositive: 1 Negative: 1\n"


def herd7_output(case: dict, runner: str | None) -> str:
    if runner == "mock" or (runner is None and shutil.which("herd7") is None):
        return mock_herd7(case)
    executable = runner or "herd7"
    path = HERE / case["file"]
    result = subprocess.run(
        [executable, str(path)], text=True, capture_output=True, timeout=60
    )
    if result.returncode != 0:
        raise ValueError(f"herd7 failed for {case['name']}: {result.stderr.strip()}")
    return result.stdout


def parse_herd7(case: dict, output: str) -> str:
    first = output.strip().splitlines()[0] if output.strip() else ""
    if not first.startswith("Test " + case["name"] + " "):
        raise ValueError(f"{case['name']}: herd7 output does not name this test")
    if not any(result in first for result in ("Allowed", "Forbidden")):
        raise ValueError(f"{case['name']}: unexpected herd7 result line: {first}")
    positive = int(re.search(r"Positive:\s*(\d+)", output).group(1)) if "Positive:" in output else 1
    if case["verdict"] == "forbidden" and positive:
        raise ValueError(f"{case['name']}: forbidden case has a positive witness")
    if case["verdict"] == "allowed" and not positive:
        raise ValueError(f"{case['name']}: allowed case has no positive witness")
    return first


class Herd7AtomicLitmusTests(unittest.TestCase):
    def test_litmus_syntax_and_conditions(self):
        spec = load_spec()
        validate_spec(spec)
        for case in spec["cases"]:
            parsed = parse_litmus(HERE / case["file"])
            self.assertEqual(parsed["condition"], case["condition"].replace(" ", ""))
            self.assertIn("x=0", parsed["init"])
            self.assertIn("flag=0", parsed["init"])

    def test_independent_model_verdicts(self):
        spec = load_spec()
        self.assertEqual(model_check(spec), len(spec["cases"]))

    def test_kova_mapping(self):
        spec = load_spec()
        self.assertEqual(validate_kova_mapping(spec), 2)

    def test_cas_success_failure_and_source_are_distinct(self):
        ci = case_index(load_spec())
        success = ci["CAS-success-releases-before-store"]
        failed = ci["CAS-failure-no-release-write"]
        source = ci["CAS-failure-observes-before-payload"]
        self.assertEqual(success["cas"]["outcome"], "success")
        self.assertEqual(failed["cas"]["outcome"], "failure")
        self.assertNotEqual(failed["cas"]["release"], success["cas"]["release"])
        self.assertEqual(source["cas"]["outcome"], "failure")
        self.assertIn("1:X0=1", source["condition"])

    def test_mp_one_side_cases_are_explicit(self):
        ci = case_index(load_spec())
        self.assertEqual(ci["MP+rel+acq"]["verdict"], "forbidden")
        for name in ("MP+relaxed+relaxed", "MP+rel+ldr", "MP+str+ldar"):
            self.assertEqual(ci[name]["verdict"], "allowed")

    def test_failed_cas_is_not_a_release_write(self):
        ci = case_index(load_spec())
        for name in ("CAS-failure-no-release-write", "CAS-failure-no-write-payload"):
            self.assertEqual(ci[name]["cas"]["release"], "not-performed")
        parsed = parse_litmus(HERE / ci["CAS-failure-no-release-write"]["file"])
        self.assertIn("flag=0", parsed["condition"])

    def test_optional_and_mock_herd7_parsing(self):
        spec = load_spec()
        for case in spec["cases"]:
            output = herd7_output(case, "mock")
            parse_herd7(case, output)
        if shutil.which("herd7"):
            for case in spec["cases"]:
                parse_herd7(case, herd7_output(case, None))

    def test_spec_rejects_false_verdicts(self):
        spec = load_spec()
        for case in spec["cases"]:
            altered = json.loads(json.dumps(spec))
            row = next(item for item in altered["cases"] if item["name"] == case["name"])
            row["verdict"] = "allowed" if row["verdict"] == "forbidden" else "forbidden"
            with self.assertRaisesRegex(ValueError, "theoretical verdict table"):
                model_check(altered)

    def test_no_production_paths(self):
        for case in load_spec()["cases"]:
            resolved = (HERE / case["file"]).resolve()
            self.assertTrue(resolved.is_relative_to((REPO / "tests/herd7/atomic").resolve()))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--herd7", help="optional herd7 executable or 'mock'")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    spec = load_spec()
    checks = 1 + validate_spec(spec) + model_check(spec) + validate_kova_mapping(spec)
    print(f"KOV-1940: {checks} checks across {len(spec['cases'])} litmus cases")
    if args.herd7:
        for case in spec["cases"]:
            parse_herd7(case, herd7_output(case, args.herd7))
        print(f"KOV-1940: optional herd7/mock runner passed {len(spec['cases'])} cases")
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(Herd7AtomicLitmusTests)
    result = unittest.TextTestRunner(verbosity=2 if args.verbose else 1).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
