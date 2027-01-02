"""Run with KOVA_BIN pointing to the rebuilt compiler and Z3 on PATH."""
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile

KOVA = Path(os.environ["KOVA_BIN"]).resolve()
SAMPLE = """package sample
@ensures(result == 0)
pub fn safe(x: i64) -> i64 { return x - x }
@ensures(result == 0)
pub fn other(y: i64) -> i64 { return y - y }
fn main() {}
"""
ENTRY = """package sample
@requires(x < 100)
fn inc(x: i64) -> i64 { return x + 1 }
pub fn caller() -> i64 { return inc(5) }
fn main() {}
"""
LIVE = "--use-verified-facts=live"
REORDERED = SAMPLE.replace("package sample\n", "package sample\nfn unrelated() -> i64 { return 42 }\n", 1)


class Project:
    def __init__(self, root):
        self.root = root
        self.src = root / "sample.kova"
        self.facts = root / "facts.json"
        self.receipt = root / "receipt.json"
        self.src.write_text(SAMPLE)

    def run(self, *args, store="proofs", expected=0, **env):
        settings = dict(os.environ, KOVA_VERIFY_CACHE_DIR=str(self.root / store),
                        KOVA_GLOBAL_CACHE_DIR=str(self.root / "cache"))
        settings.update(env)
        proc = subprocess.run([KOVA, *args], env=settings, capture_output=True,
                              text=True, timeout=240)
        assert proc.returncode == expected, (args, proc.returncode, proc.stdout[-1500:], proc.stderr[-1500:])
        return proc

    def verify(self, *args, **opts):
        proc = self.run("verify", "--json", "--fn", "safe", *args, self.src, **opts)
        return json.loads(proc.stdout)

    def build(self, *args, elided, counts=None, **opts):
        # Force a fresh output while reusing the same package and cache. Check
        # both the admission log and the flags actually consumed by CBPIR.
        output = self.root / "sample.ll"
        output.unlink(missing_ok=True)
        proc = self.run("build", "--release", "--prove-stats", "--emit-llvm",
                        *args, "-o", output, self.src, **opts)
        log = proc.stderr
        sites = re.findall(r"pco-site: function=(\w+) vc=(\w+) site=(\w+)", log)
        assert len(set(sites)) == len(sites) == elided, log
        assert f"prove-stats: traps_eliminated={elided} bounds=0 overflow={elided}\n" in log, log
        if counts is not None:
            solved, reused, retained = counts
            assert f"pco-solver: solved={solved} reused={reused} retained={retained}\n" in log, log
        return set(sites), output.read_text(), log


def reuse(project):
    report = project.verify("--emit-facts", project.facts, "--emit-receipt", project.receipt)
    assert report["status"] == "proved"
    telemetry = report["solver_telemetry"]
    assert telemetry["launched"] == telemetry["completed"] == 2
    assert telemetry["admission_solved"] == telemetry["admission_reused"] == 0
    coverage = report["targets"][0]["coverage"]
    for dimension in ("functional", "runtime_safety"):
        assert coverage[dimension]["verdict"] == "proved"
        assert coverage[dimension]["expected"] == coverage[dimension]["discharged"] == 1
    (function,) = json.loads(project.facts.read_text())["functions"]
    (fact,) = function["facts"]
    identity = function["function_identity"], fact["vc_key"], fact["site_key"]
    assert all(re.fullmatch("[0-9a-f]{64}", key) for key in identity)

    plain, _, _ = project.build(elided=1, counts=(0, 2, 1))
    assert plain == {identity}
    live, _, _ = project.build(LIVE, elided=2, counts=(2, 2, 0))
    assert plain < live
    warm, _, _ = project.build(LIVE, elided=2, counts=(0, 4, 0))
    assert live == warm
    return identity, live, fact["target_id"]


