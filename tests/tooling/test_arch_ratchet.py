"""Tests for the post-#693 architecture ratchet helpers."""
# verify_cmd: python3 -B scripts/audit_stage1_boundaries.py && python3 -B scripts/audit_std_core_boundaries.py && python3 -B scripts/check_arch_ratchet.py && python3 -m unittest tests/tooling/test_arch_ratchet.py tests/cli/test_r22_tls_sansio.py && git diff --check

from __future__ import annotations

import importlib.util
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stderr
from io import StringIO
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "scripts" / "check_arch_ratchet.py"


def load_subject():
    spec = importlib.util.spec_from_file_location("check_arch_ratchet", SOURCE)
    subject = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(subject)
    return subject


class ArchRatchetTests(unittest.TestCase):
    def test_current_tree_passes(self):
        subject = load_subject()
        self.assertEqual(subject.main(), 0)

    def test_new_numeric_offset_requires_native_assert(self):
        subject = load_subject()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / "runtime" / "new"
            native = root / "runtime" / "native"
            runtime.mkdir(parents=True)
            native.mkdir(parents=True)
            (runtime / "layout.kova").write_text("const NEW_OFFSET: usize = 24\n")
            (native / "layout.c").write_text("_Static_assert(NEW_OFFSET == 24, \"layout\");\n")
            with patch.object(subject, "ROOT", root):
                constants = subject.raw_layout_constants()
                native_text = "\n".join(subject.native_static_assert_expressions())
            self.assertEqual(constants, {"runtime/new/layout.kova::NEW_OFFSET"})
            self.assertIn("NEW_OFFSET", native_text)

    def test_missing_static_assert_fails_main(self):
        subject = load_subject()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / "runtime" / "new"
            native = root / "runtime" / "native"
            runtime.mkdir(parents=True)
            native.mkdir(parents=True)
            (runtime / "layout.kova").write_text("const NEW_OFFSET: usize = 24\n")
            (native / "layout.c").write_text("/* _Static_assert(NEW_OFFSET == 24, layout) */\n")
            errors = StringIO()
            fake_git_files = type("GitFiles", (), {"stdout": ""})()
            with patch.object(subject, "ROOT", root), patch.object(subject, "tracked_files", return_value=[]), patch.object(subject.subprocess, "run", return_value=fake_git_files), redirect_stderr(errors):
                result = subject.main()
            self.assertEqual(result, 1)
            self.assertIn("NEW_OFFSET", errors.getvalue())

    def test_existing_baseline_is_exempt(self):
        subject = load_subject()
        self.assertIn(
            "runtime/mem/arena_core.kova::HEADER_USED_BYTES_OFFSET",
            subject.BASELINE_RAW_LAYOUT_CONSTANTS,
        )

    def test_retired_core_dir_and_import_fail_main(self):
        subject = load_subject()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "runtime" / "native").mkdir(parents=True)
            (root / "core").mkdir(parents=True)
            (root / "std" / "foo").mkdir(parents=True)
            (root / "std" / "foo" / "foo.kova").write_text("package std.foo\nimport core.obs.events\n")
            errors = StringIO()
            fake_git_files = type("GitFiles", (), {"stdout": "core/legacy.kova\nstd/foo/foo.kova\n"})()
            with patch.object(subject, "ROOT", root), patch.object(subject, "tracked_files", return_value=[]), patch.object(subject.subprocess, "run", return_value=fake_git_files), redirect_stderr(errors):
                result = subject.main()
            self.assertEqual(result, 1)
            output = errors.getvalue()
            self.assertIn("retired top-level directory remains: core/", output)
            self.assertIn("tracked retired core path remains: core/legacy.kova", output)
            self.assertIn("retired `import core.` remains", output)


if __name__ == "__main__":
    unittest.main()
