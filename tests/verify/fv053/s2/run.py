"""Compare native executions with proofs and isolate negative VCs."""
import json
import os
import re
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent
KOVA = os.environ["KOVA_BIN"]


def verify(path, *options, expected="proved"):
    cmd = [KOVA, "verify", "--json", *options, ROOT / path]
    run = subprocess.run(cmd, capture_output=True, timeout=240)
    assert run.returncode == (0 if expected == "proved" else 10), (cmd, run.stderr, run.stdout[1100:1700])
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

paths = verify("invariants/paths.kova", expected="failed")
assert failures(paths) == [
    ("siblings", "ctor_invariant_1"),
    ("siblings", "ctor_invariant_right_1"),
    ("siblings", "return_edge_invariant_right_1"),
    ("local_only", "ctor_invariant_1"),
]
assert any(v["goal"] == "return_edge_invariant_left_1" for v in paths)
recursive = verify("invariants/recursive.kova", expected="unknown")
assert "recursive_invariant_summary_missing" in recursive[0]["detail"]

# Exceed the declaration budget without relying on parser nesting limits.

with tempfile.TemporaryDirectory() as tmp:
    source = Path(tmp) / "budget.kova"
    source.write_text("package budget\n@invariant(self.n >= 0)\nstruct N0 { n: i64 }\n" +
                      "".join(f"struct N{i} {{ next: N{i-1} }}\n" for i in range(1, 258)) +
                      "@ensures(result == 1)\nfn depth257(x: N257) -> i64 { return 1 }\n")
    budget = verify(source, expected="unknown")
    assert "invariant_materialization_budget" in budget[0]["detail"]

differential("resources/cleanup_test.kova", "--unroll", "3")
manager = verify("resources/manager.kova", "--fn", "once")
for name in ("overflow_add", "memory_pop", "cleanup_order"):
    assert sum(v["goal"] == name for v in manager) == 2
for path in ("resources/unframed.kova", "resources/unsupported.kova"):
    unsupported = verify(path, expected="unknown")
    assert "incomplete_effect: unsupported_resource_manager" in unsupported[0]["detail"]
err = verify("resources/errdefer.kova", expected="failed")
assert failures(err) == [("error", "div_by_zero")]

differential("effects/havoc_test.kova")
changed = verify("effects/negative.kova", expected="failed")
assert failures(changed) == [("deferred_write", "ensures_1")]
rank = verify("../../fv_next_lang/guard_mutation.kova", expected="failed")
assert failures(rank) == [("stalled", "loop_termination_decreases")]

shrink = verify("effects/shrink.kova", expected="failed")
assert failures(shrink) == [("shrink", "index_bounds")], failures(shrink)

repeat = differential("places/repeat_test.kova")
for fn in ("empty", "repeated"):
    assert sum(v["function"] == fn and v["goal"] == "overflow_add" for v in repeat) == 1
trap = verify("places/repeat_trap.kova", expected="failed")
assert failures(trap) == [("empty_trap", "div_by_zero")], failures(trap)

unranked = verify("loops/unranked.kova", expected="unknown")
assert "loop has no decreases clause" in unranked[0]["detail"]
assert all(v["goal"] != "index_bounds" for v in unranked)


def solve(script):
    run = subprocess.run([os.environ.get("Z3_BIN", "z3"), "-in"], input=script,
                         capture_output=True, text=True, timeout=240, check=True)
    return run.stdout.splitlines()[0]


# Corrupt only the transition, leaving the obligation and all guards intact.
# Use the first pop (the nested frame) so the parent is a real registration.
with tempfile.TemporaryDirectory() as tmp:
    verify("resources/manager.kova", "--fn", "once", "--emit-smt2", tmp)
    scripts = [p.read_text() for p in Path(tmp).rglob("*.smt2")]
    # Overwrite the ambient slot instead of the newly pushed slot. Match
    # the inner store itself so SMT let-bindings remain intact.
    for goal, field in (("memory_pop", "handles"), ("cleanup_order", "generations")):
        vc = min((s for s in scripts if f"once::{goal}" in s), key=lambda s: s.count("(bvsub "))
        assert solve(vc) == "unsat"
        damaged, n = re.subn(rf"(\(store push_{field}_\d+ )push_depth_\d+", r"\g<1>(_ bv0 64)", vc)
        assert n == 1 and solve(damaged) == "sat", field

    verify("resources/cleanup_test.kova", "--fn", "snapshot", "--emit-smt2", tmp)
    scripts = [p.read_text() for p in Path(tmp).rglob("*.smt2")]
    for goal in ("once::cleanup_order", "snapshot::defer_order"):
        vc = min((s for s in scripts if goal in s), key=lambda s: s.count("(bvsub "))
        assert solve(vc) == "unsat"
        damaged, n = re.subn(r"\(bvsub push_depth_", "(bvadd push_depth_", vc, count=1)
        assert n == 1 and solve(damaged) == "sat", goal

unwind = verify("resources/unwind.kova", expected="failed")
assert failures(unwind) == [("trapped", "assert"), ("trapped", "div_by_zero")], failures(unwind)
