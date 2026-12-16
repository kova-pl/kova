"""Regression for losing the entire typed main body at 129 expression nodes."""
import os
from pathlib import Path
import subprocess

import pytest


@pytest.mark.parametrize("terms", [63, 64, 65, 127, 128, 129, 512])
def test_growing_capture_survives_frontend_release(tmp_path, terms):
    # 2 * terms - 1 nodes straddle the old 128-node limit. A nonzero result
    # avoids accepting a truncated return of zero for multiples of 256.
    expression = "+".join(["1"] * (terms - 1)) + f"-{terms - 43}"
    source = tmp_path / "main.kova"
    source.write_text(f"fn main() -> i64 {{ return {expression} }}\n", encoding="utf-8")
    compiler = Path(os.environ.get("KOVA_BIN", "build/kova")).resolve()
    exe = tmp_path / "out"
    result = subprocess.run(
        [compiler, "build", source, "--opt=0", "--backend=llvm", "--verify-llvm", "-o", exe],
        env=dict(os.environ, KOVA_PIR_PIPELINE="1", KOVA_STAGE_MEM_TRACE="1",
                 KEEL_FRONTEND_CACHE="0", KEEL_CGU_CACHE="0",
                 KEEL_GLOBAL_CACHE_DIR=str(tmp_path / "cache")),
        text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=90,
    )
    trace = result.stdout
    assert result.returncode == 0, trace
    stages = ["v2_typed_hir", "v2_verified_pir", "v2_frontend_released", "v2_llvm_emit"]
    positions = [trace.find(f"kova stage memory: {stage} ") for stage in stages]
    assert -1 not in positions and positions == sorted(positions), trace
    assert subprocess.run([exe], timeout=10).returncode == 42