def one_solver_batch(project):
    z3 = shutil.which("z3")
    assert z3 is not None
    transcript = project.root / "solver.stdin"
    wrapper = project.root / "z3-traced"
    executable = shlex.quote(z3)
    capture = shlex.quote(str(transcript))
    wrapper.write_text(
        "#!/bin/sh\n"
        f'for arg in "$@"; do if [ "$arg" = "-in" ]; then tee -a {capture} | {executable} "$@"; exit $?; fi; done\n'
        f'exec {executable} "$@"\n'
    )
    wrapper.chmod(0o700)
    report = project.verify("--solver", wrapper, store="traced")
    assert report["status"] == "proved"
    assert report["solver_telemetry"]["admission_solved"] == 0
    assert transcript.read_text().count("(check-sat)") == report["solver_telemetry"]["launched"] == 2
    warm = project.verify("--solver", wrapper, store="traced")
    assert warm["function_cache_hits"] == 1
    assert warm["receipt_digest"] == report["receipt_digest"]
    assert warm["solver_telemetry"]["launched"] == warm["solver_telemetry"]["admission_solved"] == 0
    assert transcript.read_text().count("(check-sat)") == 2


def invalidation(project, identity, live, target):
    project.src.write_text(SAMPLE.replace("x - x", "x - 1"))
    edited, _, _ = project.build(elided=1, counts=(0, 2, 1))
    assert edited == live - {identity}
    project.src.write_text(SAMPLE)
    restored, _, _ = project.build(elided=2, counts=(0, 4, 0))
    assert restored == live
    other = "x86_64-apple-darwin" if target.startswith("aarch64") else "aarch64-apple-darwin"
    project.build("--target", other, elided=0, counts=(0, 0, 2))
    project.build(elided=0, counts=(0, 0, 2), KOVA_REQUIRE_TYPE_OPENNESS="1")
    original, _, _ = project.build(elided=2, counts=(0, 4, 0))
    assert original == live


def allocation_order(project, live):
    project.src.write_text(REORDERED)
    shifted, _, _ = project.build("--opt=0", elided=2, counts=(0, 4, 0))
    assert shifted == live
    project.src.write_text(SAMPLE)


def no_authority(project):
    # Opt level zero preserves the overflow intrinsic even for x - x.
    _, ir, log = project.build("--opt=0", LIVE, elided=0, Z3_BIN=str(project.root / "absent"))
    assert "solver unavailable" in log and ir.count("call { i64, i1 } @llvm.ssub.with.overflow") == 2
    _, ir, log = project.build("--opt=0", f"--use-verified-facts={project.facts}", elided=0)
    assert "unvalidated JSON ignored" in log and "llvm.ssub.with.overflow" in ir

    # Check a real, fresh receipt in a separate store. A subsequent live
    # build must still solve every obligation, including the selected one.
    for store, args in (("emit", ["--emit-only"]), ("check", ["--check-receipt", project.receipt])):
        facts = project.root / f"{store}.json"
        if store == "emit":
            report = project.verify(*args, "--emit-facts", facts, store=store)
            assert json.loads(facts.read_text())["functions"] == []
        else:
            report = project.verify(*args, store=store)
            rejected = project.verify(*args, "--emit-facts", facts, store=store, expected=11)
            assert any("verified_fact_digest" in reason for reason in rejected["stale_reasons"])
            assert not facts.exists()
        assert report["receipt_fresh"] == (store == "check")
        assert report["solver_telemetry"]["admission_solved"] == 0
        assert report["solver_telemetry"]["admission_reused"] == 0
        project.build(elided=0, store=store)
        project.build(LIVE, elided=2, counts=(4, 0, 0), store=store)


def fabricated_snapshot(project):
    source = project.root / "fabricated.kova"
    source.write_text("""package fabricated
import stage1.kova_hir_model.{TypedHir}
import stage1.pir.pco_plan.{PcoContext, PcoEvidence}
import stage1.storage.map.{DomainMap}
import stage1.storage.vec.{DomainVec}
import stage1.verify.proof_admission.{AdmittedOperation, prepare_snapshot}

pub fn inject(hir: TypedHir, context: PcoContext, evidence: PcoEvidence) -> bool {
    let rows = DomainVec[AdmittedOperation].new()
    defer rows.drop()
    rows.push(AdmittedOperation { entry_digest: "fabricated", root: "", context: context,
        evidence: evidence, goal: "", predicate: "", fingerprint: "", line: 0, col: 0 })
    let attrs = DomainMap[String, String].new()
    defer attrs.drop()
    return prepare_snapshot(hir, rows, attrs)
}
""")
    proc = project.run("check", source, expected=1)
    assert "AdmittedOperation" in proc.stderr, proc.stderr


