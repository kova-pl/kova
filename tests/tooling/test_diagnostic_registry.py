"""Source-only CI gate. The kova_diagnostic_registry CTest checks the built CLI."""

from pathlib import Path
import tempfile
import unittest

from scripts.check_diagnostic_registry import REGISTRY, ROOT, audit, parse_registry


class DiagnosticRegistryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = (ROOT / REGISTRY).read_text(encoding="utf-8")

    def fixture(self, source):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / REGISTRY).parent.mkdir(parents=True)
        (root / REGISTRY).write_text(source, encoding="utf-8")
        (root / "tools").mkdir()
        return root

    def test_all_sources_and_cards(self):
        rules = audit()
        for code, slug in {
            "W1107": "suspicious_float_bitcast_or_const_overflow",
            "W1108": "unreachable_some_fallback",
            "E0810": "comptime_cycle", "E0829": "todo_xpass",
            "E0712": "borrow_escape", "E0716": "illegal_view_member",
            "E0242": "incomplete_implementation", "E0816": "invalid_layout",
        }.items():
            self.assertEqual((rules[code]["status"], rules[code]["slug"]), ("active", slug))

    def test_reject_unregistered_emitters(self):
        root = self.fixture(self.source)
        for code in ("E9999", "W9999", "CLI9999", "KOV-PERF-999"):
            with self.subTest(code=code):
                (root / "tools/fixture.py").write_text(f'print("{code}: failure")')
                with self.assertRaisesRegex(ValueError, f"unregistered {code}"):
                    audit(root)

    def test_policy_emitters_require_active_warning_keys(self):
        root = self.fixture(self.source)
        fixture = root / "compiler/fixture.kova"
        fixture.write_text('warn_policy(st, pos, "deprecated", msg)\n'
                           'emit_policy_warning(st, pos, "must_use", msg, policy)')
        audit(root)
        for call in ('warn_policy("unknown_rule")',
                     'emit_policy_warning(st,\n pos, "unknown_rule", msg, policy)',
                     'warn_policy(st, pos, "retired_w0112", msg)',
                     'warn_policy(st, pos, "E0809", msg)'):
            with self.subTest(call=call), self.assertRaisesRegex(ValueError, "unregistered policy"):
                fixture.write_text(call)
                audit(root)

    def test_reject_duplicate_codes_slugs_and_aliases(self):
        for before, after in (("W1108", "W1107"), ("match_guard_suspend", "guard_suspend"),
                              ('"unused_import"', '"unused_variable"')):
            with self.subTest(before=before), self.assertRaisesRegex(ValueError, "duplicate|colliding"):
                parse_registry(self.source.replace(before, after))

    def test_retired_codes_cannot_be_removed_or_emitted(self):
        with self.assertRaisesRegex(ValueError, "W0112 tombstone"):
            audit(self.fixture(self.source.replace("W0112", "W9999")))
        root = self.fixture(self.source)
        (root / "compiler/fixture.kova").write_text('warn_policy(st, pos, "W0112", "bad")')
        with self.assertRaisesRegex(ValueError, "retired W0112"):
            audit(root)

    def test_reason_identities_are_stable_and_unique_per_code(self):
        for reason in ("generic_arity", "renamed", ""):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, "E0202 invalid"):
                audit(self.fixture(self.source.replace('return "unknown_type"', f'return "{reason}"')))

    def test_card_budget_counts_utf8_bytes(self):
        for value, message in (("", "incomplete card"), ("界" * 84, "card uses")):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, message):
                parse_registry(self.source.replace("Use 7 directly.", value))

    def test_view_declaration_checks_are_separate_from_escape(self):
        # Application syntax retires @view before these member checks run.
        source_path = ROOT / "compiler/aggregates_helpers.kova"
        if not source_path.exists():
            self.skipTest("legacy aggregate helper was removed from the current compiler layout")
        source = source_path.read_text(encoding="utf-8")
        members = source.split("fn validate_view_members(", 1)[1].split("fn validate_layout(", 1)[0]
        self.assertIn('"E0716", "an enum cannot store', members)
        self.assertIn('"E0716", "a non-`@view` struct cannot store', members)
        self.assertNotIn("E0712", members)
