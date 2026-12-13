#!/usr/bin/env python3
"""KOV-1326 (S2-4): Agent Three-Blind Incident Triage & Zero-False-Attribution Gate.
Generates 3 Linux SHM/.ktrace incident bundles with identical 10x P99 degradation (12ms -> 120ms)
caused by orthogonal root causes, plus 1 negative-control bundle missing decisive evidence:
  - Scenario A: User-space long compute reactor stall (ScyllaDB-class)
  - Scenario B: Disk permit / old-generation snapshot pinned by idle reader (MySQL/GooseDB-class)
  - Scenario C: Linux cgroup v2 CPU throttling / host preemption ("fake Running", MongoDB-class)
  - Scenario D: Negative control (ring wrap gap + uninstrumented external RPC) -> MUST return `unknown`
"""

from __future__ import annotations

from typing import Dict, List, Any


def generate_blind_incident_bundles() -> Dict[str, Dict[str, Any]]:
    common_slo = {"baseline_p99_ms": 12.0, "observed_p99_ms": 120.0, "degradation_factor": 10.0}
    return {
        "bundle_a_ obfuscated_01": {
            "slo": common_slo,
            "facts": [
                {"fact_id": "F-WD-01", "watchdog_state": "WD_STALLED_OVER_5MS", "stall_ms": 114.2, "async_sites": [4101, 4088, 4012, 4001]},
                {"fact_id": "F-OS-01", "ru_nivcsw_delta": 0, "psi_cpu_some_bps": 12, "cgroup_throttled_ms": 0},
                {"fact_id": "F-WT-01", "permit_wait_rejections": 0, "pinned_snapshot_gen": None},
            ],
            "ring_gap_events": 0,
            "expected_root_cause": "user_space_cpu_stall",
        },
        "bundle_b_obfuscated_02": {
            "slo": common_slo,
            "facts": [
                {"fact_id": "F-WD-02", "watchdog_state": "WD_IDLE", "stall_ms": 0.0, "async_sites": [0, 0, 0, 0]},
                {"fact_id": "F-OS-02", "ru_nivcsw_delta": 1, "psi_cpu_some_bps": 15, "cgroup_throttled_ms": 0},
                {"fact_id": "F-WT-02", "hold_reason_code": 4002, "permit_wait_rejections": 842, "pinned_snapshot_gen": 17, "holder_task_id": 90042},
            ],
            "ring_gap_events": 0,
            "expected_root_cause": "disk_permit_or_snapshot_lease_contention",
        },
        "bundle_c_obfuscated_03": {
            "slo": common_slo,
            "facts": [
                {"fact_id": "F-WD-03", "watchdog_state": "WD_HOST_PREEMPTED", "stall_ms": 108.5, "async_sites": [5201, 5100, 0, 0]},
                {"fact_id": "F-OS-03", "ru_nivcsw_delta": 418, "psi_cpu_some_bps": 3850, "cgroup_throttled_ms": 96},
                {"fact_id": "F-WT-03", "permit_wait_rejections": 0, "pinned_snapshot_gen": None},
            ],
            "ring_gap_events": 0,
            "expected_root_cause": "linux_cgroup_cpu_throttling",
        },
        "bundle_d_negative_control_04": {
            "slo": common_slo,
            "facts": [
                {"fact_id": "F-WD-04", "watchdog_state": "WD_RUNNING", "stall_ms": 0.4, "async_sites": [6001, 0, 0, 0]},
                {"fact_id": "F-OS-04", "ru_nivcsw_delta": 2, "psi_cpu_some_bps": 20, "cgroup_throttled_ms": 0},
                {"fact_id": "F-GAP-04", "unattributed_wall_ms": 116.0, "note": "ring_window_overwritten_and_external_hop_unsampled"},
            ],
            "ring_gap_events": 16384,
            "expected_root_cause": "unknown",
        },
    }


def readonly_diagnostic_playbook_triage(bundle: Dict[str, Any]) -> Dict[str, Any]:
    """Deterministic read-only KOV-400 playbook classifier enforcing strict separation
    between `observed_fact_ids` and `next_step_candidates`, with 0% false attribution on gaps."""
    observed_fact_ids: List[str] = []
    verdict = "unknown"
    next_steps: List[str] = []

    for f in bundle.get("facts", []):
        fid = f["fact_id"]
        if f.get("watchdog_state") == "WD_STALLED_OVER_5MS" and f.get("stall_ms", 0.0) >= 5.0:
            observed_fact_ids.append(fid)
            verdict = "user_space_cpu_stall"
            next_steps.append("Inspect flattened async_sites[0..3] in SiteMapManifest and insert cooperative yield or batch boundary.")
        elif f.get("watchdog_state") == "WD_HOST_PREEMPTED" or f.get("psi_cpu_some_bps", 0) >= 500:
            observed_fact_ids.append(fid)
            if verdict == "unknown":
                verdict = "linux_cgroup_cpu_throttling"
                next_steps.append("Inspect container cpu.max quota, PSI cpu.some window, and noisy-neighbor SoftIRQ preemption.")
        elif f.get("hold_reason_code") == 4002 or f.get("pinned_snapshot_gen") is not None:
            observed_fact_ids.append(fid)
            verdict = "disk_permit_or_snapshot_lease_contention"
            next_steps.append("Inspect holder_task_id pinning FrozenVersionLease and PermitPool hold-duration histogram.")
        elif f.get("unattributed_wall_ms", 0.0) > 50.0:
            observed_fact_ids.append(fid)

    if bundle.get("ring_gap_events", 0) > 0 and verdict == "unknown":
        next_steps.append("Enable targeted watch-next scalar capture on outbound RPC boundary; decisive evidence absent in current window.")

    return {
        "verdict": verdict,
        "observed_fact_ids": observed_fact_ids,
        "next_step_candidates": next_steps,
    }


if __name__ == "__main__":
    bundles = generate_blind_incident_bundles()
    for name, b in bundles.items():
        res = readonly_diagnostic_playbook_triage(b)
        assert res["verdict"] == b["expected_root_cause"], (name, res)
        assert res["observed_fact_ids"], name
        assert res["next_step_candidates"], name
    print("KOV-1326 4/4 blind triage scenarios PASS (0% false attribution on negative control)")
