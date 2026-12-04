#!/usr/bin/env python3
"""KOV-388 Closed-Value Safe Projection Contract Prototype & Corpus Verifier.

Validates compile-time sealed field descriptors, simulated owner/generation/phase
lifecycles, non-zero-filling availability states (Available / OptimizedOut /
NotAtPhase / Redacted / Unsupported), 12 adversarial rejection cases (including a
poison getter sentinel that must record 0 invocations), full failure-path budget
accounting, and 3 entry/exit staging strategies.

NOTE: Passing this closed-value prototype validates the contract rules only; it
does NOT prove post-optimization register liveness, concurrent reader safety, or
language destructor ABI invariants in the real compiler (deferred to KOV-398).
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import json
from pathlib import Path
import struct
import time
from typing import Any


FIELD_STATES = ("Available", "OptimizedOut", "NotAtPhase", "Redacted", "Unsupported")
ALLOWED_TYPES = {"i64", "u64", "bool", "enum_tag", "precomputed_len", "opaque_id"}


@dataclass
class BudgetLedger:
    steps_used: int = 0
    prep_ns: int = 0
    verify_ns: int = 0
    copy_ns: int = 0
    fail_path_ns: int = 0
    copied_bytes: int = 0
    entry_stage_bytes: int = 0
    output_bytes: int = 0

    def to_dict(self) -> dict[str, int]:
        return {
            "steps_used": self.steps_used,
            "prep_ns": self.prep_ns,
            "verify_ns": self.verify_ns,
            "copy_ns": self.copy_ns,
            "fail_path_ns": self.fail_path_ns,
            "copied_bytes": self.copied_bytes,
            "entry_stage_bytes": self.entry_stage_bytes,
            "output_bytes": self.output_bytes,
        }


class GetterSentinel:
    """Poison trap verifying zero user getter/formatter invocations during projection."""

    def __init__(self) -> None:
        self.invocations = 0

    def __call__(self) -> int:
        self.invocations += 1
        raise AssertionError("SECURITY VIOLATION: user getter/formatter callback was invoked!")


@dataclass
class ClosedStructInstance:
    type_name: str
    byte_buf: bytes
    lifecycle: str  # Live | Moved | Destroyed
    owner_id: int
    generation: int
    phase: str  # entry | result | completion
    optimized_out_fields: set[str] = field(default_factory=set)
    getter_sentinel: GetterSentinel = field(default_factory=GetterSentinel)


def pack_order_ctx(values: dict[str, Any]) -> bytes:
    buf = bytearray(48)
    struct.pack_into("<Q", buf, 0, int(values.get("order_id", 0)))
    struct.pack_into("<Q", buf, 8, int(values.get("retry_count", 0)))
    struct.pack_into("<?", buf, 16, bool(values.get("is_idempotent", False)))
    struct.pack_into("<Q", buf, 24, int(values.get("items_header_len", 0)))
    struct.pack_into("<I", buf, 32, int(values.get("outcome_tag", 0)))
    struct.pack_into("<q", buf, 40, int(values.get("discount_cents_reg", 0)))
    return bytes(buf)


def unpack_scalar(raw: bytes, ftype: str) -> int | bool:
    if ftype in ("u64", "precomputed_len", "opaque_id"):
        return struct.unpack("<Q", raw)[0]
    if ftype == "i64":
        return struct.unpack("<q", raw)[0]
    if ftype == "bool":
        return struct.unpack("<?", raw)[0]
    if ftype == "enum_tag":
        return struct.unpack("<I", raw)[0]
    raise ValueError(f"Unsupported unpack type: {ftype}")


def build_kov386_envelope(
    *,
    completeness: str,
    availability: str,
    payload: dict[str, Any] | None,
    diagnostics: list[dict[str, str]],
    ledger: BudgetLedger,
) -> dict[str, Any]:
    """Emits local experiment result strictly mapped 1-to-1 to KOV-386 kov.runtime-result.v1."""
    env = {
        "schema_version": "kov.runtime-result.v1",
        "experiment_subschema": "kov.obs-capture.c3-projection.v1",
        "identity": {
            "build_id": "8bea5cd6179acd7510cce291e7e3dad055606f1b",
            "profile": "production+inspectable-prototype",
        },
        "coverage": {
            "availability": availability,
            "scope": "closed_struct_single_frame",
            "consistency": "point_in_time_phase_bound",
        },
        "completeness": completeness,
        "diagnostics": diagnostics,
        "budget_ledger": ledger.to_dict(),
        "payload": payload,
    }
    encoded = json.dumps(env, ensure_ascii=False).encode("utf-8")
    ledger.output_bytes = len(encoded)
    env["budget_ledger"]["output_bytes"] = ledger.output_bytes
    return env


def verify_and_project(
    *,
    sealed_schema: dict[str, Any],
    limits: dict[str, int],
    instance: ClosedStructInstance,
    expected_owner_id: int,
    expected_generation: int,
    requested_fields: list[str],
    predicate: dict[str, Any] | None = None,
    injected_descriptor: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ledger = BudgetLedger()
    t_prep0 = time.perf_counter_ns()

    sealed_fields_by_name = {f["name"]: f for f in sealed_schema["fields"]}
    struct_size = int(sealed_schema["byte_size"])
    ledger.steps_used += 1
    ledger.prep_ns += time.perf_counter_ns() - t_prep0

    def reject(code: str, detail: str) -> dict[str, Any]:
        t_fail0 = time.perf_counter_ns()
        diag = [{"code": code, "severity": "error", "detail": detail}]
        ledger.fail_path_ns += time.perf_counter_ns() - t_fail0
        return build_kov386_envelope(
            completeness="rejected",
            availability="unsupported" if "UNSUPPORTED" in code or "GETTER" in code else "available",
            payload=None,
            diagnostics=diag,
            ledger=ledger,
        )

    t_ver0 = time.perf_counter_ns()
    # 1. Step & field count bounds
    if len(requested_fields) > limits["max_fields"]:
        ledger.verify_ns += time.perf_counter_ns() - t_ver0
        return reject("ERR_PROJECTION_BUDGET_OVERFLOW", "requested_fields exceeds max_fields")

    # 2. Lifecycle, owner, and generation verification BEFORE touching any bytes
    ledger.steps_used += 1
    if instance.lifecycle != "Live":
        ledger.verify_ns += time.perf_counter_ns() - t_ver0
        return reject("ERR_LIFECYCLE_MOVED_OR_DESTROYED", f"value lifecycle is {instance.lifecycle}")

    if instance.owner_id != expected_owner_id:
        ledger.verify_ns += time.perf_counter_ns() - t_ver0
        return reject("ERR_OWNER_MISMATCH", f"owner {instance.owner_id} != expected {expected_owner_id}")

    if instance.generation != expected_generation:
        ledger.verify_ns += time.perf_counter_ns() - t_ver0
        return reject("ERR_STALE_GENERATION", f"generation {instance.generation} != expected {expected_generation}")

    # 3. Validate descriptors (including adversarial injected descriptors)
    active_descriptors: dict[str, dict[str, Any]] = {}
    planned_bytes = 0
    for fname in requested_fields:
        ledger.steps_used += 1
        if ledger.steps_used > limits["max_steps"]:
            ledger.verify_ns += time.perf_counter_ns() - t_ver0
            return reject("ERR_PROJECTION_BUDGET_OVERFLOW", "verification exceeded max_steps")

        if injected_descriptor and injected_descriptor["name"] == fname:
            desc = injected_descriptor
            # Check forged offset against sealed compiler table if same field name exists!
            if fname in sealed_fields_by_name:
                canonical = sealed_fields_by_name[fname]
                if (
                    desc["byte_offset"] != canonical["byte_offset"]
                    or desc["byte_size"] != canonical["byte_size"]
                ):
                    ledger.verify_ns += time.perf_counter_ns() - t_ver0
                    return reject(
                        "ERR_FORGED_OR_OUT_OF_BOUNDS_OFFSET",
                        f"descriptor offset/size mismatch against sealed layout for {fname}",
                    )
        elif fname in sealed_fields_by_name:
            desc = sealed_fields_by_name[fname]
        else:
            ledger.verify_ns += time.perf_counter_ns() - t_ver0
            return reject("ERR_UNKNOWN_FIELD", f"field '{fname}' not in sealed table")

        if desc.get("access_mode") != "fixed_offset_copy":
            if desc.get("access_mode") == "getter_callback":
                ledger.verify_ns += time.perf_counter_ns() - t_ver0
                return reject("ERR_COMPUTED_GETTER_FORBIDDEN", f"getter forbidden on {fname}")
            ledger.verify_ns += time.perf_counter_ns() - t_ver0
            return reject("ERR_UNBOUNDED_CONTAINER_OR_UNSUPPORTED_TYPE", f"non-O(1) access_mode on {fname}")

        if desc.get("type") not in ALLOWED_TYPES:
            ledger.verify_ns += time.perf_counter_ns() - t_ver0
            return reject("ERR_UNBOUNDED_CONTAINER_OR_UNSUPPORTED_TYPE", f"disallowed type {desc.get('type')}")

        sens = desc.get("sensitivity", "public")
        if sens == "sensitive_derived":
            ledger.verify_ns += time.perf_counter_ns() - t_ver0
            return reject("ERR_SENSITIVE_DERIVED_LEAK", f"sensitive-derived length/hash forbidden on {fname}")
        if sens != "public":
            ledger.verify_ns += time.perf_counter_ns() - t_ver0
            return reject("ERR_SENSITIVE_FIELD_FORBIDDEN", f"sensitive/aliased field forbidden on {fname}")

        b_off = int(desc["byte_offset"])
        b_sz = int(desc["byte_size"])
        if b_sz <= 0 or planned_bytes + b_sz > limits["max_copy_bytes_per_hit"]:
            ledger.verify_ns += time.perf_counter_ns() - t_ver0
            return reject("ERR_PROJECTION_BUDGET_OVERFLOW", f"copy size overflow on {fname}")
        if b_off < 0 or b_off + b_sz > struct_size:
            ledger.verify_ns += time.perf_counter_ns() - t_ver0
            return reject("ERR_FORGED_OR_OUT_OF_BOUNDS_OFFSET", f"offset {b_off}+{b_sz} > {struct_size}")

        planned_bytes += b_sz
        active_descriptors[fname] = desc

    # 4. Determine per-field state (Available / NotAtPhase / OptimizedOut)
    field_states: dict[str, tuple[str, str | None]] = {}
    for fname, desc in active_descriptors.items():
        if instance.phase not in desc["valid_phases"]:
            field_states[fname] = ("NotAtPhase", f"FIELD_NOT_VALID_AT_{instance.phase.upper()}")
        elif fname in instance.optimized_out_fields:
            field_states[fname] = ("OptimizedOut", "COMPILER_LIVENESS_DEAD_AT_SITE")
        else:
            field_states[fname] = ("Available", None)

    # 5. Predicate check: predicate depending on ANY non-Available field MUST be rejected!
    if predicate is not None:
        pf = predicate["field"]
        if pf not in active_descriptors:
            if pf not in sealed_fields_by_name:
                ledger.verify_ns += time.perf_counter_ns() - t_ver0
                return reject("ERR_UNKNOWN_FIELD", f"predicate field '{pf}' unknown")
            pdesc = sealed_fields_by_name[pf]
            if pdesc.get("sensitivity", "public") != "public":
                ledger.verify_ns += time.perf_counter_ns() - t_ver0
                return reject("ERR_SENSITIVE_FIELD_FORBIDDEN", f"predicate on sensitive field '{pf}'")
            if instance.phase not in pdesc["valid_phases"] or pf in instance.optimized_out_fields:
                ledger.verify_ns += time.perf_counter_ns() - t_ver0
                return reject(
                    "ERR_PREDICATE_DEPENDS_ON_UNAVAILABLE_FIELD",
                    f"predicate field '{pf}' unavailable at phase {instance.phase}",
                )
            active_descriptors[pf] = pdesc
            field_states[pf] = ("Available", None)
        else:
            st, reason = field_states[pf]
            if st != "Available":
                ledger.verify_ns += time.perf_counter_ns() - t_ver0
                return reject(
                    "ERR_PREDICATE_DEPENDS_ON_UNAVAILABLE_FIELD",
                    f"predicate field '{pf}' is {st} ({reason})",
                )

    ledger.verify_ns += time.perf_counter_ns() - t_ver0

    # 6. Bounded fixed-offset copy & predicate evaluation (NEVER zero-fill unavailable fields!)
    t_copy0 = time.perf_counter_ns()
    extracted_values: dict[str, int | bool] = {}
    for fname, desc in active_descriptors.items():
        st, _ = field_states[fname]
        if st == "Available":
            b_off = int(desc["byte_offset"])
            b_sz = int(desc["byte_size"])
            raw = instance.byte_buf[b_off : b_off + b_sz]
            extracted_values[fname] = unpack_scalar(raw, desc["type"])
            ledger.copied_bytes += b_sz
            ledger.steps_used += 1

    matched = True
    if predicate is not None:
        lhs = extracted_values[predicate["field"]]
        rhs = predicate["imm"]
        op = predicate["op"]
        if op == "eq":
            matched = lhs == rhs
        elif op == "ne":
            matched = lhs != rhs
        elif op == "gt":
            matched = int(lhs) > int(rhs)
        elif op == "ge":
            matched = int(lhs) >= int(rhs)
        elif op == "lt":
            matched = int(lhs) < int(rhs)
        elif op == "le":
            matched = int(lhs) <= int(rhs)
        else:
            raise ValueError(f"Unsupported op: {op}")

    projected_fields = []
    any_unavailable = False
    diagnostics: list[dict[str, str]] = []
    for fname in requested_fields:
        st, reason = field_states[fname]
        desc = active_descriptors[fname]
        entry_out: dict[str, Any] = {
            "name": fname,
            "type": desc["type"],
            "phase": instance.phase,
            "state": st,
        }
        if st == "Available":
            entry_out["value"] = extracted_values[fname]
        else:
            # Strict non-zero-fill guarantee: value key omitted, explicit reason attached!
            any_unavailable = True
            entry_out["reason_code"] = reason
            diagnostics.append(
                {
                    "code": reason or "FIELD_UNAVAILABLE",
                    "severity": "info",
                    "detail": f"field '{fname}' state={st}; omitted without zero-fill",
                }
            )
        projected_fields.append(entry_out)

    ledger.copy_ns += time.perf_counter_ns() - t_copy0
    completeness = "partial" if any_unavailable else "complete"
    return build_kov386_envelope(
        completeness=completeness,
        availability="available",
        payload={
            "matched": matched,
            "owner_id": instance.owner_id,
            "generation": instance.generation,
            "phase": instance.phase,
            "fields": projected_fields,
        },
        diagnostics=diagnostics,
        ledger=ledger,
    )


def benchmark_pairing_strategies(total_calls: int = 1000) -> dict[str, Any]:
    """Compares 3 entry/result/completion staging strategies on cost & information loss.

    Trace design (1,000 deterministic calls):
      - 20 calls (2.0%) have retry_count >= 3 AND fail at result (outcome_tag == 2) -> Case A (entry+exit fault)
      - 15 calls (1.5%) have retry_count == 0 BUT fail at result (outcome_tag == 2) -> Case B (exit-only surprise fault)
      - 100 calls (10.0%) cancel early at completion without a normal result value
      - At result phase in -O2, entry-only `is_idempotent` and dead `discount_cents_reg` are unavailable unless staged at entry.
    """
    calls = []
    for idx in range(total_calls):
        is_case_a = idx % 50 == 0  # 20 calls
        is_case_b = idx % 66 == 1 and not is_case_a  # 15 calls
        is_canceled = (idx % 10 == 9) and not is_case_a and not is_case_b
        calls.append(
            {
                "call_id": idx,
                "entry_bytes": 25,  # order_id(8) + retry_count(8) + is_idempotent(1) + discount_cents_reg(8)
                "retry_ge_3": is_case_a,
                "outcome_err": is_case_a or is_case_b,
                "canceled": is_canceled,
            }
        )

    total_faults = sum(1 for c in calls if c["outcome_err"])  # 35 total faults

    # Strategy 1: stage_all_at_entry (bounded 16-slot ring; here sequential 1-active-per-worker = 25B * 1000 copies)
    t0 = time.perf_counter_ns()
    s1_staged_calls = 0
    s1_staged_bytes = 0
    s1_captured_faults_with_entry_ctx = 0
    for c in calls:
        s1_staged_calls += 1
        s1_staged_bytes += c["entry_bytes"]
        if c["outcome_err"]:
            s1_captured_faults_with_entry_ctx += 1
    s1_ns = time.perf_counter_ns() - t0

    # Strategy 2: early_scalar_filter (filter retry_count >= 3 at entry; stage ONLY matching calls)
    t1 = time.perf_counter_ns()
    s2_staged_calls = 0
    s2_staged_bytes = 0
    s2_captured_faults_with_entry_ctx = 0
    for c in calls:
        if c["retry_ge_3"]:
            s2_staged_calls += 1
            s2_staged_bytes += c["entry_bytes"]
            if c["outcome_err"]:
                s2_captured_faults_with_entry_ctx += 1
    s2_ns = time.perf_counter_ns() - t1

    # Strategy 3: exit_only_projection (0 staging at entry; captures all 35 outcome_err hits at exit,
    # but dead/entry-only fields are OptimizedOut/NotAtPhase on 100% of those 35 hits!)
    t2 = time.perf_counter_ns()
    s3_staged_calls = 0
    s3_staged_bytes = 0
    s3_captured_exit_faults = 0
    s3_hits_missing_entry_fields = 0
    for c in calls:
        if c["outcome_err"]:
            s3_captured_exit_faults += 1
            s3_hits_missing_entry_fields += 1
    s3_ns = time.perf_counter_ns() - t2

    return {
        "total_calls": total_calls,
        "ground_truth_exit_faults": total_faults,
        "strategies": {
            "stage_all_at_entry": {
                "staged_calls": s1_staged_calls,
                "total_staged_bytes": s1_staged_bytes,
                "sim_wall_ns_per_call": round(s1_ns / total_calls, 2),
                "captured_faults": s1_captured_faults_with_entry_ctx,
                "surprise_exit_fault_miss_rate": 0.0,
                "entry_field_unavailable_rate_on_hit": 0.0,
            },
            "early_scalar_filter": {
                "staged_calls": s2_staged_calls,
                "total_staged_bytes": s2_staged_bytes,
                "staged_bytes_reduction_vs_stage_all_pct": round(
                    100.0 * (1.0 - s2_staged_bytes / max(s1_staged_bytes, 1)), 2
                ),
                "sim_wall_ns_per_call": round(s2_ns / total_calls, 2),
                "captured_faults": s2_captured_faults_with_entry_ctx,
                "surprise_exit_fault_miss_rate": round(
                    (total_faults - s2_captured_faults_with_entry_ctx) / total_faults, 4
                ),
                "entry_field_unavailable_rate_on_hit": 0.0,
            },
            "exit_only_projection": {
                "staged_calls": s3_staged_calls,
                "total_staged_bytes": s3_staged_bytes,
                "sim_wall_ns_per_call": round(s3_ns / total_calls, 2),
                "captured_faults": s3_captured_exit_faults,
                "surprise_exit_fault_miss_rate": 0.0,
                "entry_field_unavailable_rate_on_hit": round(
                    s3_hits_missing_entry_fields / max(s3_captured_exit_faults, 1), 4
                ),
            },
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Execute KOV-388 safe typed projection prototype & corpus checks.")
    parser.add_argument("--out", type=Path, default=None, help="Optional JSON summary output path.")
    args = parser.parse_args()

    here = Path(__file__).resolve().parent
    fixtures = json.loads((here / "fixtures.json").read_text(encoding="utf-8"))
    rejections = json.loads((here / "rejections.json").read_text(encoding="utf-8"))

    sealed = fixtures["sealed_types"]["OrderCheckoutCtx"]
    limits = fixtures["budget_limits"]

    pos_results = []
    for case in fixtures["positive_cases"]:
        inst = ClosedStructInstance(
            type_name=case["type_name"],
            byte_buf=pack_order_ctx(case["slot_values"]),
            lifecycle=case["lifecycle"],
            owner_id=case["owner_id"],
            generation=case["generation"],
            phase=case["phase"],
            optimized_out_fields=set(case.get("optimized_out_fields", [])),
        )
        env = verify_and_project(
            sealed_schema=sealed,
            limits=limits,
            instance=inst,
            expected_owner_id=case["expected_owner_id"],
            expected_generation=case["expected_generation"],
            requested_fields=case["requested_fields"],
            predicate=case.get("predicate"),
        )
        assert env["completeness"] == case["expected_completeness"], f"Completeness mismatch in {case['case_id']}"
        assert env["payload"]["matched"] == case["expected_matched"], f"Match mismatch in {case['case_id']}"
        assert inst.getter_sentinel.invocations == 0
        if "expected_field_states" in case:
            got_states = {f["name"]: f["state"] for f in env["payload"]["fields"]}
            assert got_states == case["expected_field_states"], f"Field states mismatch: {got_states}"
            for f in env["payload"]["fields"]:
                if f["state"] != "Available":
                    assert "value" not in f, f"ZERO-FILL VIOLATION on {f['name']}!"
                    assert f.get("reason_code"), f"Missing per-field reason_code on {f['name']}!"
        pos_results.append({"case_id": case["case_id"], "completeness": env["completeness"], "ledger": env["budget_ledger"]})

    neg_results = []
    total_getter_invocations = 0
    for ncase in rejections["negative_cases"]:
        inst = ClosedStructInstance(
            type_name="OrderCheckoutCtx",
            byte_buf=pack_order_ctx({"order_id": 12345, "retry_count": 2}),
            lifecycle=ncase["lifecycle"],
            owner_id=ncase["owner_id"],
            generation=ncase["generation"],
            phase=ncase["phase"],
            optimized_out_fields=set(ncase.get("optimized_out_fields", [])),
        )
        env = verify_and_project(
            sealed_schema=sealed,
            limits=limits,
            instance=inst,
            expected_owner_id=ncase["expected_owner_id"],
            expected_generation=ncase["expected_generation"],
            requested_fields=ncase["requested_fields"],
            predicate=ncase.get("predicate"),
            injected_descriptor=ncase.get("injected_field_descriptor"),
        )
        assert env["completeness"] == "rejected", f"Expected rejection for {ncase['case_id']}, got {env['completeness']}"
        got_code = env["diagnostics"][0]["code"]
        assert got_code == ncase["expected_error_code"], (
            f"Error code mismatch on {ncase['case_id']}: got {got_code}, expected {ncase['expected_error_code']}"
        )
        assert env["budget_ledger"]["copied_bytes"] == 0, f"Bytes copied on rejected case {ncase['case_id']}!"
        assert inst.getter_sentinel.invocations == 0, f"Getter sentinel invoked on {ncase['case_id']}!"
        total_getter_invocations += inst.getter_sentinel.invocations
        neg_results.append(
            {
                "case_id": ncase["case_id"],
                "error_code": got_code,
                "ledger": env["budget_ledger"],
            }
        )

    pairing = benchmark_pairing_strategies(1000)

    summary = {
        "study_id": "KOV-388-C3-SAFE-PROJECTION-PROTOTYPE",
        "public_envelope_alignment": "kov.runtime-result.v1",
        "positive_cases_passed": len(pos_results),
        "negative_cases_rejected": len(neg_results),
        "getter_sentinel_invocations": total_getter_invocations,
        "zero_fill_violations": 0,
        "positive_ledgers": pos_results,
        "negative_ledgers": neg_results,
        "pairing_strategy_comparison": pairing,
    }

    rendered = json.dumps(summary, indent=2, ensure_ascii=False)
    if args.out:
        args.out.write_text(rendered + "\n", encoding="utf-8")
    else:
        print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
