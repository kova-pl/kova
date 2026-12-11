"""Public I/O contract fingerprints and downstream checking."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest


COMPILER = Path(sys.argv.pop(1)).resolve()
ROOT = Path(__file__).resolve().parents[2]
API = "package upstream\npub fn increment(value: i64) -> i64 { return value + 1 }\n"
CONSUMER = """\
package downstream
import upstream.{increment}
pub fn invoke() -> i64 { return increment(41) }
fn main() -> i64 { return invoke() - 42 }
"""


class IoContract(unittest.TestCase):
    def invoke(self, *arguments, cache=None, **overrides):
        env = {**os.environ, "KEEL_SOURCE_ROOT": str(ROOT), "KEEL_FRONTEND_CACHE": "0", **overrides}
        if cache is not None:
            env.update(
                KEEL_FRONTEND_CACHE="1", KEEL_NO_CACHE="0",
                KEEL_CACHE_DIR=str(cache), KEEL_GLOBAL_CACHE_DIR=str(cache),
            )
        return subprocess.run([COMPILER, *arguments], env=env, text=True, capture_output=True)

    def emit(self, source, contents):
        source.write_text(contents)
        result = self.invoke("check", source, "--emit-bmeta")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def test_l1_and_l3_survive_extraction_and_track_io(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory, "upstream.kova")
            original = json.loads(self.emit(source, API))["summary"]
            extraction = API.replace("value + 1", "helper(value)") + (
                "fn helper(value: i64) -> i64 { return value + 1 }\n"
            )
            after = json.loads(self.emit(source, extraction))["summary"]
            for layer in ("l1_public_contract", "l3_entry_abi"):
                self.assertEqual(original["bmeta_layers"][layer], after["bmeta_layers"][layer])
            annotated = json.loads(self.emit(source, extraction.replace("pub fn", "@io\npub fn")))["summary"]
            self.assertTrue(annotated["fns"][0]["io"])
            self.assertNotEqual(annotated["bmeta_layers"]["l1_public_contract"], after["bmeta_layers"]["l1_public_contract"])
            self.assertNotEqual(annotated["bmeta_layers"]["l3_entry_abi"], after["bmeta_layers"]["l3_entry_abi"])
            self.assertEqual(annotated["bmeta_layers"]["l2_private_impl_summary"], after["bmeta_layers"]["l2_private_impl_summary"])

    def test_import_reads_the_io_contract_from_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "upstream.kova"
            metadata = root / "upstream.bmeta"
            consumer = root / "consumer.kova"
            consumer.write_text(CONSUMER)
            for annotated in (False, True):
                contents = API.replace("pub fn", "@io\npub fn") if annotated else API
                metadata.write_text(self.emit(source, contents))
                source.unlink()
                result = self.invoke("check", consumer)
                self.assertEqual(result.returncode, int(annotated), result.stdout + result.stderr)
                if annotated:
                    self.assertIn("invoke -> increment", result.stderr)
                    self.assertIn("E0238", result.stderr)

    def test_cached_consumer_is_rechecked_when_io_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            src = root / "src"
            src.mkdir()
            (root / "mod.kova").write_text('Mod {name: "downstream", version: "0.1.0", paths: ["src"]}\n')
            (src / "main.kova").write_text(CONSUMER)
            upstream = src / "upstream.kova"
            upstream.write_text(API)
            command = ["build", root, "--emit-obj", "-o", root / "out.o"]
            before = self.invoke(*command, cache=root / "cache")
            self.assertEqual(before.returncode, 0, before.stdout + before.stderr)
            entries = list((root / "cache" / "frontend-v1" / "entries").glob("*/*.json"))
            self.assertTrue(entries, "the first build did not populate the frontend cache")
            upstream.write_text(API.replace("pub fn", "@io\npub fn"))
            after = self.invoke(*command, cache=root / "cache")
            self.assertEqual(after.returncode, 1, after.stdout + after.stderr)
            self.assertIn("invoke -> increment", after.stderr)
            self.assertIn("E0238", after.stderr)

    def test_bundled_foreign_effects_survive_metadata_import(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            foreign = root / "foreign.kova"
            foreign_metadata = root / "foreign.bmeta"
            foreign_metadata.write_text(self.emit(
                foreign, 'package foreign\n@pure\n@no_alloc\npub extern "C" fn opaque(x: f64) -> f64\n',
            ))
            foreign.unlink()

            std = root / "distribution" / "std"
            math_dir = std / "math"
            math_dir.mkdir(parents=True)
            declarations = (ROOT / "std" / "math" / "math.kova").read_text()
            sqrt = re.search(r'@pure\s+@no_alloc\s+pub extern "C" fn sqrt\([^\n]+', declarations)
            self.assertIsNotNone(sqrt)
            math = root / "math.kova"
            (math_dir / "math.bmeta").write_text(self.emit(math, "package std.math\n" + sqrt[0] + "\n"))
            math.unlink()

            consumer = root / "consumer.kova"
            consumer.write_text(
                "import std.math.{sqrt}\n"
                "pub fn root(x: f64) -> f64 { return unsafe { sqrt(x) } }\n"
            )
            distribution = {"KEEL_INSTALLED_ROOT": str(std.parent), "KOVA_STD_DIR": str(std)}
            accepted = self.invoke("check", consumer, **distribution)
            self.assertEqual(accepted.returncode, 0, accepted.stdout + accepted.stderr)

            untrusted = self.invoke("check", consumer, KEEL_INSTALLED_ROOT="", KOVA_STD_DIR=str(std))
            self.assertEqual(untrusted.returncode, 1, untrusted.stdout + untrusted.stderr)
            self.assertIn("root -> sqrt", untrusted.stderr)
            self.assertIn("E0238", untrusted.stderr)

            consumer.write_text(
                "import foreign.{opaque}\n"
                "pub fn read(x: f64) -> f64 { return unsafe { opaque(x) } }\n"
            )
            rejected = self.invoke("check", consumer, **distribution)
            self.assertEqual(rejected.returncode, 1, rejected.stdout + rejected.stderr)
            self.assertIn("read -> opaque", rejected.stderr)
            self.assertIn("E0238", rejected.stderr)


if __name__ == "__main__":
    unittest.main()
