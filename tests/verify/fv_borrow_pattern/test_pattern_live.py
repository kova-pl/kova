"""Compare KOV-2080 diagnostics to the SMT oracle, including exact arm locations."""

import unittest

if __package__:
    from . import live
    from .pattern import U8, Arm, Range, analyze
    from .pattern_probes import cases, program
else:
    import live
    from pattern import U8, Arm, Range, analyze
    from pattern_probes import cases, program


class PatternDifferential(unittest.TestCase):
    def test_range_syntax(self):
        # E0101 is a parser limitation, never evidence about coverage.
        for inclusive in (False, True):
            with self.subTest(inclusive=inclusive):
                arms = [Arm(Range(0, 7, inclusive)), Arm("_")]
                source, first = program(U8, arms, native=True)
                diagnostics = live.check(source)
                errors = [(d["code"], d["line"]) for d in diagnostics if d["severity"] == "error"]
                self.assertIn(("E0101", first), errors, diagnostics)

    def test_matches(self):
        for name, ty, arms in cases():
            with self.subTest(name=name):
                report = analyze(ty, arms)
                self.check_report(name, ty, arms, report)
                if report.missing:
                    # A concrete hole must still be useful after all prior arms.
                    extended = [*arms, Arm(report.missing.value)]
                    filled = analyze(ty, extended)
                    self.assertIsNotNone(filled.selected[-1], report.missing)
                    self.check_report(name, ty, extended, filled)

    def check_report(self, name, ty, arms, report):
        source, first = program(ty, arms)
        diagnostics = live.check(source)
        context = (source, report, diagnostics)
        errors = [d for d in diagnostics if d["severity"] == "error"]
        self.assertEqual([d["code"] for d in errors],
                         ["E0846"] if report.missing else [], context)
        if report.missing:
            self.assertIn("missing witness", errors[0]["message"], context)
        warnings = [d for d in diagnostics if d["code"] == "W0105"]
        unreachable = sorted(d["line"] - first for d in warnings
                             if "unreachable match arm" in d["message"])
        self.assertEqual(unreachable, list(report.unreachable), context)

        # The partial overlap shadows literals 16 and 17 inside a
        # reachable OR. Kova uses W0105 for these alternatives too.
        alternatives = [d["line"] - first for d in warnings
                        if "unreachable or-pattern alternative" in d["message"]]
        self.assertEqual(alternatives, [1, 1] if name == "partial_interval" else [], context)
        self.assertEqual(len(unreachable) + len(alternatives), len(warnings), context)
