#!/usr/bin/env python3
"""KOV-1909 substitutability and semantic-difference fixtures and tooling."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent / "substitutability-semantic-diff"
TOOL_DIR = ROOT / "tools" / "baselines" / "substitutability-semantic-diff"
TOOL = TOOL_DIR / "classify.py"
MATRIX = HERE / "fixtures" / "matrix.json"
EXE = "kova.exe" if os.name == "nt" else "kova"


def default_bin() -> Path:
    return Path(os.environ.get("KOVA_BIN", ROOT / "build" / EXE)).absolute()


def consume_compiler_arg() -> None:
    """Accept a direct compiler path before later modules derive DEFAULT_BIN."""
    for index, arg in enumerate(sys.argv[1:], start=1):
        if arg.startswith("-"):
            continue
        candidate = Path(arg)
        if candidate.is_file():
            os.environ.setdefault("KOVA_BIN", str(candidate.resolve()))
            sys.argv.pop(index)
            return


sys.path.insert(0, str(TOOL_DIR))
try:
    import classify
finally:
    sys.path.pop(0)


def load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def canonical_text_digest(path: Path) -> str:
    """SHA-256 over canonical UTF-8 text with LF newlines.

    Checked-out fixtures carry CRLF under core.autocrlf=true (GitHub Windows
    runners) while generators write LF. Hashing the canonical text form keeps
    the reproducibility gate meaningful without depending on checkout EOL.
    """
    with path.open("r", encoding="utf-8", newline=None) as handle:
        text = handle.read()
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def write_utf8(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def compiler_env() -> dict[str, str]:
    env = dict(os.environ)
    env["KOVA_SOURCE_ROOT"] = str(ROOT)
    env["KOVA_STD_DIR"] = str(ROOT / "std")
    env["KEEL_STD_DIR"] = str(ROOT / "std")
    env["KOVA_NO_CACHE"] = "1"
    return env


def _shared_build_bin() -> Path | None:
    configured = os.environ.get("KOVA_SHARED_BUILD_DIR")
    if not configured:
        return None
    return Path(configured) / EXE


def _surface_has_current_contract(output: str) -> bool:
    try:
        doc = json.loads(output)
    except json.JSONDecodeError:
        return False
    if doc.get("schema") != "kova.api-surface.v1":
        return False
    symbols = doc.get("symbols")
    return isinstance(symbols, list) and any(
        isinstance(row, dict) and isinstance(row.get("contract"), dict)
        for row in symbols
    )


class SubstitutabilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.matrix = load_json(MATRIX)
        cls.by_id = {case["id"]: case for case in cls.matrix["cases"]}

    def run_tool(self, before: Path, after: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-B", str(TOOL), "--before", str(before), "--after", str(after), *args],
            cwd=str(ROOT),
            env=compiler_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )

    def kova_bin(self) -> Path:
        default = default_bin()
        candidates = [
            default,
            ROOT / "build" / "local-dev" / "stage1-bin" / EXE,
            ROOT / "build" / "self-hosted-bin" / EXE,
            ROOT / "build" / "local-dev" / EXE,
            _shared_build_bin(),
        ]
        for candidate in candidates:
            if candidate is not None and candidate.is_file():
                return candidate
        self.fail(f"KOVA_BIN does not exist and no compiler binary was found: {default}")

    def surface_bin(self) -> Path:
        candidates = []
        for name in ("KOVA_SURFACE_BIN", "KOVA_BIN"):
            value = os.environ.get(name)
            if value:
                candidates.append(Path(value).expanduser().absolute())
        candidates.extend([
            default_bin(),
            ROOT / "build" / "local-dev" / "stage1-bin" / EXE,
            ROOT / "build" / "self-hosted-bin" / EXE,
            ROOT / "build" / "local-dev" / EXE,
            _shared_build_bin(),
        ])
        with tempfile.TemporaryDirectory(prefix="kov1909-surface-cap-") as td:
            root = Path(td)
            write_utf8(root / "lib.kova", "package cap\n\npub fn value() -> i64 { return 1 }\n")
            for candidate in candidates:
                if candidate is None or not candidate.is_file():
                    continue
                res = subprocess.run(
                    [str(candidate), "inspect", "api-surface", str(root / "lib.kova"), "--json"],
                    cwd=str(root),
                    env=compiler_env(),
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                if res.returncode == 0 and _surface_has_current_contract(res.stdout):
                    return candidate
        checked = ", ".join(str(p) for p in candidates if p is not None)
        self.fail(f"no compiler with KOV-1599 api-surface output found; checked: {checked}")

    def report(self, case_id: str) -> dict:
        case = self.by_id[case_id]
        return classify.classify_pair(
            load_json(HERE / "fixtures" / case["before"]),
            load_json(HERE / "fixtures" / case["after"]),
        )

    def test_matrix_shape_and_required_groups(self) -> None:
        self.assertEqual(self.matrix["ticket"], "KOV-1909")
        self.assertEqual(self.matrix["schema_version"], 1)
        cases = self.matrix["cases"]
        self.assertEqual(len(cases), 19)
        ids = [case["id"] for case in cases]
        self.assertEqual(len(ids), len(set(ids)))
        for group in (
            "signature-preconditions",
            "suspension-and-implementation",
            "rfc0059-domain-modeling",
            "kov2027-aspect-vs-explicit",
            "r25-copy-clone",
        ):
            self.assertTrue(any(case["group"] == group for case in cases), group)
        declared = {case["before"] for case in cases} | {case["after"] for case in cases}
        actual = {
            p.name for p in (HERE / "fixtures").glob("*.json")
            if p.name not in ("matrix.json", "snapshot-base.json")
        }
        self.assertEqual(declared, actual)

    def test_generated_artifacts_are_reproducible(self) -> None:
        generator = HERE / "fixtures" / "gen_fixtures.py"
        before_digests = {
            p.name: canonical_text_digest(p)
            for p in (HERE / "fixtures").glob("*.json")
            if p.name != "snapshot-base.json"
        }
        res = subprocess.run(
            [sys.executable, "-B", str(generator)],
            cwd=str(HERE / "fixtures"),
            env=compiler_env(),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        after_digests = {
            p.name: canonical_text_digest(p)
            for p in (HERE / "fixtures").glob("*.json")
            if p.name != "snapshot-base.json"
        }
        self.assertEqual(before_digests, after_digests)

    def test_all_fixture_expectations(self) -> None:
        for case in self.matrix["cases"]:
            with self.subTest(case=case["id"]):
                report = self.report(case["id"])
                expect = case["expect"]
                declarations = report["declarations"]
                self.assertEqual(len(declarations), 1, report)
                result = declarations[0]
                self.assertEqual(result["classification"], expect["classification"], result)
                self.assertEqual(result["symbol"], expect["before_symbol"], result)
                relations = {change["relation"] for change in result["changes"]}
                for relation in expect.get("relations", []):
                    self.assertIn(relation, relations, result)
                joined = "\n".join(result["reasons"])
                for reason in expect.get("reason_contains", []):
                    self.assertIn(reason, joined, result)
                if "perf_hint" in expect:
                    hint_kinds = {hint["kind"] for hint in result["perf_hints"]}
                    self.assertIn(expect["perf_hint"], hint_kinds, result)

    def test_signature_traps_never_use_name_equivalence(self) -> None:
        traces = (
            ("snapshot-borrow-equivalent-return", "precondition"),
            ("query-borrow-to-close", "semantics"),
            ("fail-return-to-drop", "error_path"),
            ("phase-timeout-to-total-deadline", "deadline"),
        )
        for case_id, relation in traces:
            with self.subTest(case=case_id):
                result = self.report(case_id)["declarations"][0]
                self.assertEqual(result["classification"], "breaking")
                self.assertIn(relation, {change["relation"] for change in result["changes"]})

    def test_suspension_error_and_implementation_are_distinct(self) -> None:
        self.assertEqual(self.report("add-suspension")["declarations"][0]["classification"], "breaking")
        self.assertEqual(self.report("widen-error-set")["declarations"][0]["classification"], "breaking")
        implementation = self.report("implementation-only-effect-fact")["declarations"][0]
        self.assertEqual(implementation["classification"], "derived_fact_change")
        self.assertIn("derived_effect_fact", {hint["kind"] for hint in implementation["perf_hints"]})
        self.assertEqual(
            self.report("incomparable-target-abi")["declarations"][0]["classification"],
            "incomparable",
        )

    def test_rfc0059_domain_and_kov2027_aspects(self) -> None:
        self.assertEqual(self.report("rfc0059-tightened-input")["declarations"][0]["classification"], "breaking")
        self.assertEqual(
            self.report("rfc0059-widened-output")["declarations"][0]["classification"],
            "needs_review",
        )
        self.assertEqual(
            self.report("rfc0059-same-layout-distinct-nominal")["declarations"][0]["classification"],
            "breaking",
        )
        for case_id in (
            "kov2027-aspect-execution-order",
            "kov2027-aspect-call-count",
            "kov2027-aspect-error-path",
        ):
            self.assertEqual(self.report(case_id)["declarations"][0]["classification"], "breaking", case_id)
        self.assertEqual(
            self.report("kov2027-derived-versus-promise")["declarations"][0]["classification"],
            "derived_fact_change",
        )

    def test_r25_copy_clone_and_call_sites(self) -> None:
        self.assertEqual(self.report("r25-copy-tightened")["declarations"][0]["classification"], "breaking")
        self.assertEqual(self.report("r25-clone-condition-changed")["declarations"][0]["classification"], "breaking")
        rename = self.report("refused-identity-rename-call-site-recovery")["declarations"][0]
        self.assertEqual(rename["classification"], "incomparable")
        self.assertIn("signature", {change["relation"] for change in rename["changes"]})
        before = load_json(HERE / "fixtures" / self.by_id["refused-identity-rename-call-site-recovery"]["before"])
        self.assertEqual(before["declarations"][0]["call_sites"], ["src/controller.kova:42", "src/wire.kova:17"])

    def test_call_site_recovery_reports_public_capability_changes(self) -> None:
        before = {
            "schema": "kova.substitutability.snapshot.v1",
            "target": {"triple": "x86_64-pc-windows-msvc", "pointer_bits": 64, "abi": "msvc"},
            "declarations": [{
                "symbol": "api.Owner.release",
                "signature": "pub fn release(move self) -> void",
                "ownership": {"kind": "unique", "is_unique": True, "is_copy": False},
                "call_sites": ["src/a.kova:3", "src/b.kova:9"],
                "effects": {"public_guarantees": ["no_suspend"], "inferred_may": []},
            }],
        }
        after = json.loads(json.dumps(before))
        after["declarations"][0]["effects"]["public_guarantees"] = []
        report = classify.classify_pair(before, after)
        result = report["declarations"][0]
        self.assertEqual(result["classification"], "breaking")
        self.assertIn("public_promise", {c["relation"] for c in result["changes"]})
        self.assertEqual(report["call_site_recovery"][0]["call_sites"], ["src/a.kova:3", "src/b.kova:9"])

    def test_renamed_signature_is_one_incomparable_result(self) -> None:
        target = {"triple": "x86_64-pc-windows-msvc", "pointer_bits": 64, "abi": "msvc"}
        old = classify.normalize_snapshot({
            "schema": "kova.substitutability.snapshot.v1",
            "target": target,
            "declarations": [{
                "symbol": "api.old_name",
                "signature": "pub fn old_name(x: i64) -> i64",
                "effects": {"public_guarantees": []},
            }],
        })
        new = classify.normalize_snapshot({
            "schema": "kova.substitutability.snapshot.v1",
            "target": target,
            "declarations": [{
                "symbol": "api.new_name",
                "signature": "pub fn new_name(x: i64) -> i64",
                "effects": {"public_guarantees": []},
            }],
        })
        report = classify.classify_pair(old, new)
        self.assertEqual(len(report["declarations"]), 1, report)
        result = report["declarations"][0]
        self.assertEqual(result["classification"], "incomparable")
        self.assertIn("signature", {c["relation"] for c in result["changes"]})

    def test_cli_json_strict_and_text_modes(self) -> None:
        good = self.by_id["implementation-only-effect-fact"]
        good_json = self.run_tool(HERE / "fixtures" / good["before"], HERE / "fixtures" / good["after"], "--strict")
        self.assertEqual(good_json.returncode, 0, good_json.stdout + good_json.stderr)
        report = json.loads(good_json.stdout)
        self.assertEqual(report["schema"], classify.SCHEMA)
        self.assertTrue(report["ok"])
        bad = self.by_id["snapshot-borrow-equivalent-return"]
        strict = self.run_tool(HERE / "fixtures" / bad["before"], HERE / "fixtures" / bad["after"], "--strict")
        self.assertEqual(strict.returncode, 1)
        self.assertEqual(json.loads(strict.stdout)["declarations"][0]["classification"], "breaking")
        text = self.run_tool(HERE / "fixtures" / bad["before"], HERE / "fixtures" / bad["after"], "--format", "text")
        self.assertEqual(text.returncode, 0, text.stderr)
        self.assertIn("NOT COMPATIBLE", text.stdout)
        self.assertIn("copy to borrow", text.stdout)

    def test_compiler_analysis_snapshot_classifies_suspension_and_abi(self) -> None:
        binary = self.kova_bin()
        with tempfile.TemporaryDirectory(prefix="kov1909-analysis-") as td:
            work = Path(td)
            before_src = work / "before.kova"
            after_src = work / "after.kova"
            write_utf8(
                before_src,
                "package analysis_probe\n\n"
                "@no_suspend\n"
                "pub fn task(x: i64) -> Result[i64, String] {\n"
                "    return Ok(x + 1)\n"
                "}\n\n"
                "fn main() -> i64 { return 0 }\n",
            )
            write_utf8(
                after_src,
                "package analysis_probe\n\n"
                "pub fn task(x: i64) -> Result[i64, String] {\n"
                "    yield()\n"
                "    return Ok(x + 1)\n"
                "}\n\n"
                "fn main() -> i64 { return 0 }\n",
            )
            snaps: list[Path] = []
            for src in (before_src, after_src):
                snapshot = work / (src.stem + ".json")
                check = subprocess.run(
                    [str(binary), "check", str(src), f"--emit-analysis={snapshot}"],
                    cwd=str(work),
                    env=compiler_env(),
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                if check.returncode != 0:
                    self.fail(f"analysis snapshot failed for {src.name}:\n{check.stdout}\n{check.stderr}")
                self.assertTrue(snapshot.is_file(), snapshot)
                snaps.append(snapshot)
            report = classify.classify_pair(load_json(snaps[0]), load_json(snaps[1]))
            self.assertTrue(report["target_identity_preserved"], report)
            result = report["declarations"][0]
            self.assertEqual(result["symbol"], "analysis_probe.task")
            self.assertEqual(result["classification"], "breaking")
            relations = {change["relation"] for change in result["changes"]}
            self.assertIn("public_promise", relations)
            self.assertIn("abi", relations)

    def test_api_surface_snapshot_shape_and_target_identity(self) -> None:
        binary = self.surface_bin()
        with tempfile.TemporaryDirectory(prefix="kov1909-surface-") as td:
            work = Path(td)
            write_utf8(
                work / "mod.kova",
                'Mod {\n    name: "surface_probe",\n    version: "0.1.0",\n}\n',
            )
            write_utf8(
                work / "lib.kova",
                "package surface_probe\n\n"
                "@unique\n"
                "pub struct Snapshot {\n"
                "    pub bytes: i64,\n"
                "}\n\n"
                "pub fn consume(move s: Snapshot) -> i64 {\n"
                "    return s.bytes\n"
                "}\n\n"
                "fn main() -> i64 { return consume(Snapshot { bytes: 1 }) }\n",
            )
            res = subprocess.run(
                [str(binary), "inspect", "api-surface", str(work), "--json"],
                cwd=str(work),
                env=compiler_env(),
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            doc = json.loads(res.stdout)
            self.assertEqual(doc["schema"], "kova.api-surface.v1")
            symbols = {row["symbol"]: row for row in doc["symbols"]}
            self.assertIn("surface_probe.Snapshot", symbols)
            self.assertIn("surface_probe.consume", symbols)
            consume = symbols["surface_probe.consume"]
            self.assertEqual(consume["canonical_symbol"], "surface_probe.consume")
            self.assertEqual(consume["contract"]["ownership"]["params"][0]["mode"], "move")
            normalized = classify.normalize_snapshot(doc)
            self.assertEqual(normalized["schema"], "kova.api-surface.v1")
            self.assertIn("triple", normalized["target"])


if __name__ == "__main__":
    consume_compiler_arg()
    unittest.main()
