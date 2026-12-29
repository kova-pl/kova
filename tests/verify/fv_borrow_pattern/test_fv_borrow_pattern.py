"""Run with python -B -m unittest discover -s tests/verify/fv_borrow_pattern."""

import unittest

if __package__:
    from . import borrow
else:
    import borrow


class OwnershipProofs(unittest.TestCase):
    def test_inductive_safety(self):
        borrow.prove()

    def test_mutations(self):
        for mutation, expected in {
            "read_moved": "E0208", "invalidate_live": "E0712",
            "double_mut": "E0712", "mut_after_shared": "E0712",
            "escape_stack": "E0712", "suspend_mut": "E0912",
            "suspend_short": "E0912", "drop_send": "E0945",
        }.items():
            with self.subTest(mutation=mutation):
                witness = borrow.counterexample(mutation)
                self.assertIsNotNone(witness)
                ops, place = witness
                self.assertEqual(borrow.verdict(ops, **place), expected, witness)
                print(mutation, [op.name for op in ops], place, expected)


if __name__ == "__main__":
    unittest.main()
