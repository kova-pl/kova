"""KOV-1957 PIR drop obligations & storage invalidation contract tests."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
PIR = ROOT / "compiler" / "pir"
KOV1957_TEST = Path(__file__).with_name("kov1957_pir_drop_storage_test.kova")
_CLI_KOVA_BIN: str | None = None

CBPIR_FIXTURES: dict[str, str] = {
    "dump": """package demo.kov1957_dump
@unique
struct LockGuard { id: i64 }
impl Drop for LockGuard { fn drop(move self) {} }
@unique
struct TempRes { id: i64 }
impl Drop for TempRes { fn drop(move self) {} }
pub fn hold_guard() -> i64 {
    let g = LockGuard { id: 7 }
    let v = g.id
    return v + 1
}
pub fn drop_temp() -> i64 {
    let _ = TempRes { id: 1 }
    TempRes { id: 2 }
    return 0
}
""",
    "neg": """package demo.kov1957_neg
@unique
struct Leaf { id: i64 }
impl Drop for Leaf { fn drop(move self) {} }
pub fn run_leaf() -> i64 {
    let l = Leaf { id: 1 }
    return l.id
}
""",
    "overwrite": """package demo.kov1957_overwrite
@unique
struct Res { id: i64 }
impl Drop for Res { fn drop(move self) {} }
pub fn replace_res() -> i64 {
    let mut x = Res { id: 1 }
    x = Res { id: 2 }
    return x.id
}
""",
    "partial": """package demo.kov1957_partial
@unique
struct Item { id: i64 }
impl Drop for Item { fn drop(move self) {} }
struct BoxPair { a: Item, b: Item }
fn take_item(move x: Item) { let _ = x }
pub fn partial_and_early(stop: bool) -> i64 {
    let p = BoxPair { a: Item { id: 1 }, b: Item { id: 2 } }
    take_item(move p.a)
    if stop { return p.b.id }
    return 0
}
""",
    "coro": """package demo.kov1957_coro
@unique
struct Guard { id: i64 }
impl Drop for Guard { fn drop(move self) {} }
@unique
struct Temp { id: i64 }
impl Drop for Temp { fn drop(move self) {} }
pub fn suspend_with_guard() -> i64 {
    let guard = Guard { id: 9 }
    let _ = Temp { id: 1 }
    yield()
    return guard.id
}
""",
}


def _resolve_kova_bin() -> str:
    candidates: list[str] = []
    if _CLI_KOVA_BIN:
        candidates.append(_CLI_KOVA_BIN)
    for env_key in ("KOVA_BIN", "KOVA"):
        val = os.environ.get(env_key)
        if val:
            candidates.append(val)
    exe_name = "kova.exe" if os.name == "nt" else "kova"
    for rel in (
        Path("build") / "kov1957" / exe_name,
        Path("build") / "local" / exe_name,
        Path("build") / exe_name,
    ):
        p = ROOT / rel
        if p.is_file():
            candidates.append(str(p))
    found = shutil.which("kova")
    if found:
        candidates.append(found)
    for cand in candidates:
        if Path(cand).is_file():
            return str(Path(cand).resolve())
    raise FileNotFoundError(
        "Unable to locate kova compiler executable; pass path as argv[1] or set KOVA_BIN."
    )


class StorageContract(unittest.TestCase):
    def test_dead_only_after_temporary_cleanup(self):
        lines = (PIR / "hir_to_cbpir_stmt.kova").read_text(encoding="utf8").splitlines()
        markers = [
            index
            for index, line in enumerate(lines)
            if "emit_stmt(CBPIR_OP_NOP, CBPIR_IF_AUX_A" in line
        ]
        self.assertTrue(markers, "expected temporary storage.dead emissions in hir_to_cbpir_stmt.kova")
        for index in markers:
            self.assertIn("h2c_emit_drop_insts(mut ctx, pb, tmp_val,", lines[index - 1])
            self.assertIn("tmp_val, CBPIR_NONE, CBPIR_NONE", lines[index])

    def test_pir_drop_storage_end_to_end(self):
        exe = _resolve_kova_bin()
        base_env = dict(
            os.environ,
            KOVA_SOURCE_ROOT=str(ROOT),
            KEEL_SOURCE_ROOT=str(ROOT),
            KOVA_STD_DIR=str(ROOT / "std"),
            KEEL_STD_DIR=str(ROOT / "std"),
            KOVA_CGU_JOBS="1",
            KEEL_CGU_JOBS="1",
            KOVA_QUERY_JOBS="1",
        )
        with tempfile.TemporaryDirectory(prefix="kov1957-cbpir-") as tmp:
            blob_dir = Path(tmp)
            # Emit real CBPIR blobs using the compiled kova binary directly so the
            # test binary only links lightweight cbpir_format + cbpir_verify modules
            # instead of recompiling the entire Stage-1 frontend/emitter graph.
            for name, source in CBPIR_FIXTURES.items():
                src_path = blob_dir / f"{name}.kova"
                cbpir_path = blob_dir / f"{name}.cbpir"
                src_path.write_text(source, encoding="utf8", newline="\n")
                emit = subprocess.run(
                    [exe, "check", str(src_path), "--emit-cbpir", str(cbpir_path)],
                    cwd=blob_dir,
                    env=base_env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                emit_out = (emit.stdout or "") + "\n" + (emit.stderr or "")
                self.assertEqual(
                    emit.returncode,
                    0,
                    f"kova check --emit-cbpir failed for {name} (rc={emit.returncode}):\n{emit_out}",
                )
                self.assertTrue(cbpir_path.is_file(), f"missing emitted CBPIR for {name}")
                (blob_dir / f"{name}.hex").write_text(
                    cbpir_path.read_bytes().hex(),
                    encoding="ascii",
                    newline="\n",
                )

            test_env = dict(base_env, KOV1957_BLOB_DIR=str(blob_dir))
            proc = subprocess.run(
                [exe, "test", "--opt=0", str(KOV1957_TEST)],
                cwd=ROOT,
                env=test_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
            self.assertEqual(
                proc.returncode,
                0,
                f"kova test failed (rc={proc.returncode}):\n{combined}",
            )
            expected_tests = [
                "test_pir_dump_distinguishes_storage_kinds",
                "test_verifier_rejects_malformed_and_implicit_free",
                "test_verifier_rejects_duplicate_storage_dead_and_double_free",
                "test_runtime_lock_guard_vs_temporary",
                "test_runtime_and_pir_overwrite",
                "test_runtime_and_pir_partial_init_move_early_return",
                "test_pir_coro_cancellation_and_suspend_frame_handoff",
            ]
            for test_name in expected_tests:
                self.assertIn(f"[PASS] {test_name}", combined)


if __name__ == "__main__":
    argv = [sys.argv[0]]
    rest = sys.argv[1:]
    if rest and not rest[0].startswith("-") and Path(rest[0]).is_file():
        _CLI_KOVA_BIN = rest[0]
        rest = rest[1:]
    argv.extend(rest)
    unittest.main(argv=argv)
