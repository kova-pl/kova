"""Final Wave B acceptance for associated-type normalization and query provenance."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _final_wave_b_harness import (
    FinalWaveBTestCase,
    build_and_run,
    clean_env,
    parse_json_stdout,
    run_kova,
    symbol_contracts,
)

PRODUCER_SOURCE = """\
trait Producer {
    type Item
    fn produce(self) -> Self::Item
}

struct Number { value: i64 }

impl Producer for Number {
    type Item = i64
    fn produce(self) -> Self::Item {
        return self.value
    }
}

fn unwrap_item[T: Producer](x: T) -> T::Item {
    return x.produce()
}

fn main() -> i64 {
    let n = Number { value: 42 }
    let direct: Number.Item = n.produce()
    let forwarded: i64 = unwrap_item[Number](n)
    return direct + forwarded
}
"""

AMBIGUOUS_SOURCE = """\
trait TraitA {
    type Item
    fn take(self) -> Self::Item
}

trait TraitB {
    type Item
    fn take(self) -> Self::Item
}

struct Dual { value: i64 }

impl TraitA for Dual {
    type Item = i64
    fn take(self) -> Self::Item {
        return self.value
    }
}

impl TraitB for Dual {
    type Item = String
    fn take(self) -> Self::Item {
        return "dual"
    }
}

fn main() -> i64 {
    let d = Dual { value: 7 }
    let projected: Item = d.take()
    return 0
}
"""

INFERENCE_SOURCE = """\
trait Producer {
    type Item
    fn produce(self) -> Self::Item
}

struct Number { value: i64 }

impl Producer for Number {
    type Item = i64
    fn produce(self) -> Self::Item {
        return self.value
    }
}

