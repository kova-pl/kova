"""Check limiter slots across submission failure, inherited cancellation and exit."""
import os
from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
SOURCE = ROOT / "tests/fixtures/m117_limit/transfer.kova"


@pytest.mark.parametrize("mode", ["--opt=2", "--sanitize=mem"])
def test_limiter_slot_outlives_environment(mode):
    result = subprocess.run(
        [KOVA, "run", SOURCE, "--verify-llvm", mode],
        cwd=ROOT, capture_output=True, text=True, timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines() == [
        "drop 2", "drop 1", "body defer", "drop 3", "drop 4", "drop 5", "reused", "drop 6",
    ]


def test_limiter_cannot_reuse_or_bypass_send(tmp_path):
    invalid = tmp_path / "invalid.kova"
    refused = SOURCE.read_text().replace("assert(match refused", "over.drop()\n    assert(match refused")
    local = (ROOT / "tests/fixtures/m7/not_send.kova").read_text().replace("TaskMgr", "LimitMgr")
    for program, error in [(refused, "E0208"), (local, "E0905")]:
        invalid.write_text(program)
        result = subprocess.run(
            [KOVA, "check", invalid], cwd=ROOT, capture_output=True, text=True, timeout=180,
        )
        assert result.returncode != 0
        assert error in result.stdout + result.stderr, result.stdout + result.stderr
