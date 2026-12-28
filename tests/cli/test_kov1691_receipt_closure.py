"""Transitive governance and proof replay gates."""
import tempfile
import unittest

from kov1691_fixtures import API, CHAIN, CHECKED, Project


class TestE5Neg(unittest.TestCase):
    def project(self, *args, **kwargs):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return Project(tmp.name, *args, **kwargs)

    def test_unchanged_contract(self):
        helpers = "package predicates\n" + CHAIN.replace("fn ", "pub fn ")
        api = "package api\nimport predicates.{valid as ok}\n" + CHECKED.replace("valid", "ok")
        for edit in (helpers.replace("x >= 0", "true"), helpers.replace("@pure", "", 1),
                     helpers.replace("leaf", "renamed"), ""):
            with self.subTest(edit=edit):
                p = self.project(api, **{"predicates.kova": helpers})
                p.write("predicates.kova", edit)
                findings = p.governance("E1905")
                self.assertIn("predicates.kova", [f["scope"] for f in findings])

    def test_unrelated_package(self):
        other = "package other\n" + CHAIN
        p = self.project(API, **{"other.kova": other})
        p.write("other.kova", other.replace("x >= 0", "true"))
        p.governance()

    def test_untracked_inputs(self):
        for name, body in (("sub/contract.lock", ""), ("sub/other.verify.json", "{}")):
            with self.subTest(name=name):
                p = self.project()
                p.write(name, body)
                self.assertEqual(p.governance("E1905")[0]["scope"], name)

    def test_staged_lock_replacement(self):
        p = self.project()
        p.run("git", "rm", "contract.lock")
        p.write("contract.lock", "unreviewed")
        p.write("acks.json", p.approval("contract.lock"))
        p.env["KEEL_CI_GOVERNANCE_ACKS"] = str(p.root / "acks.json")
        p.governance("E1905")
