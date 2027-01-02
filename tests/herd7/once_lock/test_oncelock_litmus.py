"""Validate the KOV-1939 OnceLock AArch64 proxy litmus files.

The structural checks are model-only. A herd7 binary is optional and is never
required by the CTest suite; the mock-output path exercises verdict parsing.
"""

import argparse
import copy
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
SOURCE = REPO / "std" / "sync" / "once_lock.kova"
MANIFEST = HERE / "manifest.json"


def load_manifest():
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


def source_lines():
    return SOURCE.read_text(encoding="utf-8").splitlines()


def parse_litmus(path):
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    lines = text.splitlines()
    if not lines or not lines[0].startswith("AArch64 "):
        raise ValueError("%s: expected AArch64 header" % path)
    init_start = lines.index("{") + 1
    init_end = lines.index("}", init_start)
    block = "\n".join(lines[init_start:init_end])
    init = {
        key: int(value)
        for key, value in re.findall(r"int\s+(state|payload)\s*=\s*(\d+)", block)
    }
    bindings = []
    for line in lines[init_start:init_end]:
        bindings.extend(
            part.strip() for part in line.split(";")
            if re.match(r"^[01]:X[12]=(state|payload)$", part.strip())
        )
    header = next(
        i for i, line in enumerate(lines) if "P0" in line and "P1" in line
    )
    exists_index = next(
        i for i, line in enumerate(lines[header + 1:], header + 1)
        if line.startswith("exists")
    )
    table = lines[header + 1:exists_index]
    cells = [
        [cell.removesuffix(";").strip() for cell in line.split("|")]
        for line in table
    ]
    if not cells or any(len(cell) != 2 for cell in cells):
        raise ValueError("%s: expected a two-column P0|P1 table" % path)
    exists = "\n".join(lines[exists_index:]).strip()
    match = re.match(r"exists\s*\((.*)\)$", exists, re.S)
    if not match:
        raise ValueError("%s: expected an exists condition" % path)
    return {
        "name": path.stem,
        "init": init,
        "bindings": bindings,
        "cells": [(left, right) for left, right in cells],
        "p0": [left for left, _ in cells if left],
        "p1": [right for _, right in cells if right],
        "exists": match.group(1),
    }


def instructions(lines):
    return [line.strip().split()[0] for line in lines]


def assert_structural(test, case, parsed):
    test.assertEqual(parsed["init"], {"state": 0, "payload": 0})
    test.assertEqual(
        parsed["bindings"],
        ["0:X1=state", "0:X2=payload", "1:X1=state", "1:X2=payload"],
    )
    test.assertEqual(instructions(parsed["p0"]), case["p0_ops"])
    test.assertEqual(instructions(parsed["p1"]), case["p1_ops"])
    test.assertEqual(parsed["exists"], "1:X0=2 /\\ 1:X1=0")
    test.assertEqual(instructions(parsed["p0"])[-1], case["state_store"])
    test.assertEqual(instructions(parsed["p1"])[0], case["state_load"])
    test.assertIn("W0,#98", parsed["p0"][0])
    test.assertIn("[X2]", parsed["p0"][1])
    test.assertIn("[X1]", parsed["p0"][3])
    test.assertIn("[X2]", parsed["p1"][1])
    if case["expect"] == "Forbid":
        test.assertEqual(instructions(parsed["p0"])[-1], "STLR")
        test.assertEqual(instructions(parsed["p1"])[0], "LDAR")
    else:
        test.assertNotEqual(
            instructions(parsed["p0"])[-1] == "STLR"
            and instructions(parsed["p1"])[0] == "LDAR",
            True,
        )


def invariant_cases():
    return [
        {
            "name": "both_relaxed",
            "file": "both_relaxed.litmus",
            "expect": "Allow",
            "p0_ops": ["MOV", "STR", "MOV", "STR"],
            "p1_ops": ["LDR", "LDR"],
            "state_store": "STR",
            "state_load": "LDR",
        },
        {
            "name": "unmatched_release",
            "file": "unmatched_release.litmus",
            "expect": "Allow",
            "p0_ops": ["MOV", "STR", "MOV", "STLR"],
            "p1_ops": ["LDR", "LDR"],
            "state_store": "STLR",
            "state_load": "LDR",
        },
        {
            "name": "matched_release_acquire",
            "file": "matched_release_acquire.litmus",
            "expect": "Forbid",
            "p0_ops": ["MOV", "STR", "MOV", "STLR"],
            "p1_ops": ["LDAR", "LDR"],
            "state_store": "STLR",
            "state_load": "LDAR",
        },
    ]


