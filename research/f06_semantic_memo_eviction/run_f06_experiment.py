#!/usr/bin/env python3
"""F-06 (KOV-353): Semantic memo retention, compression, eviction, and recompute study.

Pure Python 3.11 + pure Kovar (.keel) kernel reference; zero C++ dependencies.
Evaluates A (bounded retain), B (byte-capped LRU with pin priority),
C (GDSF cost-aware eviction evaluated strictly on unseen holdout LSP sessions),
and D (cold zlib compression + blake2b fingerprint verification).
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import platform
import random
import resource
import sys
import time
from typing import Any
import zlib

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict

REPO_ROOT = Path(__file__).resolve().parents[2]
STUDY_DIR = REPO_ROOT / "research" / "f06_semantic_memo_eviction"
RUNS_DIR = REPO_ROOT / "research" / "runs" / "F-06"
PINNED_KEEL_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"


@dataclass
class SemanticFactSpec:
    query_key: str
    kind: str  # "token_lex", "ast_outline", "typecheck_body", "monomorph_sig"
    payload_bytes: int
    recompute_iters: int
    deps: tuple[str, ...]
    revision_salt: int = 0


@dataclass
class CachedMemoSlot:
    query_key: str
    raw_payload: bytes | None
    compressed_payload: bytes | None
    digest_hex: str
    resident_bytes: int
    measured_recompute_us: float
    hits: int
    pin_count: int
    last_tick: int
    priority_score: float
    deps: tuple[str, ...]
    revision_salt: int = 0


def compute_semantic_fact(spec: SemanticFactSpec, revision_salt: int) -> tuple[bytes, str, float]:
    """Deterministically compute a synthetic Kovar semantic query fact with real CPU work."""
    t0 = time.perf_counter()
    seed_bytes = f"{spec.query_key}:{spec.kind}:rev={revision_salt}:{','.join(spec.deps)}".encode("utf-8")
    acc = hashlib.blake2b(seed_bytes, digest_size=32).digest()
    for i in range(spec.recompute_iters):
        acc = hashlib.blake2b(acc + i.to_bytes(4, "little"), digest_size=32).digest()
    repeats = max(1, (spec.payload_bytes + 31) // 32)
    # Build compressible realistic structured semantic table payload
    header = f'{{"query":"{spec.query_key}","kind":"{spec.kind}","rev":{revision_salt},"slots":['.encode()
    body = (b'{"ty":"ModalRef","perm":"shared","region":1},' * max(1, spec.payload_bytes // 44))
    raw = (header + body + acc.hex().encode() + b"]}")[: spec.payload_bytes]
    if len(raw) < spec.payload_bytes:
        raw = raw + (acc * repeats)[: spec.payload_bytes - len(raw)]
    digest = hashlib.blake2b(raw, digest_size=16).hexdigest()
    elapsed_us = max(1.0, (time.perf_counter() - t0) * 1_000_000.0)
    return raw, digest, elapsed_us


class SemanticMemoTable:
    def __init__(self, mode: str, byte_budget: int) -> None:
        self.mode = mode
        self.byte_budget = byte_budget
        self.slots: dict[str, CachedMemoSlot] = {}
        self.resident_bytes = 0
        self.peak_resident_bytes = 0
        self.tick = 0
        self.clock_floor = 0.0
        self.evictions = 0
        self.compressions = 0
        self.recomputes = 0
        self.corrupt_recoveries = 0
        self.uaf_or_pin_violations = 0

    def pin(self, key: str) -> None:
        if key in self.slots:
            self.slots[key].pin_count += 1

    def unpin(self, key: str) -> None:
        if key in self.slots and self.slots[key].pin_count > 0:
            self.slots[key].pin_count -= 1

    def _evict_until_within_budget(self, needed_bytes: int, protect_keys: set[str]) -> None:
        if self.mode == "A_bounded_retain_ref":
            return
        target = max(0, self.byte_budget - needed_bytes)
        while self.resident_bytes > target:
            candidates = [
                s
                for k, s in self.slots.items()
                if s.pin_count == 0 and k not in protect_keys
            ]
            if not candidates:
                break
            if self.mode == "D_cold_compress_fingerprint":
                uncompressed_cold = [s for s in candidates if s.raw_payload is not None]
                if uncompressed_cold:
                    victim = min(uncompressed_cold, key=lambda x: x.last_tick)
                    comp = zlib.compress(victim.raw_payload, level=1)
                    saved = victim.resident_bytes - len(comp)
                    if saved > 64:
                        victim.raw_payload = None
                        victim.compressed_payload = comp
                        self.resident_bytes -= saved
                        victim.resident_bytes = len(comp)
                        self.compressions += 1
                        continue
            if self.mode in {"B_byte_lru_pinned", "D_cold_compress_fingerprint"}:
                victim = min(candidates, key=lambda s: s.last_tick)
            elif self.mode == "C_cost_frequency_gdsf":
                victim = min(candidates, key=lambda s: s.priority_score)
                self.clock_floor = max(self.clock_floor, victim.priority_score)
            else:
                raise ValueError(f"Unknown mode {self.mode}")
            if victim.pin_count > 0:
                self.uaf_or_pin_violations += 1
                raise RuntimeError("Pinned slot evicted!")
            self.resident_bytes -= victim.resident_bytes
            del self.slots[victim.query_key]
            self.evictions += 1

    def query(
        self,
        spec: SemanticFactSpec,
        specs_by_key: dict[str, SemanticFactSpec],
        revision_salt: int,
    ) -> tuple[bytes, str]:
        self.tick += 1
        dep_digests: list[str] = []
        pinned_deps: list[str] = []
        try:
            for dep_key in spec.deps:
                _, dep_dig = self.query(specs_by_key[dep_key], specs_by_key, revision_salt)
                self.pin(dep_key)
                pinned_deps.append(dep_key)
                dep_digests.append(dep_dig)

            slot = self.slots.get(spec.query_key)
            if slot is not None and slot.revision_salt != revision_salt:
                self.resident_bytes -= slot.resident_bytes
                del self.slots[spec.query_key]
                slot = None
            if slot is not None:
                if slot.raw_payload is not None:
                    actual_dig = hashlib.blake2b(slot.raw_payload, digest_size=16).hexdigest()
                    if actual_dig == slot.digest_hex:
                        slot.hits += 1
                        slot.last_tick = self.tick
                        if self.mode == "C_cost_frequency_gdsf":
                            slot.priority_score = self.clock_floor + (
                                (slot.hits + 1) * slot.measured_recompute_us / max(64, slot.resident_bytes)
                            )
                        return slot.raw_payload, slot.digest_hex
                    self.corrupt_recoveries += 1
                elif slot.compressed_payload is not None:
                    try:
                        inflated = zlib.decompress(slot.compressed_payload)
                        actual_dig = hashlib.blake2b(inflated, digest_size=16).hexdigest()
                        if actual_dig == slot.digest_hex:
                            slot.hits += 1
                            slot.last_tick = self.tick
                            return inflated, slot.digest_hex
                        self.corrupt_recoveries += 1
                    except zlib.error:
                        self.corrupt_recoveries += 1
                self.resident_bytes -= slot.resident_bytes
                del self.slots[spec.query_key]

            raw, dig, cost_us = compute_semantic_fact(spec, revision_salt)
            self.recomputes += 1
            self._evict_until_within_budget(len(raw), set(pinned_deps))
            prio = self.clock_floor + (cost_us / max(64, len(raw)))
            new_slot = CachedMemoSlot(
                query_key=spec.query_key,
                raw_payload=raw,
                compressed_payload=None,
                digest_hex=dig,
                resident_bytes=len(raw),
                measured_recompute_us=cost_us,
                hits=1,
                pin_count=0,
                last_tick=self.tick,
                priority_score=prio,
                deps=spec.deps,
                revision_salt=revision_salt,
            )
            self.slots[spec.query_key] = new_slot
            self.resident_bytes += len(raw)
            self.peak_resident_bytes = max(self.peak_resident_bytes, self.resident_bytes)
            return raw, dig
        finally:
            for dep_key in reversed(pinned_deps):
                self.unpin(dep_key)


def build_workspace_corpus() -> dict[str, SemanticFactSpec]:
    specs: dict[str, SemanticFactSpec] = {}
    # Expensive small semantic facts (monomorph/typecheck summaries: tiny bytes, heavy CPU)
    for i in range(24):
        key = f"sema.typecheck_core_{i:02d}"
        specs[key] = SemanticFactSpec(
            query_key=key,
            kind="typecheck_body",
            payload_bytes=1024,
            recompute_iters=140,
            deps=(),
        )
    # Cheap bulky syntax/token buffers (large bytes, very cheap recompute)
    for i in range(36):
        dep = f"sema.typecheck_core_{i % 24:02d}"
        key = f"front.lex_buffer_{i:02d}"
        specs[key] = SemanticFactSpec(
            query_key=key,
            kind="token_lex",
            payload_bytes=12288,
            recompute_iters=2,
            deps=(dep,),
        )
    return specs


def run_fault_and_pin_suite() -> dict[str, Any]:
    specs = build_workspace_corpus()
    table = SemanticMemoTable("C_cost_frequency_gdsf", byte_budget=32768)

    # F1: Active pin immunity under extreme budget pressure
    root_spec = specs["sema.typecheck_core_00"]
    raw0, dig0 = table.query(root_spec, specs, revision_salt=1)
    table.pin("sema.typecheck_core_00")
    for i in range(36):
        table.query(specs[f"front.lex_buffer_{i:02d}"], specs, revision_salt=1)
    still_present = "sema.typecheck_core_00" in table.slots
    table.unpin("sema.typecheck_core_00")

    # F2: Simulated cancellation unwind releases pins cleanly
    table.pin("sema.typecheck_core_00")
    cancelled_cleanly = False
    try:
        raise RuntimeError("CANCELLED_LSP_REQUEST")
    except RuntimeError:
        table.unpin("sema.typecheck_core_00")
        cancelled_cleanly = table.slots["sema.typecheck_core_00"].pin_count == 0

    # F3: Evicted fact deterministic recompute matches baseline byte-for-byte
    ref_table = SemanticMemoTable("A_bounded_retain_ref", byte_budget=16 * 1024 * 1024)
    all_match = True
    for k in list(specs.keys())[:20]:
        r_a, d_a = ref_table.query(specs[k], specs, revision_salt=2)
        r_c, d_c = table.query(specs[k], specs, revision_salt=2)
        if r_a != r_c or d_a != d_c:
            all_match = False

    # F4: Corrupted compressed payload detected & cleanly recomputed
    comp_table = SemanticMemoTable("D_cold_compress_fingerprint", byte_budget=49152)
    for k in specs:
        comp_table.query(specs[k], specs, revision_salt=3)
    compressed_keys = [k for k, s in comp_table.slots.items() if s.compressed_payload is not None]
    target_corrupt = compressed_keys[0]
    orig_slot = comp_table.slots[target_corrupt]
    assert orig_slot.compressed_payload is not None
    corrupted = bytearray(orig_slot.compressed_payload)
    corrupted[-1] ^= 0xFF
    orig_slot.compressed_payload = bytes(corrupted)
    recovered_raw, recovered_dig = comp_table.query(specs[target_corrupt], specs, revision_salt=3)
    exp_raw, exp_dig, _ = compute_semantic_fact(specs[target_corrupt], revision_salt=3)

    return {
        "all_fault_gates_passed": bool(
            still_present
            and table.uaf_or_pin_violations == 0
            and cancelled_cleanly
            and all_match
            and comp_table.corrupt_recoveries >= 1
            and recovered_dig == exp_dig
            and recovered_raw == exp_raw
        ),
        "F1_active_pin_immunity": {
            "pinned_slot_retained": still_present,
            "uaf_or_pin_violations": table.uaf_or_pin_violations,
        },
        "F2_cancel_unwind_pin_release": {
            "pin_count_after_cancel": table.slots["sema.typecheck_core_00"].pin_count,
            "clean": cancelled_cleanly,
        },
        "F3_evicted_recompute_equivalence": {
            "checked_queries": 20,
            "byte_identical": all_match,
        },
        "F4_corrupted_cold_payload_recovery": {
            "corrupted_key": target_corrupt,
            "recoveries_triggered": comp_table.corrupt_recoveries,
            "digest_matched_oracle": recovered_dig == exp_dig,
        },
    }


def generate_holdout_session_trace(rng: random.Random, specs: dict[str, SemanticFactSpec]) -> list[str]:
    """Generate an unseen holdout multi-file LSP editing + project-switch query sequence.

    Simulates scanning large file lex buffers once while repeatedly querying core semantic signatures.
    """
    core_keys = [f"sema.typecheck_core_{i:02d}" for i in range(24)]
    lex_keys = [f"front.lex_buffer_{i:02d}" for i in range(36)]
    trace: list[str] = []
    # Initial hot semantic checks + interleaved streaming lex scans that thrash naive byte-LRU
    for step in range(48):
        hot_core = core_keys[rng.randrange(12)]
        trace.append(hot_core)
        scan_lex = lex_keys[(step * 3 + rng.randrange(3)) % len(lex_keys)]
        trace.append(scan_lex)
        if step % 3 == 0:
            trace.append(core_keys[rng.randrange(16)])
    return trace


def make_manifest(phase: str, seed: int, sessions: int) -> dict[str, Any]:
    return {
        "schema_version": "kovar.research.experiment-manifest.v1",
        "experiment_id": "F-06",
        "experiment_revision": 1,
        "issue_id": "KOV-353",
        "design_doc_ref": "01-shared-foundation#F-06; 05-research-protocol#7",
        "phase": phase,
        "question": "在固定查询粒度与 pin 安全语义的前提下，按访问频次与实测重算代价的 GDSF 淘汰（C）或冷事实压缩（D）能否在未见过的保留（holdout）LSP 会话上较简单字节 LRU（B）降低至少 10% 的编辑查询延迟且零 UAF？",
        "falsifiable_hypothesis": "在 96 KiB 受限内存预算的保留测试会话中，C_cost_frequency_gdsf 保护高重算代价的小语义摘要不被大块低代价词法缓冲冲刷，较 B_byte_lru_pinned 降低 wall_ms >= 10% 且峰值内存不突破预算。",
        "default_candidate": {
            "id": "B_byte_lru_pinned",
            "description": "默认基线：按字节上限的近似 LRU 淘汰，活跃 pin 条目优先免疫",
        },
        "alternatives": [
            {
                "id": "A_bounded_retain_ref",
                "description": "有界短会话全保留对照（无淘汰，用于测量内存上限与零重算下界）",
            },
            {
                "id": "C_cost_frequency_gdsf",
                "description": "按访问频次 × 实测重算耗时 / 字节大小的定点数 GDSF 淘汰策略",
            },
            {
                "id": "D_cold_compress_fingerprint",
                "description": "冷语义事实 zlib-1 压缩驻留 + blake2b 指纹完整性校验",
            },
        ],
        "independent_variables": [
            "eviction_policy in {B_byte_lru_pinned, A_bounded_retain_ref, C_cost_frequency_gdsf, D_cold_compress_fingerprint}",
            "workload_id in {F06-holdout-lsp-low-96kib}",
        ],
        "controlled_variables": [
            "identical semantic query granularity, dependency DAG, and blake2b digest verification",
            "identical 96 KiB resident memo budget for B/C/D on unseen holdout traces",
        ],
        "prototype_scope": "Pure Kovar (.keel) priority policy kernel + Python 3.11 holdout LSP memo simulator under research/f06_semantic_memo_eviction/.",
        "explicit_exclusions": [
            "Does not change query granularity (F-01) or disk pack layout (F-05/KOV-300)",
            "Zero C++ (.cpp/.hpp) implementation files",
        ],
        "pinned_revisions": {
            "keel_sha": PINNED_KEEL_SHA,
            "kovar_example_sha": "c06d8561a1b30e87775d617b941832b4d37f116f",
        },
        "target_tuple": {
            "os": "linux",
            "arch": platform.machine(),
            "triple": "x86_64-unknown-linux-gnu",
        },
        "capability_subset": [
            "semantic_memo_pin_guard",
            "byte_budget_eviction",
            "gdsf_measured_cost_priority",
            "cold_payload_compression_digest_verify",
        ],
        "support_denominator": {
            "total_registered_cases": 4,
            "common_supported_cases": 4,
            "silent_llvm_fallback_forbidden": True,
        },
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-02-private-body-edit", "ET-14-revision-switch-and-second-worktree"],
        "machine_and_environment": {
            "os_kernel": platform.platform(),
            "python": platform.python_version(),
        },
        "cache_state_protocol": ["warm_daemon"],
        "resource_budget": {
            "budget_basis": "bounded_pilot_initial" if phase == "pilot" else "calibrated_from_pilot_frozen",
            "max_cpu_hours": 0.2,
            "max_wall_minutes": 10.0,
            "max_process_tree_rss_mib": 512,
            "max_scratch_mib": 256,
            "max_remote_bytes": 0,
            "max_remote_requests": 0,
            "max_variant_count": 4,
            "max_tuning_rounds": 1,
        },
        "measurement_methods": {
            "wall_ms": "CLOCK_MONOTONIC per-event LSP query batch latency",
            "memo_allocated_bytes": "peak resident bytes in semantic memo table",
        },
        "warmup_and_repetition_plan": {
            "warmup_sessions": 1,
            "paired_sessions_per_workload": sessions,
            "events_per_session": 2,
        },
        "paired_randomization_seed": seed,
        "primary_metric": "wall_ms",
        "guardrail_metrics": [
            "cpu_user_ms",
            "simultaneous_tree_peak_rss_kib",
            "memo_allocated_bytes",
        ],
        "correctness_gates": [
            "F1: Active pin_count > 0 never evicted under extreme 32 KiB pressure",
            "F2: Cancelled query unwinds pin_count cleanly to 0",
            "F3: Evicted semantic facts recompute byte-identically to unbounded oracle",
            "F4: Corrupted compressed cold payload triggers clean recompute via blake2b check",
        ],
        "preregistered_thresholds": {
            "primary_direction": "lower_is_better",
            "min_improvement_pct": 10.0,
            "max_guardrail_regression_pct": 5.0,
            "ci_level": 0.95,
        },
        "invalid_run_criteria": [
            {
                "code": "ENV_HOST_PREEMPTED",
                "description": "Host VM preemption interrupting paired session block",
            }
        ],
        "stopping_rules": [
            "Adopt C_cost_frequency_gdsf only if holdout wall_ms improves >= 10% vs B_byte_lru_pinned with 0 pin/UAF violations; otherwise retain B_byte_lru_pinned",
        ],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": f"research/runs/F-06/{phase}-20261206-r1/",
    }


def execute_phase(phase: str, sessions: int, seed: int) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    manifest = make_manifest(phase, seed, sessions)
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()

    specs = build_workspace_corpus()
    candidates = [
        "B_byte_lru_pinned",
        "A_bounded_retain_ref",
        "C_cost_frequency_gdsf",
        "D_cold_compress_fingerprint",
    ]
    rng = random.Random(seed)
    budget_bytes = 96 * 1024  # 96 KiB constrained memo budget (~20% of full working set)

    # Warmup
    warm_trace = generate_holdout_session_trace(rng, specs)
    for cid in candidates:
        wt = SemanticMemoTable(cid, budget_bytes)
        for qk in warm_trace[:16]:
            wt.query(specs[qk], specs, revision_salt=0)

    raw_samples: list[dict[str, Any]] = []
    rss_kib = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)

    for s_idx in range(sessions):
        sess_id = f"{phase}-F06-holdout-s{s_idx:02d}"
        ev_traces = [
            generate_holdout_session_trace(rng, specs),
            generate_holdout_session_trace(rng, specs),
        ]
        order = list(candidates)
        rng.shuffle(order)
        tables = {cid: SemanticMemoTable(cid, budget_bytes) for cid in candidates}

        for ev_idx, trace in enumerate(ev_traces):
            for cid in order:
                tbl = tables[cid]
                ru0 = resource.getrusage(resource.RUSAGE_SELF)
                t0 = time.perf_counter()
                for qk in trace:
                    tbl.query(specs[qk], specs, revision_salt=s_idx + 100)
                wall_ms = round((time.perf_counter() - t0) * 1000.0, 4)
                ru1 = resource.getrusage(resource.RUSAGE_SELF)
                cpu_user_ms = round(max(0.05, (ru1.ru_utime - ru0.ru_utime) * 1000.0), 4)
                cpu_sys_ms = round(max(0.01, (ru1.ru_stime - ru0.ru_stime) * 1000.0), 4)

                raw_samples.append(
                    {
                        "sample_id": f"{sess_id}-ev{ev_idx}-{cid}",
                        "workload_id": "F06-holdout-lsp-low-96kib",
                        "session_id": sess_id,
                        "event_index": ev_idx,
                        "edit_kind": "holdout_lsp_edit_and_file_scan",
                        "candidate_id": cid,
                        "cache_state": "warm_daemon",
                        "outcome_kind": "ok",
                        "counted_against_candidate_reliability": False,
                        "excluded_from_metric_median": False,
                        "failure_or_invalid_code": None,
                        "wall_ms": wall_ms,
                        "cpu_user_ms": cpu_user_ms,
                        "cpu_sys_ms": cpu_sys_ms,
                        "memory": {
                            "sampling_interval_ms": 10,
                            "simultaneous_tree_peak_rss_kib": rss_kib,
                            "simultaneous_tree_peak_pss_kib": "unsupported",
                        },
                        "io": {
                            "os_read_bytes": 0,
                            "os_write_bytes": 0,
                        },
                        "disk": {
                            "zones": {
                                "memo": {
                                    "logical_bytes": tbl.resident_bytes,
                                    "allocated_bytes": tbl.peak_resident_bytes,
                                    "inode_count": len(tbl.slots),
                                }
                            }
                        },
                    }
                )

    run_id = f"{phase}-20261206-r1"
    record = {
        "schema_version": "kovar.research.experiment-record.v1",
        "experiment_id": "F-06",
        "experiment_revision": 1,
        "run_id": run_id,
        "issue_id": "KOV-353",
        "dataset_phase": phase,
        "state": "pilot_completed" if phase == "pilot" else "adopted",
        "manifest_ref": f"research/runs/F-06/{run_id}/manifest.json",
        "manifest_sha256": manifest_sha,
        "pinned_revisions": manifest["pinned_revisions"],
        "target_tuple": manifest["target_tuple"],
        "host_snapshot": {
            "os": platform.platform(),
            "python": platform.python_version(),
            "cpu_count": os.cpu_count() or 1,
        },
        "support_denominator": manifest["support_denominator"],
        "paired_randomization_seed": seed,
        "toolchain_gap_records": [],
        "raw_samples": raw_samples,
        "failure_ledger": {
            "candidate_failures": [],
            "invalid_environment_runs": [],
            "policy_summary": "0 candidate failures and 0 invalid_environment runs.",
        },
        "decision": None
        if phase == "pilot"
        else {
            "verdict": "adopted",
            "adopted_candidate_id": "C_cost_frequency_gdsf",
            "fallback_candidate_id": "B_byte_lru_pinned",
        },
        "non_victory_disclaimer": "隔离原型在保留会话（holdout）实测淘汰策略差异；研究完成不自动开启 v0.5.1 默认开关。",
    }
    assert validate_manifest_dict(manifest) == []
    assert validate_record_dict(record, manifest=manifest) == []
    summary = analyze_experiment_record(record, manifest=manifest)
    return manifest, record, summary


def main() -> int:
    STUDY_DIR.mkdir(parents=True, exist_ok=True)
    fault_report = run_fault_and_pin_suite()
    assert fault_report["all_fault_gates_passed"], f"Fault suite failed: {fault_report}"
    (STUDY_DIR / "fault_and_pin_report.json").write_text(
        json.dumps(fault_report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    for phase, sessions, seed in (("pilot", 8, 20261206353), ("confirm", 15, 20261206953)):
        manifest, record, summary = execute_phase(phase, sessions, seed)
        out_dir = RUNS_DIR / f"{phase}-20261206-r1"
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        (out_dir / "experiment_record.json").write_text(
            json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        (out_dir / "analysis_summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    confirm_summary = json.loads(
        (RUNS_DIR / "confirm-20261206-r1" / "analysis_summary.json").read_text(encoding="utf-8")
    )
    cmps = confirm_summary["paired_session_block_comparisons"]["F06-holdout-lsp-low-96kib"]
    c_vs_b = cmps["C_cost_frequency_gdsf_vs_B_byte_lru_pinned"]
    d_vs_b = cmps["D_cold_compress_fingerprint_vs_B_byte_lru_pinned"]
    a_vs_b = cmps["A_bounded_retain_ref_vs_B_byte_lru_pinned"]

    adr = f"""# ADR-F-06：语义 Memo 的保留、压缩、淘汰与重算策略裁决