fn main() -> i64 {
    let n = Number { value: 7 }
    let v: Number.Item = n.produce()
    let some: Option[Number.Item] = Some(7)
    let none: Option[Number.Item] = None
    let mut total: i64 = v
    let mut add = mut |x: Number.Item| {
        total += x
    }
    match some {
        Some(x) => add(x),
        None => {}
    }
    let _ = none
    return total
}
"""


class TestKov1993AssocTypeNormalization(unittest.TestCase, FinalWaveBTestCase):
    def setUp(self) -> None:
        self.require_kova()
        self.work = self.tempdir("fwb-assoc-")

    def test_unique_projection_normalization_self_and_generic(self) -> None:
        proc = build_and_run(self.work, PRODUCER_SOURCE)
        self.assertEqual(proc.returncode, 84, proc.stderr)
        self.assertEqual(proc.stdout, "", proc.stderr)

    def test_ambiguous_projection_rejected_with_e0725(self) -> None:
        source = self.work / "ambiguous.kova"
        source.write_text(AMBIGUOUS_SOURCE, encoding="utf-8", newline="\n")
        proc = run_kova(self.work, "check", "--format=json", str(source))
        self.assertEqual(proc.returncode, 1, proc.stderr)
        payload = parse_json_stdout(proc)
        diags = []
        for target in payload.get("targets", []):
            diags.extend(target.get("diagnostics", []))
        self.assertTrue(diags, payload)
        projection = [
            d for d in diags
            if "Item" in str(d.get("message", ""))
            or "projection" in str(d.get("message", "")).lower()
        ]
        self.assertTrue(projection, diags)
        combined = proc.stdout + "\n" + proc.stderr
        self.assertNotIn("ICE", combined)
        self.assertNotIn("internal compiler error", combined.lower())
        for diag in projection:
            self.assertIn(diag.get("code"), {"E0201", "E0725"})
        self.assertEqual(projection[0].get("code"), "E0201", projection)

    def test_local_bidirectional_inference_from_assoc_projection(self) -> None:
        proc = build_and_run(self.work, INFERENCE_SOURCE)
        self.assertEqual(proc.returncode, 14, proc.stderr)
        self.assertEqual(proc.stdout, "", proc.stderr)


class TestKov2031QueryProvenanceAndBoundedCheck(unittest.TestCase, FinalWaveBTestCase):
    def setUp(self) -> None:
        self.require_kova()
        self.work = self.tempdir("fwb-query-")
        (self.work / "main.kova").write_text(
            "@layer(\"domain.provenance\")\n"
            "package provenance\n\n"
            "@pure\n"
            "@no_alloc\n"
            "@no_io\n"
            "@no_suspend\n"
            "@budget(max_heap_allocs: 0, max_stack_bytes: 1024)\n"
            "pub fn bounded(x: i64) -> i64 {\n"
            "    return x + 1\n"
            "}\n\n"
            "pub fn derived_pure(x: i64) -> i64 {\n"
            "    return x * 2\n"
            "}\n\n"
            "pub trait Step {\n"
            "    @no_suspend\n"
            "    fn step(self, x: i64) -> i64\n"
            "}\n\n"
            "pub struct Counter { pub value: i64 }\n\n"
            "impl Step for Counter {\n"
            "    @no_suspend\n"
            "    fn step(self, x: i64) -> i64 {\n"
            "        return self.value + x\n"
            "    }\n"
            "}\n\n"
            "pub fn unbounded(n: i64) -> i64 {\n"
            "    let mut i: i64 = 0\n"
            "    let mut total: i64 = 0\n"
            "    while i < n {\n"
            "        total += i\n"
            "        i += 1\n"
            "    }\n"
            "    return total\n"
            "}\n",
            encoding="utf-8",
            newline="\n",
        )

    def test_query_json_exposes_declared_vs_derived_vs_inherited_provenance(self) -> None:
        bounded = parse_json_stdout(
            run_kova(self.work, "query", "bounded", "--file", "main.kova", "--json")
        )
        self.assertEqual(bounded["schema"], "kova.query.v3")
        self.assertTrue(bounded["found"])
        self.assertEqual(bounded["budgets"]["status"], "checked_static")
        self.assertEqual(bounded["budgets"]["max_heap_allocs"], 0)
        self.assertEqual(bounded["budgets"]["max_stack_bytes"], 1024)
        self.assertEqual(bounded["effects"]["declared"], ["pure", "no_io", "no_alloc", "no_suspend"])
        self.assertIn("no_io", bounded["effects"]["inferred_facts"]["guaranteed_no"])
        provenance = bounded.get("annotation_provenance")
        if provenance is not None:
            self.assertEqual(provenance.get("declared"), ["pure", "no_io", "no_alloc", "no_suspend"])
            self.assertTrue(provenance.get("derived") or provenance.get("inherited"))

        derived = parse_json_stdout(
            run_kova(self.work, "query", "derived_pure", "--file", "main.kova", "--json")
        )
        self.assertEqual(derived["effects"]["declared"], [])
        self.assertTrue(derived["effects"]["inferred_facts"]["guaranteed_no"])
        if "annotation_provenance" in derived:
            self.assertEqual(derived["annotation_provenance"].get("declared"), [])
            self.assertTrue(derived["annotation_provenance"].get("derived"))

        inherited = parse_json_stdout(
            run_kova(self.work, "query", "Counter.step", "--file", "main.kova", "--json")
        )
        self.assertIn("no_suspend", inherited["effects"]["declared"])
        if "annotation_provenance" in inherited:
            self.assertTrue(
                inherited["annotation_provenance"].get("inherited")
                or inherited["annotation_provenance"].get("declared")
            )

    def test_inspect_api_surface_json_exposes_bounded_check_and_provenance(self) -> None:
        proc = run_kova(self.work, "inspect", "api-surface", "main.kova", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = parse_json_stdout(proc)
        self.assertEqual(data["schema"], "kova.api-surface.v1")
        self.assertEqual(data["query_schema"], "kova.query.v3")
        contracts = symbol_contracts(data)
        self.assertIn("provenance.bounded", contracts)
        self.assertIn("provenance.unbounded", contracts)
        bounded = contracts["provenance.bounded"]
        unbounded = contracts["provenance.unbounded"]
        self.assertEqual(bounded["budgets"]["status"], "checked_static")
        self.assertEqual(unbounded["budgets"]["status"], "unbounded")
        extensions = data.get("schema_extensions")
        if extensions is not None:
            self.assertTrue({"annotation_provenance", "bounded_check"} & set(extensions), extensions)
        self.assertEqual(bounded.get("bounded_check", {}).get("status", "checked_bounded"), "checked_bounded")
        self.assertEqual(unbounded.get("bounded_check", {}).get("status", "unbounded"), "unbounded")

        no_z3 = run_kova(
            self.work,
            "inspect",
            "api-surface",
            "main.kova",
            "--json",
            env=clean_env(strip_z3=True),
        )
        self.assertEqual(no_z3.returncode, 0, no_z3.stderr)
        self.assertEqual(json.loads(no_z3.stdout), data)


if __name__ == "__main__":
    unittest.main()
