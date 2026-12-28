import os
from pathlib import Path
import shutil
import subprocess
import unittest
import tempfile


class BoundaryTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("z3") or os.environ.get("Z3_BIN"), "z3 not installed in environment")
    def test_revoked_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "identity.kova"
            receipt = src.with_suffix(".json")
            src.write_text("package identity\n@ensures(result == x)\npub fn identity(x: i64) -> i64 { return x }\n")
            cmd = [os.environ["KOVA_BIN"], "verify", "--json", str(src)]
            emit = subprocess.run([*cmd, "--emit-receipt", str(receipt)], capture_output=True, text=True)
            self.assertEqual(emit.returncode, 0, emit.stdout + emit.stderr)
            replay = subprocess.run([*cmd, "--check-receipt", str(receipt),
                                     "--revoke-rule-version", "kova-verify-v2"], capture_output=True, text=True)
            self.assertEqual(replay.returncode, 11, replay.stdout + replay.stderr)
            self.assertIn("revoked verifier rule", replay.stdout)

    def test_ownership_verify_boundary(self):
        root = Path(__file__).resolve().parents[2]
        fixture = root / "tests/stage1_conformance/kov2001_evidence_fallback_test.kova"
        result = subprocess.run([os.environ["KOVA_BIN"], "run", "--opt=0", str(fixture)],
                                cwd=root, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("KOV-2001 PASS", result.stdout)


if __name__ == "__main__":
    unittest.main()
