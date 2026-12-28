"""KOV-1956 shared-handle release and page-guard unpin separation checks."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
FIXTURE = Path(__file__).with_name("kov1956_shared_handle_page_guard.kova")

GUARD_COPY_CASES = {
    "reader_by_value": """
import std.mem.page_pool.{PagePool, PageReadGuard}
fn dup(g: PageReadGuard) -> PageReadGuard {
    let h = g
    return h
}
fn main() -> i64 {
    let pool = PagePool.with_capacity(1) catch { return 1 }
    let (id, w) = pool.alloc_page() catch { return 2 }
    drop(move w)
    let r = pool.pin_read(id) catch { return 3 }
    let h = dup(r)
    drop(move h)
    return 0
}
""",
    "writer_by_value": """
import std.mem.page_pool.{PagePool, PageWriteGuard}
fn dup(g: PageWriteGuard) -> PageWriteGuard {
    let h = g
    return h
}
fn main() -> i64 {
    let pool = PagePool.with_capacity(1) catch { return 1 }
    let (id, w) = pool.alloc_page() catch { return 2 }
    let h = dup(w)
    drop(move h)
    return 0
}
""",
}

GUARD_RAW_COPY_CASES = {
    "reader_pin_construct": """
import std.mem.page_pool.{PagePool, PageReadGuard}
fn dup(g: PageReadGuard) -> PageReadGuard {
    let h = PageReadGuard { pin: g.pin }
    return h
}
fn main() -> i64 {
    let pool = PagePool.with_capacity(1) catch { return 1 }
    let (id, w) = pool.alloc_page() catch { return 2 }
    drop(move w)
    let r = pool.pin_read(id) catch { return 3 }
    let h = dup(r)
    drop(move h)
    return 0
}
""",
}


def resolve_compiler() -> Path:
    candidates = []
    value = os.environ.get("KOVA_BIN")
    if value:
        candidates.append(Path(value))
    for rel in (Path("build") / "kov1956" / "kova.exe", Path("build") / "kov1956" / "kova"):
        candidates.append(ROOT / rel)
    found = shutil.which("kova")
    if found:
        candidates.append(Path(found))
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    raise FileNotFoundError("Unable to locate kova; set KOVA_BIN to the compiler executable.")


class CompilerNegatives(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = resolve_compiler()

    def diagnostics(self, source: str) -> list[dict]:
        with tempfile.TemporaryDirectory(prefix="kov1956-") as tmp:
            path = Path(tmp) / "fixture.kova"
            path.write_text(source, encoding="utf-8", newline="\n")
            result = subprocess.run(
                [str(self.kova), "check", str(path), "--format=json"],
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=120,
            )
        rows = []
        for payload in (result.stdout, result.stderr):
            if payload.strip().startswith("{"):
                try:
                    rows.extend(
                        item
                        for target in json.loads(payload).get("targets", [])
                        for item in target.get("diagnostics", [])
                    )
                except json.JSONDecodeError:
                    pass
        return rows

    def test_guards_are_move_only(self) -> None:
        for name, source in GUARD_COPY_CASES.items():
            with self.subTest(case=name):
                diagnostics = self.diagnostics(source)
                error_codes = {item.get("code") for item in diagnostics if item.get("severity") == "error"}
                self.assertIn("E0713", error_codes, diagnostics)

    def test_private_pin_field_blocks_layout_copy(self) -> None:
        for name, source in GUARD_RAW_COPY_CASES.items():
            with self.subTest(case=name):
                diagnostics = self.diagnostics(source)
                error_codes = {item.get("code") for item in diagnostics if item.get("severity") == "error"}
                self.assertIn("E0961", error_codes, diagnostics)


class RuntimeFixture(unittest.TestCase):
    def test_fixture(self) -> None:
        kova = resolve_compiler()
        result = subprocess.run(
            [str(kova), "run", str(FIXTURE), "--sanitize=mem"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=180,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
