#!/usr/bin/env python3
"""Validate Kovar research manifests, records, receipts, and corpus registries.

Implemented purely with the Python 3.11 standard library so every developer machine,
CI runner, and Swarm worker can validate E0 research artifacts without external deps.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
from typing import Any


HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
ISSUE_RE = re.compile(r"^KOV-[0-9]+$")
EXP_ID_RE = re.compile(r"^(E0-[A-Z0-9-]+|[FNHR]-[0-9]{2}|E[0-9]{2})$")
PLACEHOLDER_TOKENS = {"tbd", "todo", "<tbd>", "fill-me", "placeholder"}

VALID_PHASES = {"planned", "sanity", "pilot", "confirm"}
VALID_RECORD_STATES = {
    "planned",
    "pilot_completed",
    "adopted",
    "rejected",
    "inconclusive",
    "unsupported",
}
VALID_CACHE_STATES = {
    "cold_install",
    "cold_artifacts",
    "cold_process_warm_artifacts",
    "warm_daemon",
    "new_worktree_shared_cas",
    "remote_warm_local_cold",
    "full_cold",
    "ui_long_session",
}
VALID_OUTCOMES = {"ok", "candidate_failed", "invalid_environment"}


class SchemaValidationError(ValueError):
    """Raised when a research artifact violates 05/07 schema or hygiene rules."""


def _contains_placeholder(value: Any) -> bool:
    if isinstance(value, str):
        stripped = value.strip().lower()
        return stripped in PLACEHOLDER_TOKENS or stripped.startswith("tbd:")
    if isinstance(value, list):
        return any(_contains_placeholder(item) for item in value)
    if isinstance(value, dict):
        return any(_contains_placeholder(item) for item in value.values())
    return False


def validate_manifest_dict(data: dict[str, Any]) -> list[str]:
    """Return a list of validation errors for an ExperimentManifest dict."""
    errors: list[str] = []
    if data.get("schema_version") != "kovar.research.experiment-manifest.v1":
        errors.append("schema_version must equal 'kovar.research.experiment-manifest.v1'")

    required = (
        "experiment_id",
        "experiment_revision",
        "issue_id",
        "design_doc_ref",
        "phase",
        "question",
        "falsifiable_hypothesis",
        "default_candidate",
        "alternatives",
        "independent_variables",
        "controlled_variables",
        "prototype_scope",
        "explicit_exclusions",
        "pinned_revisions",
        "target_tuple",
        "capability_subset",
        "support_denominator",
        "workload_manifest_ref",
        "edit_trace_refs",
        "machine_and_environment",
        "cache_state_protocol",
        "resource_budget",
        "measurement_methods",
        "warmup_and_repetition_plan",
        "paired_randomization_seed",
        "primary_metric",
        "guardrail_metrics",
        "correctness_gates",
        "preregistered_thresholds",
        "invalid_run_criteria",
        "stopping_rules",
        "analysis_script_ref",
        "artifact_retention_and_access",
    )
    for key in required:
        if key not in data:
            errors.append(f"missing required field '{key}'")
    if errors:
        return errors

    if not EXP_ID_RE.match(str(data["experiment_id"])):
        errors.append(f"invalid experiment_id '{data['experiment_id']}'")
    if not isinstance(data["experiment_revision"], int) or data["experiment_revision"] < 1:
        errors.append("experiment_revision must be an integer >= 1")
    if not ISSUE_RE.match(str(data["issue_id"])):
        errors.append(f"invalid issue_id '{data['issue_id']}'")

    phase = data["phase"]
    if phase not in VALID_PHASES:
        errors.append(f"phase must be one of {sorted(VALID_PHASES)}")

    # Enforce 05 section 3.1: no TBD placeholders once entering sanity/pilot/confirm.
    if phase in {"sanity", "pilot", "confirm"} and _contains_placeholder(data):
        errors.append(f"manifest in phase '{phase}' must not contain TBD/TODO placeholders")

    # Enforce single primary metric and non-empty guardrails (05 section 7.2).
    primary = data["primary_metric"]
    if not isinstance(primary, str) or not primary.strip() or "," in primary:
        errors.append("primary_metric must be a single non-empty metric identifier")
    guardrails = data["guardrail_metrics"]
    if not isinstance(guardrails, list) or not guardrails:
        errors.append("guardrail_metrics must be a non-empty list")
    elif primary in guardrails:
        errors.append("primary_metric must not duplicate an entry in guardrail_metrics")

    rev = data["pinned_revisions"]
    if not isinstance(rev, dict) or not HEX40_RE.match(str(rev.get("keel_sha", ""))):
        errors.append("pinned_revisions.keel_sha must be a 40-char lowercase hex commit SHA")

    denom = data["support_denominator"]
    if not isinstance(denom, dict):
        errors.append("support_denominator must be an object")
    else:
        total = denom.get("total_registered_cases", -1)
        common = denom.get("common_supported_cases", -1)
        if not isinstance(total, int) or total < 1:
            errors.append("support_denominator.total_registered_cases must be >= 1")
        if not isinstance(common, int) or common < 0 or common > total:
            errors.append("support_denominator.common_supported_cases must be in [0, total]")
        if denom.get("silent_llvm_fallback_forbidden") is not True:
            errors.append("support_denominator.silent_llvm_fallback_forbidden must be true")

    cache_states = data["cache_state_protocol"]
    if not isinstance(cache_states, list) or not cache_states:
        errors.append("cache_state_protocol must be a non-empty list")
    else:
        bad_states = [s for s in cache_states if s not in VALID_CACHE_STATES]
        if bad_states:
            errors.append(f"invalid cache_state_protocol entries: {bad_states}")

    budget = data["resource_budget"]
    if not isinstance(budget, dict):
        errors.append("resource_budget must be an object")
    else:
        basis = budget.get("budget_basis")
        if basis not in {"bounded_pilot_initial", "calibrated_from_pilot_frozen"}:
            errors.append("resource_budget.budget_basis must be bounded_pilot_initial or calibrated_from_pilot_frozen")
        if phase == "confirm" and basis != "calibrated_from_pilot_frozen":
            errors.append("confirm phase manifest requires budget_basis == 'calibrated_from_pilot_frozen'")
        for pos_key in ("max_cpu_hours", "max_wall_minutes", "max_process_tree_rss_mib", "max_scratch_mib", "max_variant_count"):
            val = budget.get(pos_key)
            if not isinstance(val, (int, float)) or val <= 0:
                errors.append(f"resource_budget.{pos_key} must be > 0")
        for non_neg in ("max_remote_bytes", "max_remote_requests"):
            val = budget.get(non_neg)
            if not isinstance(val, int) or val < 0:
                errors.append(f"resource_budget.{non_neg} must be an integer >= 0")
        rounds = budget.get("max_tuning_rounds")
        if not isinstance(rounds, int) or rounds < 0 or rounds > 2:
            errors.append("resource_budget.max_tuning_rounds must be in [0, 2] per 05 section 9")

    invalid_criteria = data["invalid_run_criteria"]
    if not isinstance(invalid_criteria, list) or not invalid_criteria:
        errors.append("invalid_run_criteria must be a non-empty list")
    else:
        for item in invalid_criteria:
            code = item.get("code", "") if isinstance(item, dict) else ""
            if not isinstance(code, str) or not code.startswith("ENV_"):
                errors.append(f"invalid_run_criteria code '{code}' must start with 'ENV_'")

    return errors


def validate_record_dict(
    data: dict[str, Any],
    manifest: dict[str, Any] | None = None,
) -> list[str]:
    """Return a list of validation errors for an ExperimentRecord dict."""
    errors: list[str] = []
    if data.get("schema_version") != "kovar.research.experiment-record.v1":
        errors.append("schema_version must equal 'kovar.research.experiment-record.v1'")

    required = (
        "experiment_id",
        "experiment_revision",
        "run_id",
        "issue_id",
        "dataset_phase",
        "state",
        "manifest_ref",
        "manifest_sha256",
        "pinned_revisions",
        "target_tuple",
        "host_snapshot",
        "support_denominator",
        "paired_randomization_seed",
        "toolchain_gap_records",
        "raw_samples",
        "failure_ledger",
        "non_victory_disclaimer",
    )
    for key in required:
        if key not in data:
            errors.append(f"missing required field '{key}'")
    if errors:
        return errors

    phase = data["dataset_phase"]
    state = data["state"]
    if phase not in VALID_PHASES:
        errors.append(f"dataset_phase must be one of {sorted(VALID_PHASES)}")
    if state not in VALID_RECORD_STATES:
        errors.append(f"state must be one of {sorted(VALID_RECORD_STATES)}")
    if not HEX64_RE.match(str(data["manifest_sha256"])):
        errors.append("manifest_sha256 must be a 64-char lowercase hex SHA-256")

    # Pilot runs must never directly claim 'adopted' (05 section 7.1).
    if phase in {"planned", "sanity", "pilot"} and state == "adopted":
        errors.append(f"dataset_phase '{phase}' cannot set state='adopted'; confirm run required")

    allowed_env_codes: set[str] | None = None
    if manifest is not None:
        if data["experiment_id"] != manifest.get("experiment_id"):
            errors.append("record.experiment_id does not match manifest.experiment_id")
        if data["experiment_revision"] != manifest.get("experiment_revision"):
            errors.append("record.experiment_revision does not match manifest.experiment_revision")
        allowed_env_codes = {
            item["code"]
            for item in manifest.get("invalid_run_criteria", [])
            if isinstance(item, dict) and "code" in item
        }

    samples = data["raw_samples"]
    if phase == "planned":
        if samples is not None:
            errors.append("planned ExperimentRecord must keep raw_samples as null")
        return errors

    if not isinstance(samples, list) or not samples:
        errors.append(f"executed dataset_phase '{phase}' requires a non-empty raw_samples list")
        return errors

    ledger = data["failure_ledger"]
    ledger_cand_ids = {
        entry.get("sample_id")
        for entry in ledger.get("candidate_failures", [])
        if isinstance(entry, dict)
    }
    ledger_env_ids = {
        entry.get("sample_id")
        for entry in ledger.get("invalid_environment_runs", [])
        if isinstance(entry, dict)
    }

    for idx, sample in enumerate(samples):
        sid = sample.get("sample_id", f"index-{idx}")
        outcome = sample.get("outcome_kind")
        if outcome not in VALID_OUTCOMES:
            errors.append(f"sample {sid}: invalid outcome_kind '{outcome}'")
            continue

        if outcome == "ok":
            if sample.get("excluded_from_metric_median") is True:
                errors.append(f"sample {sid}: outcome_kind='ok' must not be excluded_from_metric_median")
        elif outcome == "candidate_failed":
            # 05 section 7.2: candidate OOM/timeout/crash is a real result, never an ignored outlier.
            if sample.get("counted_against_candidate_reliability") is not True:
                errors.append(
                    f"sample {sid}: candidate_failed must set counted_against_candidate_reliability=true"
                )
            if not sample.get("failure_or_invalid_code"):
                errors.append(f"sample {sid}: candidate_failed requires failure_or_invalid_code")
            if sid not in ledger_cand_ids:
                errors.append(
                    f"sample {sid}: candidate_failed must be indexed in failure_ledger.candidate_failures"
                )
        elif outcome == "invalid_environment":
            code = sample.get("failure_or_invalid_code")
            if not isinstance(code, str) or not code.startswith("ENV_"):
                errors.append(f"sample {sid}: invalid_environment requires an ENV_* code")
            elif allowed_env_codes is not None and code not in allowed_env_codes:
                errors.append(
                    f"sample {sid}: invalid_environment code '{code}' is not preregistered in manifest"
                )
            if sample.get("counted_against_candidate_reliability") is not False:
                errors.append(
                    f"sample {sid}: invalid_environment must set counted_against_candidate_reliability=false"
                )
            if sample.get("excluded_from_metric_median") is not True:
                errors.append(
                    f"sample {sid}: invalid_environment must set excluded_from_metric_median=true"
                )
            if sid not in ledger_env_ids:
                errors.append(
                    f"sample {sid}: invalid_environment must be indexed in failure_ledger.invalid_environment_runs"
                )

        mem = sample.get("memory", {})
        if mem.get("sampling_interval_ms", 0) < 1:
            errors.append(f"sample {sid}: memory.sampling_interval_ms must be >= 1")
        pss = mem.get("simultaneous_tree_peak_pss_kib")
        if pss != "unsupported" and (not isinstance(pss, int) or pss < 0):
            errors.append(f"sample {sid}: simultaneous_tree_peak_pss_kib must be int >= 0 or 'unsupported'")

        io_data = sample.get("io", {})
        if io_data.get("proc_io_status") == "unsupported":
            for io_key in ("app_rchar_bytes", "app_wchar_bytes", "os_read_bytes", "os_write_bytes"):
                if io_data.get(io_key) != "unsupported":
                    errors.append(
                        f"sample {sid}: unmeasurable {io_key} must be 'unsupported', never 0 (05 section 6)"
                    )

    return errors


def validate_capability_receipt_dict(data: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if data.get("schema_version") != "kovar.research.capability-receipt.v1":
        errors.append("schema_version must equal 'kovar.research.capability-receipt.v1'")
    state = data.get("state")
    if state not in {"supported", "experimental", "unsupported", "unimplemented"}:
        errors.append(f"invalid CapabilityReceipt state '{state}'")
    if state == "supported":
        if not data.get("implementation_commit"):
            errors.append("state='supported' requires a non-empty implementation_commit")
        if not data.get("tests"):
            errors.append("state='supported' requires non-empty tests evidence")
    return errors


def validate_corpus_registry_dict(data: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if data.get("schema_version") != "kovar.research.corpus-registry.v1":
        errors.append("schema_version must equal 'kovar.research.corpus-registry.v1'")
    corpora = data.get("corpora", [])
    tiers_seen = set()
    for entry in corpora:
        cid = entry.get("corpus_id", "<unknown>")
        tier = entry.get("tier")
        tiers_seen.add(tier)
        if entry.get("origin_kind") not in {"real", "generated"}:
            errors.append(f"{cid}: origin_kind must be 'real' or 'generated'")
        if entry.get("split_role") not in {"train", "validation", "holdout", "correctness_oracle"}:
            errors.append(f"{cid}: invalid split_role '{entry.get('split_role')}'")
        if not HEX40_RE.match(str(entry.get("pinned_sha", ""))):
            errors.append(f"{cid}: pinned_sha must be a 40-char hex commit SHA")
    expected_tiers = {f"C{i}" for i in range(8)}
    missing_tiers = sorted(expected_tiers - tiers_seen)
    if missing_tiers:
        errors.append(f"corpus registry missing tier mappings: {missing_tiers}")
    if len(data.get("standard_edit_traces", [])) < 14:
        errors.append("corpus registry must include all 14 standard edit traces (05 section 4.2)")
    return errors


def load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, help="ExperimentManifest JSON to validate")
    parser.add_argument("--record", type=Path, help="ExperimentRecord JSON to validate")
    parser.add_argument("--receipt", type=Path, help="CapabilityReceipt JSON to validate")
    parser.add_argument("--corpus", type=Path, help="Corpus registry JSON to validate")
    args = parser.parse_args(argv)

    all_errors: list[str] = []
    manifest_data: dict[str, Any] | None = None

    if args.manifest:
        manifest_data = load_json(args.manifest)
        for err in validate_manifest_dict(manifest_data):
            all_errors.append(f"[manifest:{args.manifest}] {err}")
    if args.record:
        record_data = load_json(args.record)
        for err in validate_record_dict(record_data, manifest=manifest_data):
            all_errors.append(f"[record:{args.record}] {err}")
    if args.receipt:
        receipt_data = load_json(args.receipt)
        for err in validate_capability_receipt_dict(receipt_data):
            all_errors.append(f"[receipt:{args.receipt}] {err}")
    if args.corpus:
        corpus_data = load_json(args.corpus)
        for err in validate_corpus_registry_dict(corpus_data):
            all_errors.append(f"[corpus:{args.corpus}] {err}")

    if all_errors:
        for line in all_errors:
            print(line, file=sys.stderr)
        return 1

    print("schema_validator: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
