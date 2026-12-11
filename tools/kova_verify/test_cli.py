"""Build and test keel-verify with python3 tools/kova_verify/test_cli.py path/to/kova."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


CONTRACT = """\
package verify_smoke

@pure
fn in_range(x: i64) -> bool { return x >= 0 && x < 100 }

@requires(in_range(x))
@ensures(result > old(x))
pub fn increment(x: i64) -> i64 {
    let mut cursor = 0
    @loop_invariant(cursor >= 0 && cursor <= x)
    while cursor < x { cursor += 1 }
    return BODY
}
"""


def main(compiler):
    root = Path(__file__).resolve().parents[2]
    verifier = compiler.with_name("keel-verify")
    z3 = os.environ.get("Z3_BIN") or shutil.which("z3")
    if z3 is None:
        raise SystemExit("Set Z3_BIN or put z3 on PATH")
    subprocess.run(
        [compiler, "build", "tools/kova_verify/main.kova", "-o", verifier],
        cwd=root, check=True, timeout=180,
    )

    with tempfile.TemporaryDirectory(prefix="keel-verify-test-") as directory:
        scratch = Path(directory)
        for body, status, verdict in (("cursor + 1", 0, "PROVED"), ("cursor", 1, "REFUTED")):
            source = scratch / f"{verdict.lower()}.kova"
            receipt = scratch / f"{verdict.lower()}.json"
            source.write_text(CONTRACT.replace("BODY", body), encoding="utf-8")
            result = subprocess.run(
                [verifier, "verify", source, f"--emit-receipt={receipt}"],
                env={**os.environ, "KOVA_BIN": str(compiler), "Z3_BIN": z3, "TMPDIR": directory},
                capture_output=True, text=True, timeout=90,
            )
            assert result.returncode == status, (result.returncode, result.stdout, result.stderr)
            report, = json.loads(receipt.read_text(encoding="utf-8"))["functions"]
            assert report["qualified_name"].endswith(".increment"), report
            assert report["verdict"] == verdict and report["total_vcs"] > 0, report
            assert report["pre"] == ["in_range(x)"], report
            assert report["post"] == ["result > old(x)"], report
            if verdict == "PROVED":
                assert report["discharged_vcs"] == report["total_vcs"], report
            else:
                assert report["counterexample_model"], report
            print(f"{verdict} {report['qualified_name']}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    main(Path(sys.argv[1]).resolve())