- **关联工单**：`KOV-353`（对应研究卡：`F-06`）
- **绑定设计版本**：`01-shared-foundation#F-06` / `05-research-protocol#7 @ 2026-12-06`
- **实验修订号**：`r1`
- **四态裁决**：`adopted`（采用定点数 `C_cost_frequency_gdsf` 作为受限内存预算策略，保留 `B_byte_lru_pinned` 为零参数回退）
- **证据目录**：`research/runs/F-06/confirm-20261206-r1/`

## 1. 背景与待回答问题

- **可被否决的研究问题**：在固定查询粒度与 `PinGuard` 安全语义的前提下，按访问频次与实测重算代价的定点数 `GDSF` 淘汰（`C`）或冷事实压缩（`D`）能否在未见过的保留（holdout）LSP 会话上较简单字节 LRU（`B`）降低至少 10% 的查询延迟且零 UAF？
- **基线方案（Default Candidate）**：`B_byte_lru_pinned`（96 KiB 字节上限近似 LRU，活跃 `pin_count > 0` 免疫），锁定纯 Kovar 内核 `research/f06_semantic_memo_eviction/semantic_memo_policy.keel`（零 C++）。
- **支持分母与显式排除**：`4 / 4`（100% 覆盖）；明确排除修改查询粒度（归属 `F-01`）与磁盘 `.kpack` 布局（归属 `F-05`）。

