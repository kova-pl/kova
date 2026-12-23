# verify_cmd: python3 -B scripts/audit_std_raii_ratchet.py && python3 -B -m unittest -v tests/tooling/test_std_raii_ratchet.py tests/tooling/test_with_capability_corpus.py && cc -std=c11 -fsyntax-only -Iruntime/abi/include -Iruntime/native runtime/native/rt_core_pal.c && git diff --check
"""Compile-pass and compile-fail coverage for capability-scoped ``with`` blocks."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


PASS_SOURCE = """\
import std.mem.{ArenaMgr}

fn main() -> i64 {
    let arena = ArenaMgr.new(4096)
    let value = with (mem: arena) { 7 }
    arena.destroy()
    return value
}
"""


NO_SUSPEND_SOURCE = """\
@no_suspend
fn invalid() -> i64 {
    return select { tick_ns(0) => 1 }
}

fn main() { let _ = invalid() }
"""


BORROW_ESCAPE_SOURCE = """\
import std.mem.{ArenaMgr}

struct Box { value: i64 }

fn make() -> fn() -> i64 {
    let arena = ArenaMgr.new(4096)
    let escaped = with (mem: arena) {
        let value = new Box { value: 7 }
        || -> i64 { return value.value }
    }
    arena.destroy()
    return escaped
}

fn main() { let _ = make() }
"""


class WithCapabilityCorpusTests(unittest.TestCase):
    def setUp(self) -> None:
        self.compiler = shutil.which("kova")
        if self.compiler is None:
            fallback = ROOT / "build" / "kova"
            if fallback.exists():
                self.compiler = str(fallback)
        self.assertIsNotNone(self.compiler, "kova compiler is required for this corpus")

    def check(self, source: Path) -> tuple[int, list[dict]]:
        result = subprocess.run(
            [self.compiler, "check", source, "--format=json"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        self.assertTrue(result.stdout, result.stderr)
        report = json.loads(result.stdout)
        return result.returncode, report.get("diagnostics", [])

    def check_source(self, name: str, source: str) -> tuple[int, list[dict]]:
        directory = tempfile.TemporaryDirectory(dir=ROOT, prefix="with-capability-")
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / name
        path.write_text(source, encoding="utf-8")
        return self.check(path)

    def assert_rejected_with_code(self, source: Path | str, code: str) -> None:
        if isinstance(source, Path):
            return_code, diagnostics = self.check(source)
        else:
            return_code, diagnostics = self.check_source(f"{code}.kova", source)
        self.assertEqual(return_code, 1, diagnostics)
        self.assertTrue(any(item.get("code") == code for item in diagnostics), diagnostics)

    def test_compile_pass_with_mem_capability(self) -> None:
        return_code, diagnostics = self.check_source("pass.kova", PASS_SOURCE)
        self.assertEqual(return_code, 0, diagnostics)
        self.assertEqual(diagnostics, [])

    def test_undeclared_capability_is_rejected(self) -> None:
        self.assert_rejected_with_code(
            ROOT / "tests/stage1_conformance/wg2_mgr_neg_task_not_manager.kova", "E0202"
        )

    def test_lexical_borrow_escape_is_rejected(self) -> None:
        self.assert_rejected_with_code(BORROW_ESCAPE_SOURCE, "E0707")

    def test_error_propagation_cannot_exit_err_with_body(self) -> None:
        self.assert_rejected_with_code(
            ROOT / "tests/stage1_conformance/wfixd_neg_with_err_return.kova", "E0202"
        )

    def test_no_suspend_is_enforced(self) -> None:
        self.assert_rejected_with_code(NO_SUSPEND_SOURCE, "E0220")

    def test_sync_lock_cannot_cross_suspension(self) -> None:
        self.assert_rejected_with_code(
            ROOT / "tests/stage1_conformance/v05_neg_sync_lock_guard_suspend_e0975.kova", "E0975"
        )


if __name__ == "__main__":
    unittest.main()
