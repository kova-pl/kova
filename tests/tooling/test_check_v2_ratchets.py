"""Unit tests for scripts/check_v2_ratchets.py."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from scripts import check_v2_ratchets as ratchets

REPO_ROOT = Path(__file__).resolve().parents[2]
HEAD_SHA = "a" * 40
REQUIRED_RECEIPTS = (
    "r04_immutable_publication.json",
    "r05_request_lifecycle.json",
    "r06_query_soundness.json",
    "r07_indexed_metadata.json",
    "r08_pir_schema.json",
    "r10_proof_diagnostics.json",
    "r11_ct_confinement.json",
    "r12_runner_isolation.json",
    "r13_release_qualification.json",
)


def _write_passing_audit_script(path: Path) -> None:
    path.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "print('compiler memory hygiene: DomainBytes.try_with_capacity=0/0, "
        "DomainVec_owned_escape=0/0, ArenaMgr.unbounded=0/0, Domain_destroy=0/0, "
        "driver_raw_host_close=0/0, non_host_raw_host_close=0/20')\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )


def _init_git_repo(root: Path) -> str:
    env = {
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True, env=env)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True, env=env)
    subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", "init"], check=True, env=env)
    return subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
    ).strip()


def _write_receipts(receipts_dir: Path, head_sha: str, **overrides) -> None:
    receipts_dir.mkdir(parents=True, exist_ok=True)
    for name in REQUIRED_RECEIPTS:
        payload = {
            "passed": True,
            "verdict": "PASS",
            "command": f"python3 -m unittest {name}",
            "exit_code": 0,
            "passed_tests": 1,
            "head_sha": head_sha,
        }
        payload.update(overrides)
        (receipts_dir / name).write_text(json.dumps(payload), encoding="utf-8")


def _make_clean_repo(root: Path, receipts_dir: Path | None = None) -> str:
    (root / "compiler/diagnostics").mkdir(parents=True)
    (root / "compiler/ct_jit/worker").mkdir(parents=True)
    (root / "scripts").mkdir(parents=True)
    (root / "tests/tooling").mkdir(parents=True)
    (root / ".github/workflows").mkdir(parents=True)

    (root / "compiler/daemon_session.kova").write_text("// ok\n", encoding="utf-8")
    (root / "compiler/daemon_scheduler.kova").write_text("// ok\n", encoding="utf-8")
    (root / "compiler/daemon_worker.kova").write_text("// ok\n", encoding="utf-8")
    (root / "compiler/diagnostics/registry.kova").write_text("// ok\n", encoding="utf-8")
    (root / "compiler/ct_jit/protocol.kova").write_text(
        'pub const PROTO: str = "CTJ2"\n', encoding="utf-8"
    )
    proj_lines = "\n".join(f"pub struct {name} {{}}" for name in ratchets.SEMANTIC_PROJECTIONS)
    (root / "compiler/projections.kova").write_text(proj_lines + "\n", encoding="utf-8")
    (root / "compiler/ct_jit/worker/ct_worker.kova").write_text(
        "import x.isa.exec_mem\n", encoding="utf-8"
    )
    for script in (
        "audit_stage1_boundaries.py",
        "check_compiler_mem_hygiene.py",
        "audit_isa_boundaries.py",
        "check_diagnostic_registry.py",
    ):
        _write_passing_audit_script(root / "scripts" / script)

    (root / ".github/workflows/nightly.yml").write_text(
        "inputs:\n  bootstrap_checkpoint:\n    type: boolean\n  expected_sha:\n    type: string\n",
        encoding="utf-8",
    )
    (root / "bootstrap.lock").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "stage0_version": "v0.0.0-nightly.202701011435",
                "channel": "preview",
                "native_abi_version": 1,
                "artifacts": {
                    target: {
                        "url": f"https://example.com/{target}.tar.gz",
                        "sha256": "0" * 64,
                    }
                    for target in ("linux-aarch64", "linux-x86_64", "macos-arm64", "windows-x86_64")
                },
            }
        ),
        encoding="utf-8",
    )
    head_sha = _init_git_repo(root)
    if receipts_dir is not None:
        _write_receipts(receipts_dir, head_sha)
    return head_sha


class CheckV2RatchetsTests(unittest.TestCase):
    def test_clean_fixture_passes_enforce_mode_with_verified_receipts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            receipts = Path(tmp) / "receipts"
            head_sha = _make_clean_repo(root, receipts)
            report = ratchets.run_ratchets(root, mode="enforce", receipts_dir=receipts, head_sha=head_sha)
            self.assertEqual(report["summary"]["total"], 13)
            self.assertTrue(report["passed"], report)
            self.assertEqual(report["summary"]["failed"], 0)
            self.assertEqual(report["summary"]["passed_clean"], 13)

            # Reject bare {"passed": true} receipts lacking structured evidence.
            for name in REQUIRED_RECEIPTS:
                (receipts / name).write_text(
                    json.dumps({"passed": True, "head_sha": head_sha}), encoding="utf-8"
                )
            bare_report = ratchets.run_ratchets(root, mode="enforce", receipts_dir=receipts)
            self.assertFalse(bare_report["passed"])
            for item in bare_report["ratchets"]:
                if item["id"] in {"R04", "R05", "R06", "R07", "R08", "R10", "R11", "R12", "R13"}:
                    self.assertFalse(item["passed"])

            # Reject receipts bound to a different SHA even when --head-sha is omitted.
            _write_receipts(receipts, "b" * 40)
            stale_report = ratchets.run_ratchets(root, mode="enforce", receipts_dir=receipts)
            self.assertFalse(stale_report["passed"])

            # Reject forged --head-sha disagreeing with git rev-parse HEAD.
            _write_receipts(receipts, "c" * 40)
            forged_report = ratchets.run_ratchets(root, mode="enforce", receipts_dir=receipts, head_sha="c" * 40)
            self.assertFalse(forged_report["passed"])

    def test_enforce_fails_closed_on_non_git_dir_even_with_head_sha(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "non_git_repo"
            receipts = Path(tmp) / "receipts"
            _make_clean_repo(root, receipts)
            # Remove .git so HEAD cannot be independently resolved.
            import shutil
            shutil.rmtree(root / ".git")
            _write_receipts(receipts, HEAD_SHA)
            report = ratchets.run_ratchets(
                root, mode="enforce", only={"R04"}, receipts_dir=receipts, head_sha=HEAD_SHA
            )
            self.assertFalse(report["passed"])
            self.assertIn("cannot resolve repository HEAD SHA", report["ratchets"][0]["violations"][0])

    def test_enforce_fails_closed_without_receipts_even_if_placeholder_files_exist(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            _make_clean_repo(root, receipts_dir=None)
            (root / "tests/tooling/test_cbpir_schema_parity.py").write_text("# empty\n", encoding="utf-8")
            report = ratchets.run_ratchets(root, mode="enforce")
            self.assertFalse(report["passed"])
            by_id = {item["id"]: item for item in report["ratchets"]}
            for rid in ("R04", "R05", "R06", "R07", "R08", "R10", "R11", "R12", "R13"):
                with self.subTest(ratchet=rid):
                    self.assertFalse(by_id[rid]["passed"])

    def test_enforce_rejects_comments_masquerading_as_ctj2_and_projections(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            receipts = Path(tmp) / "receipts"
            head_sha = _make_clean_repo(root, receipts)
            (root / "compiler/ct_jit/protocol.kova").write_text("// CTJ2 placeholder\n", encoding="utf-8")
            (root / "compiler/projections.kova").write_text(
                "/* " + " ".join(ratchets.SEMANTIC_PROJECTIONS) + " */\n",
                encoding="utf-8",
            )
            report = ratchets.run_ratchets(root, mode="enforce", receipts_dir=receipts, head_sha=head_sha)
            by_id = {item["id"]: item for item in report["ratchets"]}
            self.assertFalse(by_id["R06"]["passed"])
            self.assertFalse(by_id["R11"]["passed"])

    def test_r07_excludes_local_query_clone_pkg_exports_and_unrelated_merge_from(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            receipts = Path(tmp) / "receipts"
            head_sha = _make_clean_repo(root, receipts)
            (root / "compiler/kova_query_model.kova").write_text(
                "pub fn query_clone_pkg_exports(src: PkgExports) -> PkgExports {\n"
                "    let mut copy = PkgExports.new(src.pkg_name)\n"
                "    copy.merge_from(src)\n"
                "    return copy\n"
                "}\n"
                "fn unrelated(mut env: CustomEnv, other: CustomEnv) {\n"
                "    env.merge_from(other)\n"
                "}\n",
                encoding="utf-8",
            )
            report = ratchets.run_ratchets(root, mode="enforce", only={"R07"}, receipts_dir=receipts, head_sha=head_sha)
            self.assertTrue(report["passed"], report)
            self.assertEqual(report["ratchets"][0]["metrics"]["pkg_exports_merge_from"], 0)

    def test_r01_r03_r09_propagate_real_audit_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            _make_clean_repo(root)
            for name in ("audit_stage1_boundaries.py", "check_compiler_mem_hygiene.py", "audit_isa_boundaries.py"):
                (root / "scripts" / name).write_text("import sys; sys.exit(1)\n", encoding="utf-8")
            report = ratchets.run_ratchets(root, mode="enforce", only={"R01", "R03", "R09"})
            for item in report["ratchets"]:
                with self.subTest(ratchet=item["id"]):
                    self.assertFalse(item["passed"])

    def test_r13_uses_bootstrap_lock_validator_and_rejects_empty_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            receipts = Path(tmp) / "receipts"
            head_sha = _make_clean_repo(root, receipts)
            (root / "bootstrap.lock").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "stage0_version": "v0.0.0-nightly.202701011435",
                        "channel": "preview",
                        "native_abi_version": 1,
                        "artifacts": {
                            "linux-aarch64": {},
                            "linux-x86_64": {},
                            "macos-arm64": {},
                            "windows-x86_64": {},
                        },
                    }
                ),
                encoding="utf-8",
            )
            report = ratchets.run_ratchets(root, mode="enforce", only={"R13"}, receipts_dir=receipts, head_sha=head_sha)
            self.assertFalse(report["passed"])
            self.assertFalse(report["ratchets"][0]["metrics"]["bootstrap_lock_valid"])

    def test_r02_enforces_sdd06_ceiling_and_base_ref(self):
        report = ratchets.run_ratchets(REPO_ROOT, mode="baseline", only={"R02"})
        r02 = report["ratchets"][0]
        self.assertEqual(r02["limits"]["max_root_kova_files"], 228)
        self.assertEqual(r02["limits"]["max_root_kova_loc"], 216212)
        # Current cd2126bfb tree exceeds 216,212 LOC, so R02 surfaces the real delta.
        self.assertFalse(r02["passed"])

        # Enforce mode keeps min(fixed_ceiling, base_ref) so a looser base never bypasses §10.2.
        r02_enforce = ratchets.run_ratchets(REPO_ROOT, mode="enforce", only={"R02"}, base_ref="HEAD")
        self.assertFalse(r02_enforce["passed"])
        self.assertEqual(r02_enforce["ratchets"][0]["limits"]["max_root_kova_loc"], 216212)
        self.assertTrue(r02_enforce["ratchets"][0]["metrics"]["over_fixed_ceiling"])

        proc = subprocess.run(
            [sys.executable, "-B", "scripts/check_v2_ratchets.py", "--mode", "baseline", "--base-ref", "HEAD", "--json"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["summary"]["total"], 13)
        self.assertTrue(payload["passed"])
        r02_base = next(r for r in payload["ratchets"] if r["id"] == "R02")
        self.assertEqual(r02_base["status"], "baseline")
        self.assertTrue(r02_base["metrics"]["over_fixed_ceiling"])

    def test_repo_enforce_mode_reports_expected_debt(self):
        report = ratchets.run_ratchets(REPO_ROOT, mode="enforce")
        self.assertFalse(report["passed"])
        failed_ids = {item["id"] for item in report["ratchets"] if not item["passed"]}
        self.assertTrue({"R02", "R03", "R07", "R11", "R12", "R13"}.issubset(failed_ids))


if __name__ == "__main__":
    unittest.main()
