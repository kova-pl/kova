"""Check that aliases of metadata-only types retain their construction seals."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()
if __name__ == "__main__" and len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
    COMPILER = Path(sys.argv.pop(1)).resolve()


class BindSeals(unittest.TestCase):
    def test_transparent_aliases_keep_the_original_seals(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bundled = root / "bin" / COMPILER.name
            bundled.parent.mkdir()
            shutil.copy2(COMPILER, bundled)
            for pattern in ("libkeel_llvm_bridge.*", "keel_llvm_bridge.dll"):
                for library in COMPILER.parent.glob(pattern):
                    shutil.copy2(library, bundled.parent)
            std = root / "std"
            std.mkdir()
            upstream = std / "upstream.kova"
            upstream.write_text("""\
@qualified_imports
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
            env = {**os.environ, "KEEL_INSTALLED_ROOT": str(ROOT), "KEEL_SOURCE_ROOT": str(ROOT),
                   "KEEL_FRONTEND_CACHE": "0"}
            emitted = subprocess.run([bundled, "check", upstream, "--emit-bmeta"], env=env,
                                     capture_output=True, text=True)
            self.assertEqual(emitted.returncode, 0, emitted.stderr)
            (std / "upstream.bmeta").write_text(emitted.stdout, encoding="utf-8")
            upstream.unlink()
            (std / "forwarded.kova").write_text("""\
@qualified_imports
package forwarded

import upstream.{Sealed, PrivateField, Open}
pub type SealedAlias = Sealed
pub type PrivateFieldAlias = PrivateField
pub type OpenAlias = Open
""")
            consumer = std / "consumer.kova"
            source = """\
@qualified_imports
package consumer

import forwarded.{SealedAlias, PrivateFieldAlias, OpenAlias}

fn check_open() -> void {
    let open_view = OpenAlias { amount: 1 }
    assert_eq(open_view.amount, 1)
}
"""
            check = [bundled, "check", consumer, "--format=json"]
            consumer.write_text(source)
            result = subprocess.run(check, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            consumer.write_text(source + """
fn check_seals() -> void {
    let _sealed_view = SealedAlias { amount: 1 }
    let _private_view = PrivateFieldAlias { amount: 1, reserved: 1 }
}
""")
            result = subprocess.run(check, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            errors = json.loads(result.stdout)["targets"][0]["diagnostics"]
            self.assertIn(("E0935", 12), [(d["code"], d["line"]) for d in errors], errors)
            self.assertIn(("E0212", 13), [(d["code"], d["line"]) for d in errors], errors)
            self.assertTrue(any("[HIR_VOM_INVARIANT_SEAL]" in d["message"] for d in errors), errors)


if __name__ == "__main__":
    unittest.main()
