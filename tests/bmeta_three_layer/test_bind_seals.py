"""Check that source aliases retain the original package's bind seals."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


COMPILER = Path(sys.argv.pop(1)).resolve()
ROOT = Path(__file__).resolve().parents[2]


class BindSeals(unittest.TestCase):
    def test_transparent_aliases_keep_the_original_seals(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "upstream.keel").write_text("""\
package upstream

@invariant(self.amount >= 0)
pub struct Sealed {
    pub amount: i64,
}

pub struct PrivateField {
    pub amount: i64,
    reserved: i64,
}

pub struct Open {
    pub amount: i64,
}
""")
            (root / "forwarded.keel").write_text("""\
package forwarded

import upstream.{Sealed, PrivateField, Open}
pub type SealedAlias = Sealed
pub type PrivateFieldAlias = PrivateField
pub type OpenAlias = Open
""")
            consumer = root / "consumer.keel"
            source = """\
package consumer

import forwarded.{SealedAlias, PrivateFieldAlias, OpenAlias}

fn check_open() -> void {
    let open_view = bind[OpenAlias](amount: 1)
    assert_eq(open_view.amount, 1)
}
"""
            env = {**os.environ, "KEEL_SOURCE_ROOT": str(ROOT), "KEEL_FRONTEND_CACHE": "0"}
            check = [COMPILER, "check", consumer, "--format=json"]
            consumer.write_text(source)
            result = subprocess.run(check, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            consumer.write_text(source + """
fn check_seals() -> void {
    let sealed_view = bind[SealedAlias](amount: 1)
    let private_view = bind[PrivateFieldAlias](amount: 1, reserved: 1)
}
""")
            result = subprocess.run(check, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            errors = json.loads(result.stdout)["diagnostics"]
            self.assertEqual([(d["code"], d["line"]) for d in errors], [("E0935", 11), ("E0935", 12)])
            self.assertIn("[HIR_VOM_INVARIANT_SEAL]", errors[0]["message"])
            self.assertIn("[HIR_VOM_PRIVATE_FIELD]", errors[1]["message"])


if __name__ == "__main__":
    unittest.main()
