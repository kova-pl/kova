"""Black-box regression cases for W-03 ownership and cleanup."""

from .test_pipeline import Case


class AffineDropTests(Case):
    def test_mutation_hint_names_owner(self):
        source = self.source("immutable.kova", """
struct Counter { n: i64 }
impl Counter { fn bump(mut self) { self.n += 1 } }
fn f() {
    let counter = Counter { n: 0 }
    counter.bump()
    counter.n = 3
}
""")
        _, report = self.diagnostics(source)
        errors = [d for d in report["diagnostics"] if d["code"] == "E0203"]
        self.assertEqual(len(errors), 2, report)
        for error in errors:
            self.assertIn("let mut counter", error["message"])