def parse_herd7(stdout):
    observation = re.search(r"^Observation \S+ (Never|Sometimes|Always) ", stdout, re.M)
    if observation:
        return "Forbid" if observation.group(1) == "Never" else "Allow"
    verdict = re.search(
        r"(?:Test|Observation)\s+[^\n]*?(Allow|Forbid|Never|Sometimes|Always)",
        stdout,
        re.I,
    )
    if verdict:
        return verdict.group(1).capitalize()
    raise ValueError("herd7 output has no parseable verdict")


def abstract_outcomes(store_order, load_order):
    """Independent spec: only a matched release/acquire pair forbids stale."""
    if store_order not in {"relaxed", "release"} or load_order not in {"relaxed", "acquire"}:
        raise ValueError("unknown ordering")
    synchronized = store_order == "release" and load_order == "acquire"
    return "Forbid" if synchronized else "Allow"


class OnceLockLitmusTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.manifest = load_manifest()
        cls.source = source_lines()
        cls.cases = invariant_cases()

    def test_manifest_maps_exact_source_symbols(self):
        self.assertEqual(self.manifest["basis"]["commit"], "cb700b519")
        mapped = self.manifest["sourceMap"]
        def check(section, field, text):
            self.assertIn(text, self.source[mapped[section][field] - 1])

        check("publish", "line", "fn publish")
        check("publish", "payloadWriteLine", "*storage = move value")
        check("publish", "stateStoreLine", "atomic_store_i64(unsafe { self.word() }, INIT, .Release)")
        self.assertLess(mapped["publish"]["payloadWriteLine"], mapped["publish"]["stateStoreLine"])
        check("is_initialized", "line", "fn is_initialized")
        check("is_initialized", "loadLine", "atomic_load_i64(self.word(), .Acquire) } == INIT")
        check("is_initialized", "pubWrapperLine", "pub fn is_initialized")
        check("readPath", "line", "fn with_get")
        check("readPath", "initializedGuardLine", "if !self.is_initialized() { return None }")
        check("readPath", "payloadReadLine", "f(*storage)")
        check("readPath", "acquiredPathLine", "f(*storage)")
        self.assertLess(mapped["readPath"]["initializedGuardLine"], mapped["readPath"]["payloadReadLine"])
        claim = mapped["related"]["claim"]
        self.assertIn("atomic_load_i64(word, .Acquire)", self.source[claim["stateLoadLine"] - 1])

    def test_manifest_specs_version_and_unchecked_scope(self):
        self.assertIn("slotReuse", self.manifest["uncovered"])
        self.assertIn("dropDestruction", self.manifest["uncovered"])
        self.assertIn("dataRaces", self.manifest["uncovered"])
        self.assertIn("machineCode", self.manifest["uncovered"])
        self.assertIn("hardware", self.manifest["uncovered"])
        self.assertEqual(len(self.cases), len(self.manifest["variants"]))

    def test_litmus_structure_and_observation_shape(self):
        for case in self.cases:
            with self.subTest(case=case["name"]):
                path = HERE / case["file"]
                parsed = parse_litmus(path)
                self.assertIn("exists", path.read_text(encoding="utf-8"))
                assert_structural(self, case, parsed)

    def test_independent_expected_outcomes(self):
        reasons = {
            "both_relaxed": "With relaxed publish and relaxed observation there is no release-acquire edge from the INIT store to the payload read.",
            "unmatched_release": "A release store is ineffective without an acquire load on the observing side.",
            "matched_release_acquire": "Release INIT followed by Acquire INIT orders the earlier payload store before the later payload load.",
        }
        for case, variant in zip(self.cases, self.manifest["variants"]):
            with self.subTest(case=case["name"]):
                self.assertEqual(case["file"], variant["file"])
                self.assertEqual(case["expect"], variant["expect"])
                self.assertEqual(case["expect"], {
                    "both_relaxed": "Allow",
                    "unmatched_release": "Allow",
                    "matched_release_acquire": "Forbid",
                }[case["name"]])
                assert_structural(self, case, parse_litmus(HERE / case["file"]))
                self.assertEqual(variant["reason"], reasons[case["name"]])

    def test_payload_is_written_before_state_publication(self):
        for case in self.cases:
            with self.subTest(case=case["name"]):
                parsed = parse_litmus(HERE / case["file"])
                self.assertIn("1:X0=2", parsed["exists"])
                self.assertIn("1:X1=0", parsed["exists"])
                self.assertEqual(parsed["cells"][0][0], "MOV W0,#98")
                self.assertEqual(parsed["cells"][1][1], "LDR W1,[X2]")

    def test_independent_model_of_ordering(self):
        for case in self.cases:
            with self.subTest(case=case["name"]):
                if case["name"] == "matched_release_acquire":
                    self.assertEqual(abstract_outcomes("release", "acquire"), "Forbid")
                elif case["name"] == "unmatched_release":
                    self.assertEqual(abstract_outcomes("release", "relaxed"), "Allow")
                else:
                    self.assertEqual(abstract_outcomes("relaxed", "relaxed"), "Allow")

    def test_rejects_altered_litmus_and_expectations(self):
        for case in self.cases:
            with self.subTest(case=case["name"]):
                path = HERE / case["file"]
                original = path.read_text(encoding="utf-8")
                with tempfile.TemporaryDirectory() as td:
                    altered = Path(td) / path.name
                    altered.write_text(
                        original.replace("1:X1=0", "1:X1=99"),
                        encoding="utf-8",
                    )
                    with self.assertRaises(AssertionError):
                        assert_structural(self, case, parse_litmus(altered))
        altered = load_manifest()
        altered["variants"][2]["expect"] = "Allow"
        with self.assertRaisesRegex(AssertionError, "expected Forbid"):
            check_manifest_variants(altered)
        with self.assertRaisesRegex(ValueError, "no parseable verdict"):
            parse_herd7("Test x: Maybe\n")

    def test_mock_herd7_parsing_and_expectation_rejection(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            for case in self.cases:
                (out / (case["name"] + ".txt")).write_text(
                    "Test %s: %s\n" % (case["name"], case["expect"]),
                    encoding="utf-8",
                )
            self.assertEqual(run_herd7_mock(out), len(self.cases))
            altered = load_manifest()
            altered["variants"][0]["expect"] = "Forbid"
            with self.assertRaisesRegex(AssertionError, "expected Allow"):
                check_manifest_variants(altered)
            self.assertEqual(parse_herd7("Test x: Allow\n"), "Allow")


def check_manifest_variants(manifest):
    expectations = {case["name"]: case["expect"] for case in invariant_cases()}
    for variant in manifest["variants"]:
        if variant["expect"] != expectations[variant["name"]]:
            raise AssertionError(
                "%s: expected %s"
                % (variant["name"], expectations[variant["name"]])
            )


def run_herd7_mock(out_dir):
    matched = 0
    for case in invariant_cases():
        output = (out_dir / (case["name"] + ".txt")).read_text(encoding="utf-8")
        if parse_herd7(output) != case["expect"]:
            raise AssertionError("%s: unexpected verdict" % case["name"])
        matched += 1
    return matched


def run_herd7_live(executable):
    if not shutil.which(executable):
        raise unittest.SkipTest("herd7 is not installed")
    for case in invariant_cases():
        with tempfile.TemporaryDirectory() as td:
            result = subprocess.run(
                [executable, str(HERE / case["file"])],
                capture_output=True,
                text=True,
                cwd=td, encoding="utf-8",
            )
        if result.returncode != 0:
            raise AssertionError("%s failed: %s" % (case["name"], result.stderr.strip()))
        if parse_herd7(result.stdout) != case["expect"]:
            raise AssertionError(
                "%s expected %s, got:\n%s"
                % (case["name"], case["expect"], result.stdout)
            )
    return len(invariant_cases())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--herd7")
    args, unittest_args = parser.parse_known_args()
    if args.herd7:
        count = run_herd7_live(args.herd7)
        print("KOV-1939: %d herd7 models matched" % count)
    unittest.main(argv=[sys.argv[0]] + unittest_args)


if __name__ == "__main__":
    main()
