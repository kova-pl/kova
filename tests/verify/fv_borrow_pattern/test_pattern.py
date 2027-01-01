"""Proofs for first-match, coverage and usefulness independent of the frontend."""

import unittest

if __package__:
    from .pattern import (BOOL, I64, U8, Arm, Domain, Range, TreeMismatch,
                              analyze, option, product, replay, result)
else:
    from pattern import (BOOL, I64, U8, Arm, Domain, Range, TreeMismatch,
                              analyze, option, product, replay, result)


class PatternProofs(unittest.TestCase):
    def test_payload_witness_and_union_shadowing(self):
        event = Domain("Event", {"Quit": (), "Data": (BOOL,), "Pair": (BOOL, BOOL)})
        ty = option(result(product(BOOL, U8), event))
        arms = [
            Arm(("None",)),
            Arm(("Some", ("Ok", ("", True, "_")))),
            Arm(("Some", ("Ok", ("", False, "_")))),
            Arm(("Some", ("Ok", "_"))),
            Arm(("Some", ("Err", ("Quit",)))),
            Arm(("Some", ("Err", ("Data", "_")))),
            Arm(("Some", ("Err", ("Pair", False, "_")))),
            Arm(("Some", ("Err", ("Pair", True, True)))),
        ]
        report = analyze(ty, arms)
        self.assertEqual(report.missing.value, ("Some", ("Err", ("Pair", True, False))))
        self.assertEqual(report.unreachable, (3,))
        complete = analyze(ty, [*arms, Arm(report.missing.value), Arm("_")])
        self.assertIsNone(complete.missing)
        self.assertEqual(complete.unreachable, (3, 9))

    def test_guards_can_fail_independently(self):
        arms = [Arm(True, True), Arm("_", True), Arm(False), Arm(False, True)]
        report = analyze(BOOL, arms)
        self.assertEqual(report.unreachable, (3,))
        self.assertIs(report.missing.value, True)
        self.assertEqual(report.missing.guards[:2], (False, False))
        self.assertTrue(report.selected[0].guards[0])
        self.assertTrue(report.selected[1].guards[1])
        fallback = analyze(BOOL, arms + [Arm(True)])
        self.assertIsNone(fallback.missing)
        self.assertEqual(fallback.unreachable, (3,))
        self.assertEqual(fallback.selected[4].guards[:2], (False, False))

    def test_intervals_at_machine_limits(self):
        for ty in (I64, U8):
            lo, hi = ty.bounds
            with self.subTest(ty=ty):
                arms = [Arm(Range(lo, hi)), Arm(Range(lo, lo, True)), Arm(Range(hi, hi))]
                report = analyze(ty, arms)
                self.assertEqual(report.missing.value, hi)
                self.assertEqual(report.unreachable, (1, 2))
                complete = analyze(ty, arms + [Arm(hi), Arm(Range(lo, hi, True))])
                self.assertIsNone(complete.missing)
                self.assertEqual(complete.unreachable, (1, 2, 4))

    def test_range_overlap_in_tuple(self):
        ty = product(U8, BOOL)
        arms = [
            Arm(("", Range(0, 128), "_")),
            Arm(("", Range(64, 255, True), False)),
            Arm(("", Range(100, 240), False)),
            Arm(("", Range(129, 255, True), True)),
            Arm(("", 128, True), guarded=True),
        ]
        report = analyze(ty, arms)
        self.assertEqual(report.unreachable, (2,))
        self.assertEqual(report.missing.value, ("", 128, True))
        self.assertFalse(report.missing.guards[4])
        self.assertTrue(report.selected[4].guards[4])


class MutationProofs(unittest.TestCase):
    def difference(self, ty, arms, mutant, value, expected, actual):
        analyze(ty, arms)
        with self.assertRaises(TreeMismatch) as caught:
            analyze(ty, arms, tree_arms=mutant)
        witness = caught.exception.witness
        self.assertEqual(witness.value, value)
        self.assertEqual(replay(arms, witness), expected)
        self.assertEqual(replay(mutant, witness), actual)
        return witness

    def test_dropped_guard(self):
        for suffix, expected in [([], -1), ([Arm("_")], 1)]:
            with self.subTest(fallback=bool(suffix)):
                example = self.difference(BOOL, [Arm(True, guarded=True), *suffix],
                                          [Arm(True), *suffix], True, expected, 0)
                self.assertFalse(example.guards[0])

    def test_exclusive_as_inclusive(self):
        self.difference(U8, [Arm(Range(0, 255))], [Arm(Range(0, 255, True))], 255, -1, 0)

    def test_inclusive_as_exclusive(self):
        self.difference(I64, [Arm(Range(-8, -1, True)), Arm("_")],
                        [Arm(Range(-8, -1)), Arm("_")], -1, 0, 1)

    def test_ignored_payload(self):
        self.difference(option(BOOL), [Arm(("Some", True)), Arm("_")],
                        [Arm(("Some", "_")), Arm("_")], ("Some", False), 1, 0)
