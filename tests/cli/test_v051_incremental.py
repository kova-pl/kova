"""Incremental native PIR acceptance. Every invocation is a fresh compiler process."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()
VALUE = """package provider
fn private_value() -> i64 { return 41 }
pub fn value() -> i64 { return private_value() }
"""
READER = """package reader
import provider.{value}
pub fn read_value() -> i64 { return value() }
"""
ENTRY = """import reader.{read_value}
fn main() -> i64 { return read_value() }
"""


class IncrementalNative(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.cache = self.root / "cache"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("KEEL_", "KOVA_"))}
        self.env.update(
            KEEL_NOOP_FASTPATH="0", KEEL_CGU_CACHE="1", KOVA_KPIR_TRACE="1",
            KEEL_GLOBAL_CACHE_DIR=str(self.cache), KEEL_CGU_JOBS="1",
            KEEL_SOURCE_ROOT=str(ROOT), KEEL_INSTALLED_ROOT=str(ROOT),
            KEEL_STD_DIR=str(ROOT / "std"), KOVA_STD_DIR=str(ROOT / "std"),
            KOVA_CACHE_GC_INTERVAL_SECONDS="disabled",
        )

    def project(self, name, provider=VALUE, reader=READER, entry=ENTRY):
        path = self.root / name
        src = path / "src"
        src.mkdir(parents=True)
        (path / "mod.kova").write_text('Mod { name: "suite", paths: ["src"] }\n')
        for unit, text in (("provider", provider), ("reader", reader), ("main", entry)):
            (src / f"{unit}.kova").write_text(text)
        return path

    def native(self, path, result, misses=None, *args, **options):
        output = path / ("app.exe" if os.name == "nt" else "app")
        output.unlink(missing_ok=True)
        run = subprocess.run(
            [KOVA, "build", path, "--opt=0", "--timings", "--format=json", *args, "-o", output],
            cwd=self.root, text=True, capture_output=True, timeout=120, env=dict(self.env, **options),
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        timings = json.loads(run.stdout.splitlines()[-1])
        self.assertTrue(timings["kir_materialization_skipped"], timings)
        if misses is not None:
            self.assertEqual(timings["cgu_total"], 3, timings)
            self.assertEqual(timings["cgu_misses"], misses, timings)
            self.assertEqual(timings["cgu_hits"], 3 - misses, timings)
        binary = subprocess.run([output], cwd=path, text=True, capture_output=True, timeout=15)
        self.assertEqual(binary.returncode, result, binary.stdout + binary.stderr)
        return run.stderr

    def test_relocate_after_fresh_verification(self):
        self.native(self.project("a"), 41, 3)
        moved = self.project("b")
        self.native(moved, 41, 0)
        self.native(moved, 41, 0)
        # Equal relative names cannot hide a different private implementation.
        changed = self.project("c", VALUE.replace("41", "42"))
        self.native(changed, 42, 1)
        self.native(changed, 42, KEEL_NO_CACHE="1")

    def test_relocate_with_changed_declaration_read(self):
        original = "package provider\npub const VALUE: i64 = 41\npub fn keep() -> i64 { return 7 }\n"
        reader = READER.replace("{value}", "{VALUE}").replace("return value()", "return VALUE")
        self.native(self.project("a", original, reader), 41)
        changed = self.project("b", original.replace("41", "42"), reader)
        self.native(changed, 42)
        self.native(changed, 42, KEEL_NO_CACHE="1")

    def test_configuration_separates_object_namespaces(self):
        path = self.project("flags")
        self.native(path, 41, 3)
        self.native(path, 41, 3, "--verify-llvm")
        self.native(path, 41, 0, "--verify-llvm")
        self.native(path, 41, 3, RUNTIME_HEADER_ABI_SHA256="b" * 64)
        self.native(path, 41, 0)


if __name__ == "__main__":
    unittest.main()
