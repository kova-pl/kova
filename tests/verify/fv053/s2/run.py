"""Compare native executions with proofs and isolate negative VCs."""
import json
import os
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parent
KOVA = os.environ["KOVA_BIN"]


def verify(path, *options, expected="proved"):
    cmd = [KOVA, "verify", "--json", *options, ROOT / path]
    run = subprocess.run(cmd, capture_output=True, timeout=240)
    assert run.returncode == (0 if expected == "proved" else 10), (cmd, run.stderr, run.stdout[-1500:])
    report = json.loads(run.stdout)
    assert report["status"] == expected and report["results"], report
    return report["results"]


def differential(path, *options):
    subprocess.run([KOVA, "test", ROOT / path], timeout=240, check=True)
    results = verify(path, *options)
    assert all(v["goal_verdict"] == "proved" for v in results)
    return results


def failures(results):
    return [(v["function"], v["goal"]) for v in results if v["goal_verdict"] != "proved"]


differential("places/order_test.kova")
for target in ("wasm32-unknown-unknown", "aarch64-apple-darwin"):
    results = verify("places/traps.kova", "--target", target, expected="failed")
    assert failures(results) == [
        ("index_oob_before_rhs", "index_bounds_store"),
        ("negative_signed_index", "index_bounds"),
        ("u128_word_truncation", "index_bounds"),
    ], failures(results)
    assert any(v["goal"] == "div_by_zero" for v in results)

bounded = differential("loops/frontier_test.kova", "--unroll", "3")
assert all(v["proof_mode"] == "bounded" for v in bounded)
bad = verify("loops/negative.kova", "--unroll", "3", expected="failed")
assert failures(bad) == [("exceeds", "bounded_unroll_limit"), ("guard_traps", "div_by_zero")], failures(bad)
