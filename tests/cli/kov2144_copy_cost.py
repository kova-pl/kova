"""KOV-2144. Compare static site facts, actual lowering and runtime separately."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


FIXTURES = Path(__file__).resolve().parents[1] / "stage1_conformance"
SOURCE = FIXTURES / "kov2144_copy_cost.kova"
DROPS = FIXTURES / "kov2149_copy_snapshot.kova"
MIB = 1 << 20


def invoke(*args, status=0, threshold=64):
    env = dict(os.environ, KOVA_COPY_THRESHOLD_BYTES=str(threshold))
    result = subprocess.run([sys.argv[1], *args], env=env, text=True, capture_output=True)
    assert result.returncode == status, (args, result.returncode, result.stdout, result.stderr)
    return result.stdout


def query(*options, source=SOURCE):
    return json.loads(invoke("query", "--copy-costs", "--file", source, "--json", *options))


def facts(report):
    keys = ("file", "line", "col", "tok_start", "tok_end", "site", "subject",
            "repetition", "count", "backend_materialization", "passing")
    return [tuple(row[k] for k in keys) for row in report["sites"]]


def test_query():
    baseline = query("--pointer-width=64")
    narrow = query("--pointer-width=32")
    quiet = query("--threshold=1048577")
    assert baseline["pointer_width"] == 64 and narrow["pointer_width"] == 32
    assert facts(baseline) == facts(narrow) == facts(quiet)
    assert not any("code" in row for row in quiet["sites"])
    rows = baseline["sites"]
    assert [(a["logical_bytes"], b["logical_bytes"]) for a, b in zip(rows, narrow["sites"])
            if a["logical_bytes"] != b["logical_bytes"]] == [(32, 16)]
    assert all(r["line"] > 0 and r["col"] > 0 and r["tok_start"] < r["tok_end"] for r in rows)
    assert all(r["observed_traffic"] == "unmeasured" and r["observed_bytes"] is None
               and r["optimized_copy"] == "unknown" for r in rows)
    assert any(r["logical_bytes"] < 16 and not r["large"] for r in rows)
    large = [r for r in rows if r["large"]]
    # The repeat constructor shares a bit with COPY_SNAPSHOT but isn't a copy.
    assert len(large) == 3 and all(r["logical_bytes"] == MIB and r["code"] == "W1207" for r in large)
    assert [(r["repetition"], r["count"]) for r in large if r["site"] == "binding"] == [
        ("single", "1"), ("loop", "unknown")]
    assert any(r["site"] == "capture" and r["subject"] == "p"
               and r["backend_materialization"] == "closure_environment" for r in rows)
    assert any(r["subject"] == "indirect" and r["repetition"] == r["count"] == "unknown" for r in rows)
    assert any(r["subject"] == "first" and r["passing"] == "unknown" for r in rows)
    assert any(r["subject"] == "before" and r["backend_materialization"] == "cbpir_copy"
               and r["passing"] == "by_address_candidate" for r in rows)
    assert any(r["subject"] == "folded" and r["backend_materialization"] == "pass_by_address_candidate"
               for r in rows)
    text = invoke("query", "--copy-costs", "--file", SOURCE)
    for field in ("1048576 bytes by value (logical)", "repetition=loop count=unknown",
                  "backend_materialization=cbpir_copy", "observed_traffic=unmeasured"):
        assert field in text
    assert "move" not in text and "clone" not in text
    for invalid in ("--threshold=-1", "--pointer-width=128"):
        invoke("query", "--copy-costs", "--file", SOURCE, invalid, status=2)
    # Token and Vec stay Unique even when every Copy aggregate is in budget scope.
    owners = query("--threshold=0", source=DROPS)["sites"]
    assert owners and not any(r["subject"] in ("take", "moved", "moved_mut", "Vec.push") for r in owners)


def test_wrappers(root):
    path = root / "wrappers.kova"
    path.write_text("""package wrappers

