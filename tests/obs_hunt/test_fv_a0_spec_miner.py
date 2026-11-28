from pathlib import Path
import shutil
import subprocess
import unittest

from scripts.obs_hunt.invariant_templates import (
    DynamicInvariantMiner,
    FieldSpec,
    SemanticDim,
    establishment_vc,
    infer_semantic_dim,
)
from scripts.obs_hunt.vc_backends import validate_vc


REPO_ROOT = Path(__file__).resolve().parents[2]
PRELUDE = REPO_ROOT / "std" / "verify" / "keel_prelude.mlw"


def _int_constants(expr):
    if not isinstance(expr, list):
        return []
    if expr and expr[0] == "int":
        return [int(expr[1])]
    return [
        value
        for item in expr[1:]
        for value in _int_constants(item)
    ]


class PreludeSlotMapSpecTests(unittest.TestCase):
    def test_slotmap_retirement_and_frame_spec(self):
        prelude = PRELUDE.read_text(encoding="utf-8")
        self.assertIn("constant u32_max : int = 4294967295", prelude)
        self.assertIn("val slot_bump", prelude)
        bump_spec, remove_spec = prelude.split("val slot_bump", 1)[1].split("val slot_remove", 1)
        live_spec = prelude.split("predicate handle_live", 1)[1].split("val slot_bump", 1)[0]
        self.assertIn("requires { 1 <= (Fmap.find idx m.slots).s_gen <= u32_max }", bump_spec)
        self.assertIn("(Fmap.find h.h_idx m.slots).s_gen = h.h_gen", live_spec)
        self.assertIn("1 <= h.h_gen <= u32_max", live_spec)
        self.assertIn("requires { [@expl:slotmap_handle_live] handle_live m h }", remove_spec)
        self.assertIn(
            "(Fmap.find idx result.slots).s_gen = next_generation "
            "(Fmap.find idx m.slots).s_gen",
            prelude,
        )
        self.assertIn("(if h.h_gen = 4294967295 then 0 else h.h_gen + 1)", prelude)
        self.assertIn(
            "(Fmap.find h.h_idx result.slots).s_gen =\n"
            "               next_generation (Fmap.find h.h_idx m.slots).s_gen",
            prelude,
        )
        self.assertIn("slot_retired result h.h_idx = (h.h_gen = 4294967295)", prelude)
        self.assertIn(
            "slot_retired result h.h_idx =\n"
            "               ((Fmap.find h.h_idx m.slots).s_gen = u32_max)",
            prelude,
        )
        self.assertIn("forall i: int. i <> h.h_idx ->", prelude)
        self.assertIn("Fmap.find i result.slots = Fmap.find i m.slots", prelude)

    @unittest.skipUnless(shutil.which("why3"), "why3 is not available in PATH")
    def test_prelude_typechecks_with_why3(self):
        completed = subprocess.run(
            [shutil.which("why3"), "prove", str(PRELUDE)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(
            completed.returncode,
            0,
            msg=f"why3 rejected keel_prelude.mlw\nstdout:\n{completed.stdout}\nstderr:\n{completed.stderr}",
        )


class InvariantTemplateRegressionTests(unittest.TestCase):
    def test_paid_dimension_is_money_not_opaque_id(self):
        self.assertEqual(infer_semantic_dim("a_paid"), SemanticDim.MONEY_AMOUNT)
        self.assertEqual(infer_semantic_dim("user_id"), SemanticDim.OPAQUE_ID)
        self.assertEqual(infer_semantic_dim("id"), SemanticDim.OPAQUE_ID)
        self.assertEqual(infer_semantic_dim("uid"), SemanticDim.OPAQUE_ID)

    def test_t5_requires_an_acyclic_state_graph(self):
        fields = [
            FieldSpec("state", SemanticDim.STATE_ENUM, "pre_state"),
            FieldSpec("state", SemanticDim.STATE_ENUM, "post_state"),
        ]
        miner = DynamicInvariantMiner(min_support=4)
        acyclic_samples = [
            {"in": {"state": 0}, "out": {"state": 1}},
            {"in": {"state": 1}, "out": {"state": 2}},
            {"in": {"state": 0}, "out": {"state": 2}},
            {"in": {"state": 1}, "out": {"state": 2}},
        ]
        cyclic_samples = [
            {"in": {"state": 0}, "out": {"state": 1}},
            {"in": {"state": 1}, "out": {"state": 0}},
            {"in": {"state": 0}, "out": {"state": 2}},
            {"in": {"state": 1}, "out": {"state": 2}},
        ]

        acyclic = miner.mine_postconditions(fields, acyclic_samples)
        cyclic = miner.mine_postconditions(fields, cyclic_samples)

        t5 = next(invariant for invariant in acyclic if invariant.template_id == "T5_LegalStateDAG")
        self.assertTrue(t5.check_fn({"state": 0}, {"state": 1}))
        self.assertFalse(t5.check_fn({"state": 2}, {"state": 0}))
        self.assertFalse(any(invariant.template_id == "T5_LegalStateDAG" for invariant in cyclic))

    def test_t7_mines_replay_convergence(self):
        fields = [
            FieldSpec("request_id", SemanticDim.OPAQUE_ID, "in"),
            FieldSpec("state", SemanticDim.STATE_ENUM, "pre_state"),
            FieldSpec("state", SemanticDim.STATE_ENUM, "post_state"),
        ]
        samples = [
            {"in": {"request_id": 100, "state": 0}, "out": {"state": 1}},
            {"in": {"request_id": 100, "state": 1}, "out": {"state": 1}},
            {"in": {"request_id": 200, "state": 0}, "out": {"state": 2}},
            {"in": {"request_id": 200, "state": 2}, "out": {"state": 2}},
            {"in": {"request_id": 300, "state": 0}, "out": {"state": 1}},
            {"in": {"request_id": 300, "state": 1}, "out": {"state": 1}},
        ]

        mined = DynamicInvariantMiner(min_support=6).mine_postconditions(fields, samples)

        t7 = next(invariant for invariant in mined if invariant.template_id.startswith("T7"))
        self.assertEqual(t7.keel_expr, "__replay != 0 => res.state == state")
        self.assertEqual(t7.replay_applicability, "matched_key")
        self.assertEqual(t7.replay_key, "request_id")
        fresh = samples[0]
        self.assertFalse(t7.applies_fn(fresh))
        self.assertTrue(t7.check_fn(fresh["in"], fresh["out"]))
        self.assertTrue(t7.check_fn(dict(fresh["in"], __replay=0), fresh["out"]))
        replay = dict(samples[1]["in"], __replay=1)
        self.assertTrue(t7.applies_fn({"in": replay}))
        self.assertTrue(t7.check_fn(replay, samples[1]["out"]))
        self.assertFalse(t7.check_fn(replay, {"state": 2}))
        self.assertNotIn("request_id", t7.keel_expr)

    def test_t7_candidate_only_binds_replay_rows(self):
        fields = [
            FieldSpec("request_id", SemanticDim.OPAQUE_ID, "in"),
            FieldSpec("state", SemanticDim.STATE_ENUM, "pre_state"),
            FieldSpec("state", SemanticDim.STATE_ENUM, "post_state"),
        ]
        samples = [
            {"in": {"request_id": 100, "state": 0}, "out": {"state": 1}},
            {"in": {"request_id": 100, "state": 1}, "out": {"state": 1}},
            {"in": {"request_id": 200, "state": 0}, "out": {"state": 2}},
            {"in": {"request_id": 200, "state": 2}, "out": {"state": 2}},
            {"in": {"request_id": 300, "state": 0}, "out": {"state": 1}},
            {"in": {"request_id": 300, "state": 1}, "out": {"state": 1}},
        ]

        candidates = DynamicInvariantMiner(min_support=6).mine_candidates(
            fields,
            samples,
            build_id="replay-candidate",
            event_ids=["a", "b", "c", "d", "e", "f"],
        )

        t7 = next(
            candidate
            for candidate in candidates
            if candidate["id"].startswith("candidate:idempotent_replay_state")
        )
        self.assertEqual(t7["origin"]["event_ids"], ["b", "d", "f"])
        self.assertEqual(t7["origin"]["replay"]["event_ids"], ["b", "d", "f"])
        self.assertEqual(t7["origin"]["replay"]["applicability"], "matched_key")
        self.assertEqual(t7["origin"]["replay"]["key"], "request_id")
        self.assertEqual(t7["goal"][0], "implies")
        self.assertIn("in.__replay", t7["symbols"])

    def test_t7_explicit_marker_guards_candidate(self):
        fields = [
            FieldSpec("retry_request_id", SemanticDim.OPAQUE_ID, "in"),
            FieldSpec("is_retry", SemanticDim.OPAQUE_ID, "in"),
            FieldSpec("retry_attempt", SemanticDim.QUOTA_COUNT, "in"),
            FieldSpec("replay", SemanticDim.STATE_ENUM, "in"),
            FieldSpec("state", SemanticDim.STATE_ENUM, "pre_state"),
            FieldSpec("state", SemanticDim.STATE_ENUM, "post_state"),
        ]
        samples = [
            {"in": {"replay": 0, "state": 0}, "out": {"state": 1}},
            {"in": {"replay": 1, "state": 1}, "out": {"state": 1}},
            {"in": {"replay": 0, "state": 0}, "out": {"state": 2}},
            {"in": {"replay": 1, "state": 2}, "out": {"state": 2}},
        ]
        for index, sample in enumerate(samples, start=100):
            sample["in"].update(retry_request_id=index, is_retry=1, retry_attempt=1)

        candidates = DynamicInvariantMiner(min_support=4).mine_candidates(
            fields,
            samples,
            build_id="explicit-replay",
            event_ids=["a", "b", "c", "d"],
        )

        t7 = next(
            candidate
            for candidate in candidates
            if candidate["id"].startswith("candidate:idempotent_replay_state")
        )
        self.assertEqual(
            t7["goal"],
            ["implies", ["not", ["eq", ["v", "in.replay"], ["int", "0"]]],
             ["eq", ["v", "out.state"], ["v", "in.state"]]],
        )
        self.assertEqual(t7["origin"]["event_ids"], ["b", "d"])
        self.assertEqual(t7["origin"]["replay"]["applicability"], "explicit_marker")
        self.assertEqual(t7["origin"]["replay"]["key"], "replay")

    def test_t7_boolean_duplicate_marks_replay_unless_opaque(self):
        samples = [
            {"in": {"request_id": 100, "duplicate": False, "state": 0}, "out": {"state": 1}},
            {"in": {"request_id": 100, "duplicate": False, "state": 1}, "out": {"state": 1}},
            {"in": {"request_id": 200, "duplicate": True, "state": 2}, "out": {"state": 2}},
        ]
        for dim, applicability, key, replay_event in (
            (SemanticDim.STATE_ENUM, "explicit_marker", "duplicate", "marked-replay"),
            (SemanticDim.OPAQUE_ID, "matched_key", "request_id", "repeated-key"),
        ):
            with self.subTest(dim=dim):
                fields = [
                    FieldSpec("duplicate", dim, "in"),
                    FieldSpec("request_id", SemanticDim.OPAQUE_ID, "in"),
                    FieldSpec("state", SemanticDim.STATE_ENUM, "pre_state"),
                    FieldSpec("state", SemanticDim.STATE_ENUM, "post_state"),
                ]
                candidates = DynamicInvariantMiner(min_support=3).mine_candidates(
                    fields, samples, build_id="duplicate-marker",
                    event_ids=["first", "repeated-key", "marked-replay"],
                )
                t7 = next(candidate for candidate in candidates
                          if candidate["id"].startswith("candidate:idempotent_replay_state"))
                replay = t7["origin"]["replay"]
                self.assertEqual(replay["applicability"], applicability)
                self.assertEqual(replay["key"], key)
                self.assertEqual(replay["event_ids"], [replay_event])

    def test_t7_program_vc_requires_the_compiler_replay_guard_as_antecedent(self):
        fields = [
            FieldSpec("request_id", SemanticDim.OPAQUE_ID, "in"),
            FieldSpec("state", SemanticDim.STATE_ENUM, "pre_state"),
            FieldSpec("state", SemanticDim.STATE_ENUM, "post_state"),
        ]
        samples = [
            {"in": {"request_id": 100, "state": 0}, "out": {"state": 1}},
            {"in": {"request_id": 100, "state": 1}, "out": {"state": 1}},
            {"in": {"request_id": 200, "state": 0}, "out": {"state": 2}},
            {"in": {"request_id": 200, "state": 2}, "out": {"state": 2}},
            {"in": {"request_id": 300, "state": 0}, "out": {"state": 1}},
            {"in": {"request_id": 300, "state": 1}, "out": {"state": 1}},
        ]
        candidate = next(
            candidate
            for candidate in DynamicInvariantMiner(min_support=6).mine_candidates(
                fields,
                samples,
                build_id="replay-program",
                event_ids=["a", "b", "c", "d", "e", "f"],
            )
            if candidate["id"].startswith("candidate:idempotent_replay_state")
        )
        _, guard, consequence = candidate["goal"]
        replay_path = {"id": "replay_branch", "basis": "path", "ref": "replay:1:true", "expr": guard}
        compiler = {
            "version": 1,
            "id": "replay_program",
            "scope": "program",
            "profile": candidate["profile"],
            "origin": {
                "build_id": candidate["origin"]["build_id"],
                "input_digest": "compiler-digest",
            },
            "symbols": {"in.__replay": "Int", "in.state": "Int", "out.state": "Int"},
            "premises": [replay_path],
            "goal": ["bool", True],
            "bound": None,
        }

        _, (_, marker, zero) = guard
        for path_expr in (guard, ["not", ["eq", zero, marker]]):
            with self.subTest(path_expr=path_expr):
                path = dict(replay_path, expr=path_expr)
                vc = establishment_vc(candidate, dict(compiler, premises=[path]))
                self.assertEqual(vc["goal"], candidate["goal"])
                self.assertEqual(vc["premises"], [path])

        for goal in (consequence, ["implies", ["not", guard], consequence]):
            with self.subTest(goal=goal):
                with self.assertRaisesRegex(ValueError, "replay guard"):
                    establishment_vc(dict(candidate, goal=goal), compiler)

        for premises in ([], [dict(replay_path, expr=["not", guard])],
                         [dict(replay_path, expr=["eq", zero, marker])],
                         [dict(replay_path, basis="semantics")]):
            with self.subTest(premises=premises):
                with self.assertRaisesRegex(ValueError, "compiler path condition"):
                    establishment_vc(candidate, dict(compiler, premises=premises))

    def test_t10_guards_generation_match_by_slot_occupancy(self):
        fields = [
            FieldSpec("handle_gen", SemanticDim.HANDLE_GEN, "in"),
            FieldSpec("slot_gen", SemanticDim.HANDLE_GEN, "in"),
            FieldSpec("slot_occupied", SemanticDim.QUOTA_COUNT, "in"),
        ]
        samples = [
            {"in": {"handle_gen": 7, "slot_gen": 7, "slot_occupied": 1}, "out": {}},
            {"in": {"handle_gen": 8, "slot_gen": 8, "slot_occupied": 1}, "out": {}},
            {"in": {"handle_gen": 6, "slot_gen": 9, "slot_occupied": 0}, "out": {}},
            {"in": {"handle_gen": 9, "slot_gen": 6, "slot_occupied": 0}, "out": {}},
        ]

        mined = DynamicInvariantMiner(min_support=4).mine_postconditions(fields, samples)

        t10 = next(invariant for invariant in mined if invariant.template_id == "T10_HandleGenMatch")
        self.assertIn("slot_occupied", t10.keel_expr)
        self.assertTrue(t10.check_fn(
            {"handle_gen": 1, "slot_gen": 9, "slot_occupied": 0}, {}))
        self.assertFalse(t10.check_fn(
            {"handle_gen": 1, "slot_gen": 9, "slot_occupied": 1}, {}))
        self.assertTrue(t10.check_fn(
            {"handle_gen": 9, "slot_gen": 9, "slot_occupied": 1}, {}))

    def test_t10_boolean_occupancy_establishes_with_program_bool(self):
        fields = [
            FieldSpec("handle_gen", SemanticDim.HANDLE_GEN, "in"),
            FieldSpec("slot_gen", SemanticDim.HANDLE_GEN, "in"),
            FieldSpec("slot_occupied", SemanticDim.QUOTA_COUNT, "in"),
        ]
        samples = [
            {"in": {"handle_gen": 7, "slot_gen": 7, "slot_occupied": True}, "out": {}},
            {"in": {"handle_gen": 8, "slot_gen": 8, "slot_occupied": True}, "out": {}},
            {"in": {"handle_gen": 6, "slot_gen": 9, "slot_occupied": False}, "out": {}},
            {"in": {"handle_gen": 9, "slot_gen": 6, "slot_occupied": False}, "out": {}},
        ]

        monotonic_fields = [fields[0], FieldSpec("slot_gen", SemanticDim.HANDLE_GEN, "out"),
                            FieldSpec("slot_occupied", SemanticDim.QUOTA_COUNT, "out")]
        monotonic_samples = [
            {"in": {"handle_gen": values["handle_gen"]},
             "out": {"slot_gen": values["slot_gen"], "slot_occupied": values["slot_occupied"]}}
            for values in (sample["in"] for sample in samples)
        ]

        for template, specs, rows, section in (
            ("match", fields, samples, "in"),
            ("mono", monotonic_fields, monotonic_samples, "out"),
        ):
            with self.subTest(template=template):
                candidates = DynamicInvariantMiner(min_support=4).mine_candidates(
                    specs, rows, build_id="bool-occupancy", event_ids=["a", "b", "c", "d"],
                )
                t10 = next(
                    candidate for candidate in candidates
                    if candidate["id"].startswith(f"candidate:handle_gen_{template}_")
                )
                occupancy = f"{section}.slot_occupied"
                self.assertEqual(t10["goal"][1], ["eq", ["v", occupancy], ["int", "0"]])
                self.assertTrue({0, 1}.issubset(_int_constants(t10["premises"][0]["expr"])))
                validate_vc(t10)

                compiler = {
                    "version": 1,
                    "id": "slotmap_program",
                    "scope": "program",
                    "profile": "QF_LIA",
                    "origin": {"build_id": "bool-occupancy", "input_digest": "compiler-digest"},
                    "symbols": {"in.handle_gen": "Int", f"{section}.slot_gen": "Int", occupancy: "Bool"},
                    "premises": [],
                    "goal": ["bool", True],
                    "bound": None,
                }
                vc = establishment_vc(t10, compiler)
                self.assertEqual(vc["goal"], ["or", ["not", ["v", occupancy]], t10["goal"][2]])
                self.assertEqual(vc["symbols"], compiler["symbols"])
                validate_vc(vc)


if __name__ == "__main__":
    unittest.main()