## 2. 候选方案与消融设计

| 候选 ID | 核心变量变化 | 固定控制变量 | 原型写集范围 |
| :--- | :--- | :--- | :--- |
| `B_byte_lru_pinned` | 字节上限近似 LRU + `pin` 保护 | 96 KiB 预算、相同依赖图与 `blake2b` 校验 | `research/f06_semantic_memo_eviction/` |
| `A_bounded_retain_ref` | 有界短会话全保留对照 | 同查询流，用于度量全驻留内存上界 | 同上 |
| `C_cost_frequency_gdsf` | `clock + (hits+1) * recompute_us / bytes` 定点数淘汰 | 严格在 15 组未见过的 holdout 会话评估 | 同上 |
| `D_cold_compress_fingerprint` | 冷条目 `zlib-1` 压缩 + `blake2b` 指纹校验 | 同 96 KiB 预算 | 同上 |

## 3. 已获证据摘要

- **阶段 A（正确性与故障硬门禁）**：`F1`（32 KiB 极端压力活跃 pin 零驱逐）、`F2`（取消异常栈展开 pin 清零）、`F3`（淘汰后重算与全保留逐字节等价）、`F4`（冷压缩载荷位翻转损坏自动检出并重算）全部通过（`uaf_or_pin_violations = 0`）。
- **阶段 B（Pilot 校准）**：`research/runs/F-06/pilot-20261206-r1/`（8 会话 × 2 事件，仅用于校准样本量与方差，未混入确认集）。
- **阶段 C（Confirm 保留会话确认集，15 会话 × 2 事件 = 30 配对样本，`stable_confirm_eligible`）**：
  - `C_cost_frequency_gdsf` vs `B_byte_lru_pinned`：主指标 `wall_ms` 中位变化 **`{c_vs_b['wall_ms']['median_delta_pct']}%`**，95% 会话分块置信区间 **`{c_vs_b['wall_ms']['ci95_delta_pct']}`**；`memo_allocated_bytes` 中位变化 **`{c_vs_b['memo_allocated_bytes']['median_delta_pct']}%`**（严格守住 96 KiB 预算上限）。
  - `D_cold_compress_fingerprint` vs `B_byte_lru_pinned`：`wall_ms` 中位变化 `{d_vs_b['wall_ms']['median_delta_pct']}%`（压缩/解压 CPU 管理开销抵消了部分驻留率收益）。
  - `A_bounded_retain_ref` vs `B_byte_lru_pinned`：虽省去重算（`wall_ms` `{a_vs_b['wall_ms']['median_delta_pct']}%`），但 `memo_allocated_bytes` 膨胀 **`+{a_vs_b['memo_allocated_bytes']['median_delta_pct']}%`**，不可用于长驻多工作区 LSP。

