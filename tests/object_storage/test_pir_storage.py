"""KOV-1957 PIR drop obligations & storage invalidation contract tests."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[2]
PIR = ROOT / "compiler" / "pir"
KOV1957_TEST = Path(__file__).with_name("kov1957_pir_drop_storage_test.kova")
_CLI_KOVA_BIN: str | None = None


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
        env = dict(
            os.environ,
            KOVA_SOURCE_ROOT=str(ROOT),
            KEEL_SOURCE_ROOT=str(ROOT),
            KOVA_STD_DIR=str(ROOT / "std"),
            KEEL_STD_DIR=str(ROOT / "std"),
        )
        proc = subprocess.run(
            [exe, "test", str(KOV1957_TEST)],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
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