def conflict(project, identity, live):
    obs = project.root / "observation.json"
    obs.write_text(json.dumps({
        "schema": "kova.obs.verify.observation.v1", "observation_id": "overflow",
        "fact_id": "fn:" + identity[0], "build_id": "release1",
        "violation_observed": True, "premise_status": "satisfied", "in_proof_domain": True,
        "probe_complete": True, "coverage": "complete", "confidence": "high",
    }))
    args = ("verify", "reconcile", "--receipt", project.receipt,
            "--facts", project.facts, "--build-id", "release1", "--obs", obs, "--json")
    blocked = project.root / "blocked"
    blocked.write_text("not a directory")
    failure = project.run(*args, store="blocked/proofs", expected=2)
    assert "cannot persist proof quarantine" in failure.stderr
    receipt_only = ("verify", "reconcile", "--receipt", project.receipt,
                    "--build-id", "release1", "--obs", obs, "--json")
    unmapped = project.run(*receipt_only, store="unmapped", expected=2)
    assert "no matching compiler-owned operation records" in unmapped.stderr
    missing_digest = project.root / "missing-digest.json"
    legacy_receipt = json.loads(project.receipt.read_text())
    legacy_receipt.pop("verified_fact_digest", None)
    entries = legacy_receipt["tcb"]["trusted_entry_points"]
    entries[:] = [e for e in entries if (e.get("kind"), e.get("name")) !=
                  ("proof_service", "VerifiedFactTable")]
    missing_digest.write_text(json.dumps(legacy_receipt))
    project.run("verify", "reconcile", "--receipt", project.receipt,
                "--build-id", "release1", "--json")
    missing = project.run("verify", "reconcile", "--receipt", missing_digest,
                          "--build-id", "release1", "--obs", obs, "--json", expected=2)
    assert "cannot persist proof quarantine: receipt has no matching compiler-owned operation records" in missing.stderr
    project.facts.unlink()
    proc = project.run(*receipt_only, KOVA_NO_CACHE="1", expected=12)
    decision = json.loads(proc.stdout)["decisions"][0]
    assert decision["classification"] == "same_build_contradiction"
    assert decision["quarantine_triggered"]
    project.build("--opt=0", LIVE, elided=1, KEEL_NO_CACHE="1")
    for source in (SAMPLE, REORDERED):
        project.src.write_text(source)
        for args in ([], [LIVE]):
            sites, ir, _ = project.build("--opt=0", *args, elided=1)
            assert sites == live - {identity}
            assert ir.count("call { i64, i1 } @llvm.ssub.with.overflow") == 1
            assert "sub nsw i64" in ir


def entry(project):
    project.src.write_text(ENTRY)
    good, ir, _ = project.build(LIVE, elided=1)
    assert "add nsw i64" in ir and "llvm.sadd.with.overflow" not in ir
    project.src.write_text(ENTRY + "pub fn unrelated(x: i64) -> i64 { return x + 1 }\n")
    for args in ([], [LIVE]):
        mixed, ir, _ = project.build("--opt=0", *args, elided=1)
        assert mixed == good
        assert ir.count("call { i64, i1 } @llvm.sadd.with.overflow") == 1
    project.src.write_text(ENTRY.replace("inc(5)", "inc(101)"))
    for args in ([], [LIVE]):
        _, ir, _ = project.build(*args, elided=0)
        assert "llvm.sadd.with.overflow" in ir
    project.src.write_text(ENTRY)
    restored, _, _ = project.build(elided=1)
    assert restored == good
    project.src.write_text(ENTRY.replace("fn inc", "pub fn inc"))
    _, ir, _ = project.build(LIVE, elided=0, counts=(0, 0, 1))
    assert "llvm.sadd.with.overflow" in ir


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        project = Project(Path(tmp))
        identity, live, target = reuse(project)
        one_solver_batch(project)
        invalidation(project, identity, live, target)
        allocation_order(project, live)
        no_authority(project)
        fabricated_snapshot(project)
        conflict(project, identity, live)
        entry(project)
        print("FV-S5 CLI admission, invalidation, authority, conflict and entry checks passed")