fn consume(value: Option[[1048576]u8]) -> void {}
fn copies(a: Option[[1048576]u8], b: Result[[1048576]u8, u8], c: MaybeUninit[[1048576]u8]) {
    let x = a
    let y = b
    let z = c
    consume(x)
}
""")
    rows = query(source=path)["sites"]
    assert [(r["site"], r["logical_bytes"]) for r in rows] == [
        ("binding", MIB + 1), ("binding", MIB + 2), ("binding", MIB), ("argument", MIB + 1)]
    assert all(r["code"] == "W1207" and r["passing"] == "unknown" for r in rows)
    assert rows[-1]["backend_materialization"] != "pass_by_address_candidate"
    report = json.loads(invoke("lint", path, "--perf-hints", "--no-baseline", "--format=json"))
    assert sum(w["code"] == "W1207" for w in report["warnings"]) == 4


def test_suppression(root):
    path = root / "allowed.kova"
    path.write_text(SOURCE.read_text().replace(
        "fn repeated(", '@allow(W1207, reason: "deliberate snapshot")\nfn repeated('))
    rows = query(source=path)["sites"]
    assert [(r["site"], r["suppressed"], r.get("code")) for r in rows if r["large"]] == [
        ("binding", True, None), ("binding", True, None), ("argument", False, "W1207")]
    report = json.loads(invoke("lint", path, "--perf-hints", "--no-baseline", "--format=json"))
    assert len([w for w in report["warnings"] if w["code"] == "W1207"]) == 1


def test_range_suppression(root):
    path = root / "bounds.kova"
    path.write_text("""package bounds

fn bound(data: [64]u8) -> i64 { return 1 }
fn ranges(data: [64]u8) {
    @allow(W1207, reason: "both bounds")
    for i in bound(data)..bound(data) {}
    for j in 0..2 {
        @allow(W1207, reason: "nested bounds")
        for k in bound(data)..bound(data) {}
    }
}
""")
    rows = query(source=path)["sites"]
    assert all(r["subject"] == "bound" and r["large"] and r["suppressed"] and "code" not in r
               for r in rows)
    assert [(r["repetition"], r["count"]) for r in rows] == [
        ("single", "1"), ("single", "1"), ("loop", "unknown"), ("loop", "unknown")]
    invoke("lint", path, "--perf-hints", "--no-baseline", "--deny-warnings")


def test_policy(root):
    original = SOURCE.read_bytes()
    reference = None
    for level, flags, threshold, status in (
        (0, (), 64, 0),
        (2, ("--deny-warnings",), MIB + 1, 0),
        (2, ("--deny-warnings",), MIB, 1),
        (0, ("--preset=strict",), 24, 1),
    ):
        lint = json.loads(invoke("lint", SOURCE, "--perf-hints", "--no-baseline", "--format=json",
                                 *flags, threshold=threshold, status=status))
        warnings = [w for w in lint["warnings"] if w["code"] == "W1207"]
        assert not lint["errors"] and lint["applied_fixes"] == 0
        assert len(warnings) == sum(r["large"] for r in query("--threshold=" + str(threshold))["sites"])
        assert all(w["denied"] == ("--preset=strict" in flags) for w in warnings)
        assert SOURCE.read_bytes() == original
        # Byte parity includes resolved function targets, snapshots and ownership operations.
        for target in ((), ("--target=wasm32-unknown-unknown",)):
            pir = root / "entry.pir"
            if pir.exists():
                pir.unlink()
            invoke("check", SOURCE, *target, "--emit-cbpir", pir, threshold=threshold)
            data = pir.read_bytes()
            if reference is None:
                reference = data
            assert data and data == reference
        opt = "--opt=" + str(level)
        assert invoke("run", SOURCE, opt, threshold=threshold).strip() == "snapshot=41 before=42 after=99"
        # KOV-2149 asserts exact drops on both normal and early-return paths.
        invoke("run", DROPS, opt, threshold=threshold)


def test_backend(root):
    bodies = []
    for level in (0, 2):
        path = root / ("folded%d.ll" % level)
        invoke("build", SOURCE, "--backend=llvm", "--opt=" + str(level), "--emit-llvm", "-o", path)
        ir = path.read_text()
        match = re.search(r"^(define [^\n]*@kova_fn_kov2144_copy_cost__folded\()([^\n]*)\{\n(.*?)^\}",
                          ir, re.M | re.S)
        assert match, "missing folded definition"
        # The package ABI passes Wide directly, local calls may borrow it.
        expected = "%struct.Wide " if "weak_odr" in match[1] else "ptr "
        assert match[2].startswith(expected), match[0]
        bodies.append(match[3])
    assert "alloca %struct.Wide" in bodies[0] and "store %struct.Wide" in bodies[0]
    assert not re.search(r"alloca|store |llvm\.mem(cpy|move)", bodies[1]), bodies[1]


if __name__ == "__main__":
    test_query()
    with tempfile.TemporaryDirectory() as tmp:
        test_wrappers(Path(tmp))
        test_suppression(Path(tmp))
        test_range_suppression(Path(tmp))
        test_backend(Path(tmp))
        test_policy(Path(tmp))
