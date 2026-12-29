"""Proofs for first-match, coverage and usefulness independent of the frontend."""

import unittest

if __package__:
    from .pattern import BOOL, I64, U8, Arm, Domain, Range, analyze, option, product, result
else:
    from pattern import BOOL, I64, U8, Arm, Domain, Range, analyze, option, product, result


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