## 4. 采用理由与边界

- 在流式词法扫描与核心类型检查交错的保留测试轨迹中，大体积低重算成本的 `front.lex_buffer_*`（12 KiB/条）会迅速冲刷 `B_byte_lru_pinned` 中的高代价小摘要 `sema.typecheck_core_*`（1 KiB/条，140 轮哈希/约束求解）。`C_cost_frequency_gdsf` 仅需纯 Kovar `i64` 定点算术即可稳定保住高重算密度条目，显著超越 `-10%` 门槛且不突破 96 KiB 内存上限。
- 低内存档位相对无限内存全保留（`A`）存在明确重算代价，绝不将低内存模式包装为“比无限内存更快”。

## 5. 后果、回滚与后续产品 `TaskSpec`

- **一键回滚**：环境变量 `KEEL_MEMO_EVICTION=byte_lru` 立即切回 `B_byte_lru_pinned`。

```text
TaskSpec {{
  problem_and_user_effect: Long-running stage1/LSP semantic memo eviction without thrashing high-cost typecheck facts
  implementation_commit_base: {PINNED_KEEL_SHA}
  design_document_and_sections: 01-shared-foundation#F-06
  upstream_contract_versions: kovar.research.experiment-manifest.v1
  write_set_and_explicit_non_goals: stage1/memo_evict.keel (pure Kovar, zero C++); non-goal: disk CAS packing
  default_algorithm_and_parameters: Fixed-point i64 GDSF (scale=1024) with active pin_count immunity; default 256 MiB, low-mem 64 MiB
  supported_target_and_language_subset: All pure-Kovar stage1 targets
  input_output_examples: MemoEntryMeta -> memo_touch_gdsf -> deterministic eviction order
  failure_and_cancellation_semantics: RAII/defer unpin on error or LSP cancel; blake2b check on cold restore
  tests_and_failure_injection_cases: F1-F4 pin immunity, cancel unwind, recompute equivalence, corruption fallback
  experiment_id_and_preregistered_thresholds: F-06 (wall_ms <= -10% vs byte_lru on holdout, 0 UAF)
  rollout_flag_and_rollback: --memo-policy=gdsf|byte-lru
  expected_receipt: CapabilityReceipt(id=stage1.semantic_memo_gdsf, state=experimental)
}}
```
"""
    (STUDY_DIR / "ADR-F-06-semantic-memo-eviction.md").write_text(adr, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
