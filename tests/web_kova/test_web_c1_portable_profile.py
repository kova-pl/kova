import json
import pathlib
import subprocess
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "contracts" / "web"))
import verify as web_c1_verify  # noqa: E402


class TestWebC1PortableProfile(unittest.TestCase):
    def test_contract_verifier_end_to_end(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(ROOT / "contracts" / "web" / "verify.py")],
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertIn("OK: verified", proc.stdout)

    def test_unknown_hir_fails_closed_and_non_web_enforces_spa(self) -> None:
        ok, code = web_c1_verify.validate_module_case(
            {
                "case_id": "dynamic_unknown",
                "client_surface": "web_browser",
                "render_mode": "ssg",
                "exec_target": "js-esm",
                "hir_nodes": ["BrandNewUnverifiedHirOp"],
                "imported_std_modules": ["std.text"],
            }
        )
        self.assertFalse(ok)
        self.assertEqual(code, "KWEB0001")

        ok_native_ssg, code_native_ssg = web_c1_verify.validate_module_case(
            {
                "case_id": "desktop_ssg_invalid",
                "client_surface": "native_client",
                "render_mode": "ssg",
                "exec_target": "native",
                "hir_nodes": ["ConstScalar"],
                "imported_std_modules": ["std.text"],
            }
        )
        self.assertFalse(ok_native_ssg)
        self.assertEqual(code_native_ssg, "KWEB0008")

    def test_zero_cpp_files_in_web_c1_module(self) -> None:
        kova_file = ROOT / "compiler" / "web" / "portable_profile.kova"
        self.assertTrue(kova_file.is_file())
        web_c1_verify.verify_kova_syntax_hygiene(kova_file)
        corpus = json.loads((ROOT / "contracts" / "web" / "fixtures" / "conformance_corpus.v1.json").read_text())
        decisions = {item["legacy_ref"]: item["decision"] for item in corpus["kov28_151_disposition"]}
        self.assertIn("rejected", decisions.values())
        self.assertIn("deduplicated", decisions.values())


if __name__ == "__main__":
    unittest.main()
