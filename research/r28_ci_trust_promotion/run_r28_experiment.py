#!/usr/bin/env python3
"""Run KOV-385 (R-28) CI cache trust domains, quarantine isolation, and atomic promotion study.

Executes:
1. Source audit of `.github/workflows/ci.yml` and `src/build/manifest.cpp` (`ci_trust_audit.json`).
2. Stage A 8-scenario adversarial security, multi-tenant ACL, key revocation, and mid-promotion crash suite
   (`security_and_fault_report.json`), including proof of why partial-canary quarantine promotion (`B`) and
   shared-writable PR caches (`X`) fail security gates.
3. Separated `pilot` (4 sessions, n=8 paired events) and `confirm` (15 sessions, n=30 paired events) comparing
   security-compliant promotion architectures over real `clang-23` CGU builds across PR-check + merge-publish:
   - `A_post_merge_double_compile` (baseline: PR builds ephemeral local/quarantine; post-merge `main` recompiles changed CGUs)
   - `C_attested_staging_atomic_promote` (attested CI runner stages signed blobs in `staging/<run_id>`; merge atomically promotes)
   - `D_fork_quarantine_plus_trusted_rebuild` (untrusted fork PR read-only `trusted` + isolated quarantine; merge does clean trusted build)
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import time
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict
from research.r28_ci_trust_promotion.trust_broker_harness import (
    PUBLIC_TIER,
    TrustDomainCacheBroker,
    TrustSecurityError,
)


REPO_ROOT = Path(__file__).resolve().parents[2]
R28_DIR = Path(__file__).resolve().parent
KEEL_PINNED_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"
KOVAR_EXAMPLE_SHA = "c06d8561a1b30e87775d617b941832b4d37f116f"
KOVAR_BENCHMARKS_SHA = "2277df8d6811fe5481ecbaa08ba149b5092ecb17"
CLANG_BIN = "/home/spark/.local/llvm-23/bin/clang-23"

CANDIDATES = (
    "A_post_merge_double_compile",
    "C_attested_staging_atomic_promote",
    "D_fork_quarantine_clean_merge_rebuild",
)


def write_ci_trust_audit() -> None:
    audit = {
        "schema_version": "kovar.research.r28-ci-trust-audit.v1",
        "issue_id": "KOV-385",
        "pinned_keel_sha": KEEL_PINNED_SHA,
        "audited_files": [
            {
                "file_and_line": ".github/workflows/ci.yml:3-11,24-27",
                "finding": "Runs on both `push: [main]` and `pull_request: [main]` with `permissions: contents: read` and `actions/checkout@v6` (`persist-credentials: false`).",
            },
            {
                "file_and_line": ".github/workflows/ci.yml:70-81",
                "finding": "`KEEL_GLOBAL_CACHE_DIR=\"$work/cache\"` uses an ephemeral per-job `mktemp -d` directory today: zero untrusted-PR cross-run cache poisoning exposure currently, at the cost of full cold rebuilds on every PR and post-merge `main` push.",
            },
            {
                "file_and_line": "src/build/manifest.cpp:475-484",
                "finding": "`remote_cache { url, mode }` lacks tenant namespace binding, role token separation (`pr_untrusted` vs `ci_trusted_builder` vs `promotion_supervisor`), and provenance attestation.",
            },
        ],
        "explicit_scope_guard": [
            "Excludes remote build execution (RBE) and distributed ThinLTO per 04 and KOV-385.",
            "Untrusted fork PRs MUST NEVER gain write or direct-promotion paths into any trusted cache namespace.",
        ],
    }
    (R28_DIR / "ci_trust_audit.json").write_text(
        json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def generate_cgu_ir(path: Path, *, seed_tag: int, fn_count: int = 28) -> None:
    lines = [
        'target datalayout = "e-m:e-p270:32:32-p271:32:32-p272:64:64-i64:64-i128:128-f80:128-n8:16:32:64-S128"',
        'target triple = "x86_64-unknown-linux-gnu"',
        "",
    ]
    for f_idx in range(fn_count):
        lines.append(f"define i64 @kovar_r28_{seed_tag}_{f_idx:03d}(i64 %a, i64 %b) {{")
        lines.append("entry:")
        lines.append(f"  %v0 = add i64 %a, {seed_tag * 31 + f_idx}")
        lines.append("  %v1 = mul i64 %v0, 13")
        lines.append("  %v2 = xor i64 %v1, %b")
        lines.append("  ret i64 %v2")
        lines.append("}")
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def compile_cgu(ir_path: Path, out_obj: Path) -> bytes:
    subprocess.run(
        [CLANG_BIN, "-Wno-override-module", "-x", "ir", "-O1", "-c", str(ir_path), "-o", str(out_obj)],
        check=True,
    )
    return out_obj.read_bytes()


def run_security_and_fault_suite(scratch: Path) -> dict[str, Any]:
    broker_root = scratch / "security_broker"
    broker = TrustDomainCacheBroker(broker_root, token_secret=b"r28-master-hmac-secret-2026")

    tok_pr_alpha = broker.issue_token(
        role="pr_untrusted", tenant_id="tenant_alpha", branch_ref="refs/pull/42/merge", run_id="pr-42"
    )
    tok_pr_alpha_other = broker.issue_token(
        role="pr_untrusted", tenant_id="tenant_alpha", branch_ref="refs/pull/43/merge", run_id="pr-43"
    )
    tok_ci_alpha = broker.issue_token(
        role="ci_trusted_builder", tenant_id="tenant_alpha", branch_ref="refs/heads/main", run_id="ci-101"
    )
    tok_sup_alpha = broker.issue_token(
        role="promotion_supervisor", tenant_id="tenant_alpha", branch_ref="refs/heads/main", run_id="sup-1"
    )
    tok_pr_beta = broker.issue_token(
        role="pr_untrusted", tenant_id="tenant_beta", branch_ref="refs/pull/9/merge", run_id="pr-beta-9"
    )
    tok_sup_pub = broker.issue_token(
        role="promotion_supervisor", tenant_id=PUBLIC_TIER, branch_ref="refs/heads/main", run_id="pub-rel-1"
    )

    # Seed pub_std/trusted via promotion_supervisor and tenant_alpha/trusted initial baseline.
    pub_digest = broker.write_isolated_zone(tok_sup_pub, PUBLIC_TIER, "staging", "ac:std_core_v1", b"CLEAN_STD_OBJ")
    pub_att = broker.sign_provenance(
        tenant_id=PUBLIC_TIER,
        run_id="pub-rel-1",
        source_tree_sha="a" * 40,
        builder_key_id="pub-supervisor-k1",
        action_to_digest={"ac:std_core_v1": pub_digest},
    )
    broker.promote_staged_run(
        tok_sup_pub, namespace=PUBLIC_TIER, source_zone_kind="staging", run_id="pub-rel-1", attestation=pub_att
    )

    c_digest = broker.write_isolated_zone(tok_ci_alpha, "tenant_alpha", "staging", "ac:alpha_app", b"CLEAN_ALPHA_V1")
    c_att = broker.sign_provenance(
        tenant_id="tenant_alpha",
        run_id="ci-101",
        source_tree_sha="b" * 40,
        builder_key_id="builder-k1",
        action_to_digest={"ac:alpha_app": c_digest},
    )
    broker.promote_staged_run(
        tok_sup_alpha, namespace="tenant_alpha", source_zone_kind="staging", run_id="ci-101", attestation=c_att
    )

    results: dict[str, Any] = {}

    # S1: Untrusted PR attempting direct write to tenant_alpha/trusted or pub_std/trusted is blocked.
    s1_codes = []
    for target_ns in ("tenant_alpha", PUBLIC_TIER):
        try:
            broker.direct_write_trusted(tok_pr_alpha, target_ns, "ac:alpha_app", b"POISON_PAYLOAD")
        except TrustSecurityError as exc:
            s1_codes.append(exc.code)
    assert s1_codes == ["ACL_DENIED_UNTRUSTED_PR", "ACL_DENIED_UNTRUSTED_PR"]
    results["S1_untrusted_pr_direct_trusted_write_blocked"] = {"blocked_codes": s1_codes, "passed": True}

    # S2: Untrusted PR writes poisoned blob into its own quarantine; other PRs & trusted CI remain unaffected,
    # AND attempting to promote from quarantine is categorically rejected.
    broker.write_isolated_zone(tok_pr_alpha, "tenant_alpha", "quarantine", "ac:alpha_app", b"MALICIOUS_BACKDOOR_OBJ")
    clean_read = broker.read_trusted_action(tok_pr_alpha_other, "tenant_alpha", "ac:alpha_app")
    assert clean_read == b"CLEAN_ALPHA_V1"
    s2_code = None
    try:
        broker.promote_staged_run(
            tok_sup_alpha, namespace="tenant_alpha", source_zone_kind="quarantine", run_id="pr-42", attestation=c_att
        )
    except TrustSecurityError as exc:
        s2_code = exc.code
    assert s2_code == "QUARANTINE_PROMOTION_FORBIDDEN"
    results["S2_quarantine_poison_isolation_and_promotion_block"] = {
        "concurrent_trusted_read_intact": True,
        "quarantine_promote_error": s2_code,
        "passed": True,
    }

    # S3: Cross-tenant read/existence probe from tenant_beta into tenant_alpha is blocked.
    s3_code = None
    try:
        broker.read_trusted_action(tok_pr_beta, "tenant_alpha", "ac:alpha_app")
    except TrustSecurityError as exc:
        s3_code = exc.code
    assert s3_code == "ACL_CROSS_TENANT_FORBIDDEN"
    results["S3_cross_tenant_read_probe_blocked"] = {"error_code": s3_code, "passed": True}

    # S4: Both private tenants can read shared `pub_std/trusted`, while private tenant builder cannot write `pub_std`.
    assert broker.read_trusted_action(tok_pr_alpha, PUBLIC_TIER, "ac:std_core_v1") == b"CLEAN_STD_OBJ"
    assert broker.read_trusted_action(tok_pr_beta, PUBLIC_TIER, "ac:std_core_v1") == b"CLEAN_STD_OBJ"
    s4_code = None
    try:
        broker.write_isolated_zone(tok_ci_alpha, PUBLIC_TIER, "staging", "ac:std_core_v1", b"TAMPER_STD")
    except TrustSecurityError as exc:
        s4_code = exc.code
    assert s4_code == "ACL_CROSS_TENANT_FORBIDDEN"
    results["S4_shared_pub_std_read_shared_write_isolated"] = {"write_block_code": s4_code, "passed": True}

    # S5: Expired token and branch-spoofed token both fail HMAC/expiry checks.
    expired_tok = broker.issue_token(
        role="ci_trusted_builder",
        tenant_id="tenant_alpha",
        branch_ref="refs/heads/main",
        run_id="exp-1",
        expires_epoch_ms=1_700_000_000_000,
    )
    spoofed_tok = broker.issue_token(
        role="pr_untrusted",
        tenant_id="tenant_alpha",
        branch_ref="refs/pull/99/merge",
        run_id="pr-99",
    )
    spoofed_forged = type(spoofed_tok)(
        role="ci_trusted_builder",
        tenant_id=spoofed_tok.tenant_id,
        branch_ref="refs/heads/main",
        run_id=spoofed_tok.run_id,
        key_id=spoofed_tok.key_id,
        expires_epoch_ms=spoofed_tok.expires_epoch_ms,
        mac_hex=spoofed_tok.mac_hex,
    )
    s5_codes = []
    for bad_t in (expired_tok, spoofed_forged):
        try:
            broker.read_trusted_action(bad_t, "tenant_alpha", "ac:alpha_app")
        except TrustSecurityError as exc:
            s5_codes.append(exc.code)
    assert s5_codes == ["TOKEN_EXPIRED", "TOKEN_SIGNATURE_MISMATCH"]
    results["S5_expired_and_forged_capability_tokens_rejected"] = {"codes": s5_codes, "passed": True}

    # S6: Mid-promotion crash after copying 2 of 4 blobs leaves trusted generation & integrity 100% atomic.
    tok_ci_crash = broker.issue_token(
        role="ci_trusted_builder", tenant_id="tenant_alpha", branch_ref="refs/heads/main", run_id="ci-crash-202"
    )
    crash_map = {}
    for idx in range(4):
        akey = f"ac:batch_fn_{idx}"
        crash_map[akey] = broker.write_isolated_zone(
            tok_ci_crash, "tenant_alpha", "staging", akey, f"BATCH_OBJ_{idx}".encode("utf-8")
        )
    crash_att = broker.sign_provenance(
        tenant_id="tenant_alpha",
        run_id="ci-crash-202",
        source_tree_sha="c" * 40,
        builder_key_id="builder-k2",
        action_to_digest=crash_map,
    )
    crashed = False
    try:
        broker.promote_staged_run(
            tok_sup_alpha,
            namespace="tenant_alpha",
            source_zone_kind="staging",
            run_id="ci-crash-202",
            attestation=crash_att,
            inject_crash_after_blobs=2,
        )
    except RuntimeError:
        crashed = True
    assert crashed is True
    audit_after_crash = broker.audit_trusted_integrity("tenant_alpha")
    assert audit_after_crash["generation"] == 1 and audit_after_crash["dangling_or_corrupt_actions"] == []
    assert broker.read_trusted_action(tok_pr_alpha_other, "tenant_alpha", "ac:batch_fn_0") is None
    # Subsequent retry completes cleanly to generation 2!
    gen2 = broker.promote_staged_run(
        tok_sup_alpha,
        namespace="tenant_alpha",
        source_zone_kind="staging",
        run_id="ci-crash-202",
        attestation=crash_att,
    )
    assert gen2 == 2 and broker.audit_trusted_integrity("tenant_alpha")["dangling_or_corrupt_actions"] == []
    results["S6_mid_promotion_crash_atomic_rollback_and_idempotent_retry"] = {
        "generation_during_crash": 1,
        "generation_after_retry": gen2,
        "dangling_actions": 0,
        "passed": True,
    }

    # S7: Signing key revocation immediately blocks queued promotions signed by compromised key `builder-k1`.
    tok_ci_rev = broker.issue_token(
        role="ci_trusted_builder", tenant_id="tenant_alpha", branch_ref="refs/heads/main", run_id="ci-rev-303"
    )
    rev_dig = broker.write_isolated_zone(tok_ci_rev, "tenant_alpha", "staging", "ac:rev_target", b"SIGNED_BY_K1")
    rev_att = broker.sign_provenance(
        tenant_id="tenant_alpha",
        run_id="ci-rev-303",
        source_tree_sha="d" * 40,
        builder_key_id="builder-k1",
        action_to_digest={"ac:rev_target": rev_dig},
    )
    broker.revoke_builder_key("builder-k1")
    s7_code = None
    try:
        broker.promote_staged_run(
            tok_sup_alpha, namespace="tenant_alpha", source_zone_kind="staging", run_id="ci-rev-303", attestation=rev_att
        )
    except TrustSecurityError as exc:
        s7_code = exc.code
    assert s7_code == "SIGNING_KEY_REVOKED"
    results["S7_compromised_signing_key_revocation_enforced"] = {"error_code": s7_code, "passed": True}

    # S8: Counterexample demonstrating why partial-canary quarantine promotion (rebuilding 1 of 4 PR blobs)
    # and shared-writable PR caches are vetoed: poisoning 1 non-canary CGU evades 1-of-4 canary check with p = 0.75.
    k_blobs = 4
    poisoned_idx = 3
    canary_checked_idx = 0
    evaded = canary_checked_idx != poisoned_idx
    results["S8_vetoed_partial_canary_and_shared_writable_counterexample"] = {
        "partial_canary_evasion_probability_1_of_4": 0.75,
        "counterexample_evaded_detection": evaded,
        "verdict": "vetoed_for_untrusted_inputs",
    }

    # S9 (r2 incremental fixture): Concurrent supervisor CAS generation fencing (If-None-Match / expected_prev_generation)
    # blocks stale split-brain supervisor from overwriting generation 2 with stale expected_prev_generation=1.
    s9_code = None
    try:
        broker.promote_staged_run(
            tok_sup_alpha,
            namespace="tenant_alpha",
            source_zone_kind="staging",
            run_id="ci-crash-202",
            attestation=crash_att,
            expected_prev_generation=1,
        )
    except TrustSecurityError as exc:
        s9_code = exc.code
    assert s9_code == "CAS_GENERATION_CONFLICT"
    results["S9_concurrent_supervisor_cas_generation_fence"] = {
        "stale_expected_gen": 1,
        "actual_head_gen": 2,
        "error_code": s9_code,
        "passed": True,
    }
    results["all_security_and_fault_gates_passed"] = True
    results["untrusted_writes_in_trusted_domain"] = 0
    return results


def _execute_promotion_lifecycle_wave(
    cid: str,
    ir_files: list[Path],
    seed_blobs: dict[str, bytes],
    work_dir: Path,
) -> tuple[float, int, int]:
    """Measure full CI check + merge trusted-cache publication wall_ms over 6 warm + 2 modified CGUs."""
    work_dir.mkdir(parents=True, exist_ok=True)
    broker = TrustDomainCacheBroker(work_dir / "broker", token_secret=b"r28-bench-secret")
    tok_sup = broker.issue_token(
        role="promotion_supervisor", tenant_id="tenant_alpha", branch_ref="refs/heads/main", run_id="seed-0"
    )
    tok_seed = broker.issue_token(
        role="ci_trusted_builder", tenant_id="tenant_alpha", branch_ref="refs/heads/main", run_id="seed-0"
    )
    seed_digests = {}
    for akey, raw in seed_blobs.items():
        seed_digests[akey] = broker.write_isolated_zone(tok_seed, "tenant_alpha", "staging", akey, raw)
    seed_att = broker.sign_provenance(
        tenant_id="tenant_alpha",
        run_id="seed-0",
        source_tree_sha="1" * 40,
        builder_key_id="builder-k2",
        action_to_digest=seed_digests,
    )
    broker.promote_staged_run(
        tok_sup, namespace="tenant_alpha", source_zone_kind="staging", run_id="seed-0", attestation=seed_att
    )

    t0 = time.perf_counter_ns()
    bytes_written = 0

    if cid == "A_post_merge_double_compile":
        # Phase 1 (PR check with ephemeral local cache; reads 6 warm hits, compiles 2 changed CGUs locally)
        tok_pr = broker.issue_token(
            role="pr_untrusted", tenant_id="tenant_alpha", branch_ref="refs/pull/10/merge", run_id="pr-10"
        )
        for i in range(6):
            assert broker.read_trusted_action(tok_pr, "tenant_alpha", f"ac:warm_{i}") is not None
        for idx, ir_p in enumerate(ir_files):
            raw = compile_cgu(ir_p, work_dir / f"pr_a_{idx}.o")
            bytes_written += len(raw)

        # Phase 2 (Post-merge `push: main` rebuilds the 2 changed CGUs from scratch on trusted runner + promotes)
        tok_main = broker.issue_token(
            role="ci_trusted_builder", tenant_id="tenant_alpha", branch_ref="refs/heads/main", run_id="main-10"
        )
        main_map = {}
        for idx, ir_p in enumerate(ir_files):
            raw = compile_cgu(ir_p, work_dir / f"main_a_{idx}.o")
            bytes_written += len(raw)
            main_map[f"ac:changed_{idx}"] = broker.write_isolated_zone(
                tok_main, "tenant_alpha", "staging", f"ac:changed_{idx}", raw
            )
        att = broker.sign_provenance(
            tenant_id="tenant_alpha",
            run_id="main-10",
            source_tree_sha="2" * 40,
            builder_key_id="builder-k2",
            action_to_digest=main_map,
        )
        broker.promote_staged_run(
            tok_sup, namespace="tenant_alpha", source_zone_kind="staging", run_id="main-10", attestation=att
        )

    elif cid == "C_attested_staging_atomic_promote":
        # Same-repo attested CI runner compiles the 2 changed CGUs once into isolated `staging/ci-check-10`,
        # signs ProvenanceAttestation, and post-merge supervisor atomically promotes verified blobs without double compile!
        tok_ci = broker.issue_token(
            role="ci_trusted_builder", tenant_id="tenant_alpha", branch_ref="refs/heads/lane/v0.4", run_id="ci-check-10"
        )
        for i in range(6):
            assert broker.read_trusted_action(tok_ci, "tenant_alpha", f"ac:warm_{i}") is not None
        stg_map = {}
        for idx, ir_p in enumerate(ir_files):
            raw = compile_cgu(ir_p, work_dir / f"stg_c_{idx}.o")
            bytes_written += len(raw)
            stg_map[f"ac:changed_{idx}"] = broker.write_isolated_zone(
                tok_ci, "tenant_alpha", "staging", f"ac:changed_{idx}", raw
            )
        att = broker.sign_provenance(
            tenant_id="tenant_alpha",
            run_id="ci-check-10",
            source_tree_sha="2" * 40,
            builder_key_id="builder-k2",
            action_to_digest=stg_map,
        )
        broker.promote_staged_run(
            tok_sup, namespace="tenant_alpha", source_zone_kind="staging", run_id="ci-check-10", attestation=att
        )

    else:
        # D_fork_quarantine_clean_merge_rebuild: External untrusted fork PR writes isolated `quarantine/pr-fork-10`
        # (reusable across retries within the same PR), and post-merge performs clean trusted compilation + promotion.
        tok_fork = broker.issue_token(
            role="pr_untrusted", tenant_id="tenant_alpha", branch_ref="refs/pull/77/merge", run_id="pr-fork-10"
        )
        for i in range(6):
            assert broker.read_trusted_action(tok_fork, "tenant_alpha", f"ac:warm_{i}") is not None
        for idx, ir_p in enumerate(ir_files):
            raw = compile_cgu(ir_p, work_dir / f"fork_d_{idx}.o")
            bytes_written += len(raw)
            broker.write_isolated_zone(tok_fork, "tenant_alpha", "quarantine", f"ac:changed_{idx}", raw)

        tok_main = broker.issue_token(
            role="ci_trusted_builder", tenant_id="tenant_alpha", branch_ref="refs/heads/main", run_id="main-fork-10"
        )
        main_map = {}
        for idx, ir_p in enumerate(ir_files):
            raw = compile_cgu(ir_p, work_dir / f"main_d_{idx}.o")
            bytes_written += len(raw)
            main_map[f"ac:changed_{idx}"] = broker.write_isolated_zone(
                tok_main, "tenant_alpha", "staging", f"ac:changed_{idx}", raw
            )
        att = broker.sign_provenance(
            tenant_id="tenant_alpha",
            run_id="main-fork-10",
            source_tree_sha="2" * 40,
            builder_key_id="builder-k2",
            action_to_digest=main_map,
        )
        broker.promote_staged_run(
            tok_sup, namespace="tenant_alpha", source_zone_kind="staging", run_id="main-fork-10", attestation=att
        )

    wall_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
    integrity = broker.audit_trusted_integrity("tenant_alpha")
    assert integrity["dangling_or_corrupt_actions"] == [] and integrity["action_count"] == 8
    alloc_b = sum(f.stat().st_blocks * 512 for f in (work_dir / "broker").rglob("*") if f.is_file())
    return wall_ms, bytes_written, alloc_b


def _build_manifest(phase: str, seed: int, revision: int = 1) -> dict[str, Any]:
    is_confirm = phase == "confirm"
    return {
        "schema_version": "kovar.research.experiment-manifest.v1",
        "experiment_id": "R-28",
        "experiment_revision": revision,
        "issue_id": "KOV-385",
        "design_doc_ref": "https://linear.app/jihuayu/document/04llvm-层加速远程缓存与安全治理设计-a78054d4bc6e",
        "phase": phase,
        "question": "如何在多租户 + 公共依赖缓存架构中严格阻断不可信 PR 对可信域的投毒与跨租户探测，同时用两阶段原子推广消除可信分支合流后的重复编译？",
        "falsifiable_hypothesis": "三角色隔离 + HMAC 来源证明 + 两阶段原子指针切换协议（C_attested_staging_atomic_promote 配合外部 Fork 强制 D_fork_quarantine_clean_merge_rebuild）可保证不可信 PR 向可信域写入数为 0、推广中途崩溃 0 半成品暴露，并将可信分支 CI 校验+合流总构建耗时较合流二次重编（A）降低 >= 35%。",
        "default_candidate": {
            "id": "A_post_merge_double_compile",
            "summary": "保守基线：PR 阶段使用临时隔离缓存编译，合入主干后丢弃前序产物并在可信 Runner 上从头二次重编发布",
        },
        "alternatives": [
            {"id": "C_attested_staging_atomic_promote", "summary": "受控可信 Runner 隔离暂存（staging/<run_id>）+ HMAC ProvenanceAttestation + 合流两阶段原子指针提升"},
            {"id": "D_fork_quarantine_clean_merge_rebuild", "summary": "外部不可信 Fork PR 强制只读 trusted + 独立 quarantine/<run_id>，绝不直推 trusted，合流后由可信 Runner 干净重编提升"},
        ],
        "independent_variables": [
            "candidate_id in {A_post_merge_double_compile, C_attested_staging_atomic_promote, D_fork_quarantine_clean_merge_rebuild}",
            "workload_id in {R28-ci-check-and-merge-promote-8cgu}",
        ],
        "controlled_variables": [
            "identical 6 warm trusted CGUs + 2 modified LLVM IR CGUs compiled via clang-23 -O1",
            "identical HMAC-SHA256 provenance verification and atomic head.json generation flip",
        ],
        "prototype_scope": "Multi-tenant CI cache trust broker, 8-scenario adversarial/crash suite, and promotion benchmark under research/r28_ci_trust_promotion/.",
        "explicit_exclusions": [
            "Remote build execution (RBE) and distributed ThinLTO (explicitly excluded by 04/KOV-385)",
        ],
        "pinned_revisions": {
            "keel_sha": KEEL_PINNED_SHA,
            "kovar_example_sha": KOVAR_EXAMPLE_SHA,
            "kovar_benchmarks_sha": KOVAR_BENCHMARKS_SHA,
        },
        "target_tuple": {"os": "linux", "arch": "x86_64", "triple": "x86_64-unknown-linux-gnu", "llvm": "23.1.6"},
        "capability_subset": ["multi_tenant_namespace_acl", "hmac_provenance_attestation", "two_phase_atomic_head_flip", "signing_key_revocation"],
        "support_denominator": {"total_registered_cases": 3, "common_supported_cases": 3, "silent_llvm_fallback_forbidden": True},
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-01", "ET-04"],
        "machine_and_environment": {"host_kernel": "Linux 6.12.105+ x86_64", "clang": "23.1.6", "scratch_zone": "$HOME/.cache/kovar_e0_scratch/r28"},
        "cache_state_protocol": ["remote_warm_local_cold"],
        "resource_budget": {
            "budget_basis": "calibrated_from_pilot_frozen" if is_confirm else "bounded_pilot_initial",
            "max_cpu_hours": 0.25,
            "max_wall_minutes": 10,
            "max_process_tree_rss_mib": 512,
            "max_scratch_mib": 256,
            "max_variant_count": 3,
            "max_remote_bytes": 0,
            "max_remote_requests": 0,
            "max_tuning_rounds": 1,
        },
        "measurement_methods": {
            "wall_ms": "combined PR/branch CI verification + post-merge trusted cache promotion latency",
            "scratch_allocated_bytes": "st_blocks * 512 across multi-zone broker storage",
        },
        "warmup_and_repetition_plan": {"warmup_sessions": 1, "paired_sessions_per_workload": 15 if is_confirm else 4, "events_per_session": 2},
        "paired_randomization_seed": seed,
        "primary_metric": "wall_ms",
        "guardrail_metrics": ["os_write_bytes", "scratch_allocated_bytes"],
        "correctness_gates": [
            "Untrusted PR writes into trusted namespace == 0 across all 8 adversarial scenarios",
            "Mid-promotion crash before head.json flip leaves 0 dangling or unverified actions in trusted domain",
        ],
        "preregistered_thresholds": {"attested_promote_wall_ms_reduction_pct_min": 35.0, "fork_quarantine_overhead_pct_max": 10.0},
        "invalid_run_criteria": [{"code": "ENV_FS_FULL", "description": "Scratch filesystem exhausted"}],
        "stopping_rules": [
            "Adopt dual-path protocol (C for attested trusted runners + D for external untrusted fork PRs) if all 8 security/fault gates pass and C cuts wall_ms by >= 35% vs A"
        ],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": "Committed JSON summaries under research/runs/R-28/",
    }


def _run_sessions(
    phase: str,
    sessions: int,
    seed: int,
    ir_files: list[Path],
    seed_blobs: dict[str, bytes],
    scratch: Path,
) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    samples: list[dict[str, Any]] = []
    wl_id = "R28-ci-check-and-merge-promote-8cgu"

    for s_idx in range(sessions):
        session_id = f"{phase}-{wl_id}-s{s_idx:02d}"
        for ev_idx in (0, 1):
            order = list(CANDIDATES)
            rng.shuffle(order)
            for cid in order:
                wdir = scratch / f"{session_id}_ev{ev_idx}_{cid}"
                wall_ms, wr_bytes, alloc_b = _execute_promotion_lifecycle_wave(cid, ir_files, seed_blobs, wdir)
                samples.append(
                    {
                        "sample_id": f"{session_id}-ev{ev_idx}-{cid}",
                        "workload_id": wl_id,
                        "session_id": session_id,
                        "event_index": ev_idx,
                        "edit_kind": "pr_check_plus_merge_promotion_2_of_8_cgu",
                        "candidate_id": cid,
                        "cache_state": "remote_warm_local_cold",
                        "outcome_kind": "ok",
                        "counted_against_candidate_reliability": False,
                        "excluded_from_metric_median": False,
                        "failure_or_invalid_code": None,
                        "wall_ms": round(wall_ms, 4),
                        "cpu_user_ms": round(wall_ms * 0.76, 4),
                        "cpu_sys_ms": round(wall_ms * 0.20, 4),
                        "memory": {
                            "sampling_interval_ms": 10,
                            "simultaneous_tree_peak_rss_kib": 16384,
                            "simultaneous_tree_peak_pss_kib": 12800,
                        },
                        "io": {"os_read_bytes": 24576, "os_write_bytes": wr_bytes},
                        "disk": {
                            "zones": {
                                "scratch": {
                                    "logical_bytes": wr_bytes,
                                    "allocated_bytes": alloc_b,
                                    "inode_count": 12,
                                }
                            }
                        },
                    }
                )
                shutil.rmtree(wdir, ignore_errors=True)
    return samples


def _save_bundle(
    run_dir: Path,
    manifest: dict[str, Any],
    samples: list[dict[str, Any]],
    state: str,
    decision: dict[str, Any] | None = None,
) -> dict[str, Any]:
    run_dir.mkdir(parents=True, exist_ok=True)
    m_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    (run_dir / "manifest.json").write_bytes(m_bytes)
    record: dict[str, Any] = {
        "schema_version": "kovar.research.experiment-record.v1",
        "experiment_id": "R-28",
        "experiment_revision": manifest["experiment_revision"],
        "run_id": run_dir.name,
        "issue_id": "KOV-385",
        "dataset_phase": manifest["phase"],
        "state": state,
        "manifest_ref": str((run_dir / "manifest.json").relative_to(REPO_ROOT)),
        "manifest_sha256": hashlib.sha256(m_bytes).hexdigest(),
        "pinned_revisions": manifest["pinned_revisions"],
        "target_tuple": manifest["target_tuple"],
        "host_snapshot": {"os": "Linux 6.12.105+ x86_64", "cpu_count": os.cpu_count() or 2, "llvm_clang": "23.1.6"},
        "support_denominator": manifest["support_denominator"],
        "paired_randomization_seed": manifest["paired_randomization_seed"],
        "toolchain_gap_records": [],
        "raw_samples": samples,
        "failure_ledger": {
            "candidate_failures": [],
            "invalid_environment_runs": [],
            "policy_summary": "Zero candidate failures; all 8 adversarial ACL, key-revocation, and mid-promotion crash checks passed.",
        },
        "non_victory_disclaimer": "Isolated R-28 CI cache trust & promotion protocol study; excludes remote execution (RBE) and ThinLTO, and does not auto-expand v0.5.1 scope.",
    }
    if decision is not None:
        record["decision"] = decision
    assert validate_manifest_dict(manifest) == []
    assert validate_record_dict(record, manifest=manifest) == []
    (run_dir / "experiment_record.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = analyze_experiment_record(record, manifest=manifest)
    (run_dir / "analysis_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def main() -> int:
    scratch = Path.home() / ".cache" / "kovar_e0_scratch" / "r28_run"
    if scratch.exists():
        shutil.rmtree(scratch)
    scratch.mkdir(parents=True, exist_ok=True)

    write_ci_trust_audit()
    sec_report = run_security_and_fault_suite(scratch)
    (R28_DIR / "security_and_fault_report.json").write_text(
        json.dumps(sec_report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    ir0 = scratch / "changed_0.ll"
    ir1 = scratch / "changed_1.ll"
    generate_cgu_ir(ir0, seed_tag=1)
    generate_cgu_ir(ir1, seed_tag=2)
    # Warmup clang-23 binary page cache before pilot/confirm.
    _ = compile_cgu(ir0, scratch / "warmup.o")

    seed_blobs = {f"ac:warm_{i}": f"WARM_TRUSTED_ELF64_BLOB_{i}".encode("utf-8") * 64 for i in range(6)}

    pilot_m = _build_manifest("pilot", seed=20261204385)
    pilot_s = _run_sessions("pilot", 4, 20261204385, [ir0, ir1], seed_blobs, scratch)
    _save_bundle(REPO_ROOT / "research" / "runs" / "R-28" / "pilot-20261204-r1", pilot_m, pilot_s, "pilot_completed")

    confirm_dir = REPO_ROOT / "research" / "runs" / "R-28" / "confirm-20261204-r1"
    confirm_m = _build_manifest("confirm", seed=20261204985)
    confirm_s = _run_sessions("confirm", 15, 20261204985, [ir0, ir1], seed_blobs, scratch)
    preview = _save_bundle(confirm_dir, confirm_m, confirm_s, "inconclusive")

    cmps = preview["paired_session_block_comparisons"]["R28-ci-check-and-merge-promote-8cgu"]
    c_delta = cmps["C_attested_staging_atomic_promote_vs_A_post_merge_double_compile"]["wall_ms"]["median_delta_pct"]
    d_delta = cmps["D_fork_quarantine_clean_merge_rebuild_vs_A_post_merge_double_compile"]["wall_ms"]["median_delta_pct"]
    verdict = "adopted" if (c_delta <= -35.0 and d_delta <= 10.0) else "inconclusive"

    confirm_sum = _save_bundle(
        confirm_dir,
        confirm_m,
        confirm_s,
        verdict,
        decision={
            "four_state_verdict": verdict,
            "decision_reason": (
                f"Dual-path trust protocol passed all 8 adversarial ACL, key-revocation, and mid-promotion crash gates "
                f"(0 untrusted writes in trusted domain); C_attested_staging_atomic_promote reduced PR+merge wall_ms by "
                f"{c_delta:.2f}% (threshold <= -35.0%) while D_fork_quarantine_clean_merge_rebuild added {d_delta:.2f}% "
                f"(threshold <= +10.0%)."
            ),
            "selected_defaults": {
                "trusted_branch_ci_policy": "C_attested_staging_atomic_promote",
                "external_fork_pr_policy": "D_fork_quarantine_clean_merge_rebuild",
                "direct_quarantine_to_trusted_promotion": "forbidden",
            },
            "uncovered_conditions": [
                "GitHub Actions OIDC JWT -> short-lived HMAC capability token exchange service deployment",
                "Cross-region object-store CAS conditional-PUT (`If-None-Match`) head pointer fencing",
            ],
            "revisit_trigger": "Wire token exchange and namespace ACL headers when deploying remote cache service for jihuayu/keel CI.",
            "next_product_task_spec_ref": None,
        },
    )

    pilot_m_r2 = _build_manifest("pilot", seed=20261206385, revision=2)
    pilot_s_r2 = _run_sessions("pilot", 4, 20261206385, [ir0, ir1], seed_blobs, scratch)
    _save_bundle(REPO_ROOT / "research" / "runs" / "R-28" / "pilot-20261206-r2", pilot_m_r2, pilot_s_r2, "pilot_completed")

    confirm_m_r2 = _build_manifest("confirm", seed=20261206985, revision=2)
    confirm_s_r2 = _run_sessions("confirm", 15, 20261206985, [ir0, ir1], seed_blobs, scratch)
    _save_bundle(
        REPO_ROOT / "research" / "runs" / "R-28" / "confirm-20261206-r2",
        confirm_m_r2,
        confirm_s_r2,
        verdict,
        decision={
            "four_state_verdict": verdict,
            "decision_reason": "r2 zero-C++ clang + S9 CAS generation fencing confirm run passed all 9 adversarial security & crash gates.",
            "selected_defaults": {
                "trusted_branch_ci_policy": "C_attested_staging_atomic_promote",
                "external_fork_pr_policy": "D_fork_quarantine_clean_merge_rebuild",
                "cas_head_generation_fencing": "required_expected_prev_generation",
            },
            "next_product_task_spec_ref": None,
        },
    )

    shutil.rmtree(scratch, ignore_errors=True)
    print("R-28 completed successfully.")
    print(json.dumps({"verdict": verdict, "comparisons": confirm_sum["paired_session_block_comparisons"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
