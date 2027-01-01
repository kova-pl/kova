"""Run with python -B -m unittest discover -s tests/verify/fv_borrow_pattern."""

import unittest

if __package__:
    from . import borrow, borrow_probes, live
else:
    import borrow, borrow_probes, live


class OwnershipProofs(unittest.TestCase):
    def test_inductive_safety(self):
        borrow.prove()

    def test_mutations(self):
        for mutation, expected in {
            "read_moved": "E0208", "invalidate_live": "E0712",
            "read_exclusive": "E0712", "repeat_move": "E0208",
            "write_immutable": "E0203",
            "double_mut": "E0712", "mut_after_shared": "E0712",
            "escape_stack": "E0712", "suspend_mut": "E0912",
            "suspend_short": "E0912", "suspend_local": "E0912", "drop_send": "E0945",
        }.items():
            with self.subTest(mutation=mutation):
                witness = borrow.counterexample(mutation)
                self.assertIsNotNone(witness)
                ops, place = witness
                if mutation == "read_exclusive":
                    self.assertEqual(ops, (borrow.Op.MUT, borrow.Op.READ))
                self.assertEqual(borrow.verdict(ops, **place), expected, witness)
                print(mutation, [op.name for op in ops], place, expected)


class OwnershipDifferential(unittest.TestCase):
    def test_live_traces(self):
        outcomes = set()
        for name, ops, place, source in borrow_probes.probes():
            with self.subTest(name=name):
                predicted = borrow.verdict(ops, **place)
                diagnostics = live.check(source)
                errors = {d["code"] for d in diagnostics if d["severity"] == "error"}
                self.assertEqual(errors, set() if predicted == "OK" else {predicted},
                                 (source, diagnostics))
                outcomes.add(predicted)
        self.assertEqual(outcomes, {"OK", "E0203", "E0208", "E0712", "E0713", "E0912", "E0945"})


if __name__ == "__main__":
    unittest.main()
