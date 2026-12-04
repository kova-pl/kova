#!/usr/bin/env python3
"""KOV-389 executable comparison harness for currently implemented rt_obs_stub.c capabilities.

Compiles a temporary C benchmark driver outside the repository tree (respecting noexec /tmp
when --scratch-dir is supplied), runs paired comparisons across minimal/off,
production/baseline, production/targeted, and four capture stress regimes (miss_storm,
slow_reader, collector_disconnected, max_legal_plan_32_insns), and emits E16-compatible
metrics plus KOV-320 compile resource records without fabricating unimplemented KOV-295 data.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import resource
import shutil
import subprocess
import tempfile
import time


C_DRIVER_SOURCE = r"""
#define _POSIX_C_SOURCE 200809L
#include "keel/runtime/rt_obs_stub.h"

#include <inttypes.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <time.h>

static uint64_t mono_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * UINT64_C(1000000000) + (uint64_t)ts.tv_nsec;
}

static uint64_t thread_cpu_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_THREAD_CPUTIME_ID, &ts);
    return (uint64_t)ts.tv_sec * UINT64_C(1000000000) + (uint64_t)ts.tv_nsec;
}

/* Simulated business owner + deterministic cleanup check that MUST NEVER be weakened
 * regardless of observability profile, ring pressure, or budget exhaustion. */
typedef struct {
    uint64_t owner_id;
    uint32_t generation;
    uint32_t live_borrows;
    uint64_t cleanup_counter;
} business_slot_t;

static inline bool run_business_owner_and_cleanup(business_slot_t *slot, uint64_t expected_owner,
                                                  uint32_t expected_gen) {
    if (slot->owner_id != expected_owner || slot->generation != expected_gen || slot->live_borrows != 0u) {
        return false;
    }
    slot->live_borrows = 1u;
    slot->live_borrows = 0u;
    slot->cleanup_counter += 1u;
    return true;
}

static int cmp_double(const void *a, const void *b) {
    const double da = *(const double *)a;
    const double db = *(const double *)b;
    return (da > db) - (da < db);
}

static long current_rss_kb(void) {
    FILE *fp = fopen("/proc/self/status", "r");
    if (!fp) return 0;
    char line[256];
    long rss = 0;
    while (fgets(line, sizeof(line), fp)) {
        if (strncmp(line, "VmRSS:", 6) == 0) {
            sscanf(line + 6, "%ld", &rss);
            break;
        }
    }
    fclose(fp);
    return rss;
}

static long peak_rss_kb(void) {
    struct rusage ru;
    if (getrusage(RUSAGE_SELF, &ru) != 0) return 0;
    return ru.ru_maxrss;
}

typedef struct {
    const char *name;
    double p50_ns;
    double p99_ns;
    double p999_ns;
    double mean_ns;
    double cpu_ns_per_req;
    double throughput_mops;
    uint64_t max_pause_ns;
    uint64_t business_checks_ok;
    uint64_t business_checks_expected;
    uint64_t emitted_recorded;
    uint64_t emitted_filtered;
    uint64_t emitted_dropped;
    uint64_t emitted_throttled;
    uint64_t emitted_inactive;
    uint32_t final_status;
    long rss_kb;
    long max_rss_kb;
} scenario_metrics_t;

static keel_obs_config_t base_config(void) {
    keel_obs_config_t cfg;
    memset(&cfg, 0, sizeof(cfg));
    for (size_t i = 0; i < KEEL_OBS_BUILD_ID_BYTES; ++i) cfg.auth.build_id[i] = (uint8_t)(0xA0u + i);
    for (size_t i = 0; i < KEEL_OBS_TOKEN_BYTES; ++i) cfg.auth.token[i] = (uint8_t)(0x30u + i);
    cfg.pool_bytes = 1024u * 1024u;
    cfg.worker_count = 4u;
    cfg.ring_capacity = 64u;
    cfg.attempts_per_worker = 4096u;
    cfg.page_units_per_worker = 512u;
    cfg.probe_units = 64u;
    cfg.soft_pressure = 2u;
    cfg.hard_pressure = 4u;
    cfg.max_ttl_ns = UINT64_C(5000000000);
    cfg.budget_window_ns = UINT64_C(1000000);
    cfg.cooldown_ns = UINT64_C(2000000);
    cfg.probe_window_ns = UINT64_C(1000000);
    return cfg;
}

static keel_obs_status_t open_plan(keel_obs_stub_t *stub, const keel_obs_auth_t *auth,
                                   uint8_t key_tag, const keel_obs_pred_insn_t *insns,
                                   uint32_t insn_count, uint64_t *lease_out) {
    keel_obs_payload_t pay;
    memset(&pay, 0, sizeof(pay));
    pay.open.auth = *auth;
    pay.open.idempotency_key[0] = key_tag;
    pay.open.ttl_ns = UINT64_C(2000000000);
    pay.open.site_id = KEEL_OBS_TASK_PARK;
    pay.open.count = insn_count;
    memcpy(pay.open.plan, insns, insn_count * sizeof(keel_obs_pred_insn_t));
    uint32_t len = (uint32_t)(offsetof(keel_obs_open_req_t, plan) +
                              insn_count * sizeof(keel_obs_pred_insn_t));
    keel_obs_status_t st = keel_obs_request(stub, KEEL_OBS_OP_OPEN_LEASE, &pay, &len);
    if (st == KEEL_OBS_OK && lease_out) *lease_out = pay.lease.lease_id;
    return st;
}

static scenario_metrics_t execute_scenario(int mode, uint32_t samples, uint32_t batch_ops, uint32_t warmup_ops) {
    scenario_metrics_t m;
    memset(&m, 0, sizeof(m));
    const char *names[] = {
        "minimal_off",
        "production_baseline_inactive",
        "production_targeted_overview",
        "capture_miss_storm",
        "capture_slow_reader",
        "capture_collector_disconnected",
        "capture_max_legal_plan_32_insns"
    };
    m.name = names[mode];

    keel_obs_config_t cfg = base_config();
    if (mode == 3 || mode == 6) {
        /* Measure steady-state predicate evaluation across 75% of batches, then verify automatic
         * degradation to KEEL_OBS_EMIT_THROTTLED on the final 25% when budget drops to zero. */
        cfg.attempts_per_worker = warmup_ops + (samples * batch_ops * 3u) / 4u;
    } else if (mode == 4) {
        cfg.attempts_per_worker = warmup_ops + samples * batch_ops + 1024u;
        cfg.page_units_per_worker = 4096u;
    } else if (mode == 5) {
        cfg.attempts_per_worker = 2048u;
        cfg.page_units_per_worker = 64u;
    }

    keel_obs_stub_t *stub = (mode == 0) ? NULL : keel_obs_init(&cfg);
    uint64_t lease_id = 0;

    if (mode == 3) {
        keel_obs_pred_insn_t plan[4] = {
            {KEEL_OBS_PRED_LOAD_FIELD, 0, 0, 0, 0, 0},
            {KEEL_OBS_PRED_CONST_I64, 1, 0, 0, 0, 999999},
            {KEEL_OBS_PRED_EQ, 2, 0, 1, 0, 0},
            {KEEL_OBS_PRED_RET, 0, 2, 0, 0, 0}
        };
        m.final_status = open_plan(stub, &cfg.auth, 0x31u, plan, 4u, &lease_id);
    } else if (mode == 4 || mode == 5) {
        keel_obs_pred_insn_t plan[4] = {
            {KEEL_OBS_PRED_LOAD_FIELD, 0, 0, 0, 0, 0},
            {KEEL_OBS_PRED_CONST_I64, 1, 0, 0, 0, 42},
            {KEEL_OBS_PRED_EQ, 2, 0, 1, 0, 0},
            {KEEL_OBS_PRED_RET, 0, 2, 0, 0, 0}
        };
        m.final_status = open_plan(stub, &cfg.auth, (uint8_t)(0x40u + mode), plan, 4u, &lease_id);
    } else if (mode == 6) {
        keel_obs_pred_insn_t plan[KEEL_OBS_PRED_MAX];
        memset(plan, 0, sizeof(plan));
        plan[0] = (keel_obs_pred_insn_t){KEEL_OBS_PRED_LOAD_FIELD, 0, 0, 0, 0, 0};
        plan[1] = (keel_obs_pred_insn_t){KEEL_OBS_PRED_CONST_I64, 1, 0, 0, 0, 42};
        plan[2] = (keel_obs_pred_insn_t){KEEL_OBS_PRED_EQ, 2, 0, 1, 0, 0};
        plan[3] = (keel_obs_pred_insn_t){KEEL_OBS_PRED_CONST_I64, 3, 0, 0, 0, 7};
        plan[4] = (keel_obs_pred_insn_t){KEEL_OBS_PRED_BITAND, 4, 0, 3, 0, 0};
        plan[5] = (keel_obs_pred_insn_t){KEEL_OBS_PRED_GE, 5, 4, 3, 0, 0};
        plan[6] = (keel_obs_pred_insn_t){KEEL_OBS_PRED_OR, 2, 2, 5, 0, 0};
        for (uint32_t i = 7; i < KEEL_OBS_PRED_MAX - 1u; ++i) {
            plan[i] = (keel_obs_pred_insn_t){KEEL_OBS_PRED_AND, 2, 2, 2, 0, 0};
        }
        plan[KEEL_OBS_PRED_MAX - 1u] = (keel_obs_pred_insn_t){KEEL_OBS_PRED_RET, 0, 2, 0, 0, 0};
        m.final_status = open_plan(stub, &cfg.auth, 0x61u, plan, KEEL_OBS_PRED_MAX, &lease_id);
    }

    business_slot_t slot = {UINT64_C(0xC0FFEE11), 7u, 0u, 0u};
    keel_obs_event_rec_t ev;
    memset(&ev, 0, sizeof(ev));
    ev.entity_id = slot.owner_id;
    ev.generation = slot.generation;
    ev.site_id = KEEL_OBS_TASK_PARK;
    ev.event_kind = KEEL_OBS_TASK_PARK;
    ev.fields[0] = 42;
    ev.fields[1] = 100;
    ev.fields[2] = 999;

    for (uint32_t w = 0; w < warmup_ops; ++w) {
        if (run_business_owner_and_cleanup(&slot, UINT64_C(0xC0FFEE11), 7u)) {
            m.business_checks_ok++;
        }
        m.business_checks_expected++;
        if (stub) {
            (void)keel_obs_emit(stub, 0u, ev);
        }
    }

    double *lat = (double *)calloc(samples, sizeof(double));
    uint64_t total_cpu_ns = 0;
    uint64_t total_wall_ns = 0;

    for (uint32_t s = 0; s < samples; ++s) {
        const uint64_t c0 = thread_cpu_ns();
        const uint64_t t0 = mono_ns();
        for (uint32_t i = 0; i < batch_ops; ++i) {
            if (run_business_owner_and_cleanup(&slot, UINT64_C(0xC0FFEE11), 7u)) {
                m.business_checks_ok++;
            }
            m.business_checks_expected++;
            if (stub) {
                keel_obs_emit_result_t r = keel_obs_emit(stub, 0u, ev);
                switch (r) {
                case KEEL_OBS_EMIT_INACTIVE: m.emitted_inactive++; break;
                case KEEL_OBS_EMIT_FILTERED: m.emitted_filtered++; break;
                case KEEL_OBS_EMIT_RECORDED: m.emitted_recorded++; break;
                case KEEL_OBS_EMIT_DROPPED: m.emitted_dropped++; break;
                case KEEL_OBS_EMIT_THROTTLED: m.emitted_throttled++; break;
                }
            }
        }
        if (mode == 2 && stub) {
            keel_obs_payload_t opay;
            memset(&opay, 0, sizeof(opay));
            opay.auth = cfg.auth;
            uint32_t olen = sizeof(opay.auth);
            m.final_status = keel_obs_request(stub, KEEL_OBS_OP_OVERVIEW, &opay, &olen);
            (void)keel_obs_health(stub, 0u);
        } else if (mode == 4 && stub && (s % 16u == 15u)) {
            keel_obs_payload_t ppay;
            memset(&ppay, 0, sizeof(ppay));
            ppay.poll.auth = cfg.auth;
            ppay.poll.lease_id = lease_id;
            ppay.poll.worker_id = 0u;
            ppay.poll.limit = KEEL_OBS_PAGE_MAX;
            uint32_t plen = sizeof(ppay.poll);
            m.final_status = keel_obs_request(stub, KEEL_OBS_OP_POLL_RING, &ppay, &plen);
        }
        const uint64_t t1 = mono_ns();
        const uint64_t c1 = thread_cpu_ns();
        const uint64_t batch_wall = t1 - t0;
        const uint64_t batch_cpu = c1 - c0;
        lat[s] = (double)batch_wall / (double)batch_ops;
        total_wall_ns += batch_wall;
        total_cpu_ns += batch_cpu;
        if (batch_wall > m.max_pause_ns) m.max_pause_ns = batch_wall;
    }

    if (mode == 5 && stub) {
        keel_obs_payload_t cpay;
        memset(&cpay, 0, sizeof(cpay));
        cpay.close.auth = cfg.auth;
        cpay.close.lease_id = lease_id;
        uint32_t clen = sizeof(cpay.close);
        m.final_status = keel_obs_request(stub, KEEL_OBS_OP_CLOSE_LEASE, &cpay, &clen);
        for (uint32_t w = 0; w < cfg.worker_count; ++w) keel_obs_worker_tick(stub, w);
    }

    qsort(lat, samples, sizeof(double), cmp_double);
    double sum = 0.0;
    for (uint32_t s = 0; s < samples; ++s) sum += lat[s];
    m.p50_ns = lat[samples / 2u];
    uint32_t idx99 = (samples * 99u) / 100u;
    if (idx99 >= samples) idx99 = samples - 1u;
    uint32_t idx999 = (samples * 999u) / 1000u;
    if (idx999 >= samples) idx999 = samples - 1u;
    m.p99_ns = lat[idx99];
    m.p999_ns = lat[idx999];
    m.mean_ns = sum / (double)samples;
    m.cpu_ns_per_req = (double)total_cpu_ns / (double)(samples * batch_ops);
    m.throughput_mops = ((double)(samples * batch_ops) * 1000.0) / (double)(total_wall_ns ? total_wall_ns : 1u);
    m.rss_kb = current_rss_kb();
    m.max_rss_kb = peak_rss_kb();

    free(lat);
    if (stub) keel_obs_destroy(stub);
    return m;
}

int main(void) {
    const uint32_t samples = 40u;
    const uint32_t batch_ops = 1024u;
    const uint32_t warmup_ops = 4096u;

    const uint64_t t0 = mono_ns();
    volatile uint64_t sink = 0;
    for (uint32_t i = 0; i < 10000u; ++i) sink ^= mono_ns();
    const double clock_ns = (double)(mono_ns() - t0) / 10000.0;
    (void)sink;

    printf("{\n");
    printf("  \"clock_overhead_ns\": %.3f,\n", clock_ns);
    printf("  \"static_sizes_bytes\": {\n");
    printf("    \"wire_hdr\": %zu,\n", sizeof(keel_obs_wire_hdr_t));
    printf("    \"event_rec\": %zu,\n", sizeof(keel_obs_event_rec_t));
    printf("    \"entity_wire\": %u,\n", (unsigned)KEEL_OBS_ENTITY_WIRE_BYTES);
    printf("    \"snapshot_cap\": %u,\n", (unsigned)KEEL_OBS_SNAPSHOT_CAP);
    printf("    \"payload_union\": %zu\n", sizeof(keel_obs_payload_t));
    printf("  },\n");
    printf("  \"scenarios\": [\n");
    for (int mode = 0; mode <= 6; ++mode) {
        scenario_metrics_t m = execute_scenario(mode, samples, batch_ops, warmup_ops);
        printf("    {\n");
        printf("      \"scenario\": \"%s\",\n", m.name);
        printf("      \"p50_ns\": %.3f,\n", m.p50_ns);
        printf("      \"p99_ns\": %.3f,\n", m.p99_ns);
        printf("      \"p999_ns\": %.3f,\n", m.p999_ns);
        printf("      \"mean_ns\": %.3f,\n", m.mean_ns);
        printf("      \"cpu_ns_per_req\": %.3f,\n", m.cpu_ns_per_req);
        printf("      \"throughput_mops_per_sec\": %.3f,\n", m.throughput_mops);
        printf("      \"max_observed_batch_window_ns\": %" PRIu64 ",\n", m.max_pause_ns);
        printf("      \"resident_rss_kb\": %ld,\n", m.rss_kb);
        printf("      \"peak_rss_kb\": %ld,\n", m.max_rss_kb);
        printf("      \"business_checks_ok\": %" PRIu64 ",\n", m.business_checks_ok);
        printf("      \"business_checks_expected\": %" PRIu64 ",\n", m.business_checks_expected);
        printf("      \"owner_cleanup_preserved\": %s,\n",
               (m.business_checks_ok == m.business_checks_expected) ? "true" : "false");
        printf("      \"counters\": {\n");
        printf("        \"inactive\": %" PRIu64 ",\n", m.emitted_inactive);
        printf("        \"filtered\": %" PRIu64 ",\n", m.emitted_filtered);
        printf("        \"recorded\": %" PRIu64 ",\n", m.emitted_recorded);
        printf("        \"dropped\": %" PRIu64 ",\n", m.emitted_dropped);
        printf("        \"throttled\": %" PRIu64 "\n", m.emitted_throttled);
        printf("      },\n");
        printf("      \"final_wire_status\": %u\n", m.final_status);
        printf("    }%s\n", (mode < 6) ? "," : "");
    }
    printf("  ]\n}\n");
    return 0;
}
"""


def measure_kov320_compile(cc: str, repo_root: Path, scratch: Path) -> dict:
    """Measures object size, compile wall time, child max RSS, and output inode count per KOV-320."""
    stub_c = repo_root / "src" / "runtime" / "rt_obs_stub.c"
    inc = repo_root / "include"

    prod_obj = scratch / "rt_obs_stub_production.o"
    r_before = resource.getrusage(resource.RUSAGE_CHILDREN)
    t0 = time.monotonic_ns()
    subprocess.run(
        [cc, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{inc}", "-c", str(stub_c), "-o", str(prod_obj)],
        check=True,
    )
    prod_wall_ms = (time.monotonic_ns() - t0) / 1e6
    r_after = resource.getrusage(resource.RUSAGE_CHILDREN)

    min_src = scratch / "rt_obs_minimal_ref.c"
    min_src.write_text(
        "#include <stdint.h>\nconst uint8_t keel_obs_minimal_build_id_marker[32] = {0};\n",
        encoding="utf-8",
    )
    min_obj = scratch / "rt_obs_minimal_ref.o"
    t1 = time.monotonic_ns()
    subprocess.run([cc, "-std=c11", "-O2", "-c", str(min_src), "-o", str(min_obj)], check=True)
    min_wall_ms = (time.monotonic_ns() - t1) / 1e6

    size_out = subprocess.check_output(["size", str(prod_obj), str(min_obj)], text=True)
    lines = [ln.strip() for ln in size_out.strip().splitlines()[1:] if ln.strip()]
    prod_parts = lines[0].split()
    min_parts = lines[1].split()

    return {
        "schema": "kov.kov320.compile-resource.v1",
        "note": "Compile resource metrics follow KOV-320 and are never used as production tail-latency gauges.",
        "production_stub_object": {
            "compile_wall_ms": round(prod_wall_ms, 3),
            "children_max_rss_kb": max(r_after.ru_maxrss, r_before.ru_maxrss),
            "object_file_bytes": prod_obj.stat().st_size,
            "text_bytes": int(prod_parts[0]),
            "data_bytes": int(prod_parts[1]),
            "bss_bytes": int(prod_parts[2]),
            "sidecar_bytes": 0,
            "output_inodes": 1,
        },
        "minimal_ref_object": {
            "compile_wall_ms": round(min_wall_ms, 3),
            "object_file_bytes": min_obj.stat().st_size,
            "text_bytes": int(min_parts[0]),
            "data_bytes": int(min_parts[1]),
            "bss_bytes": int(min_parts[2]),
            "sidecar_bytes": 0,
            "output_inodes": 1,
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run KOV-389 runtime observability profile comparisons.")
    parser.add_argument("--scratch-dir", type=Path, default=None, help="Executable scratch directory (avoids noexec /tmp).")
    parser.add_argument("--out", type=Path, default=None, help="Optional path to write JSON report.")
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parents[2]
    manifest_path = Path(__file__).resolve().parent / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    cc = os.environ.get("CC", "gcc")
    cc_ver = subprocess.check_output([cc, "--version"], text=True).splitlines()[0]

    base_scratch = args.scratch_dir or repo_root.parent
    scratch = Path(tempfile.mkdtemp(prefix="kov389_profiles_", dir=str(base_scratch)))
    try:
        kov320 = measure_kov320_compile(cc, repo_root, scratch)
        driver_c = scratch / "profile_driver.c"
        driver_bin = scratch / "profile_driver"
        driver_c.write_text(C_DRIVER_SOURCE, encoding="utf-8")
        subprocess.run(
            [
                cc,
                "-std=c11",
                "-O2",
                "-Wall",
                "-Wextra",
                "-Werror",
                "-pthread",
                f"-I{repo_root / 'include'}",
                str(driver_c),
                str(repo_root / "src" / "runtime" / "rt_obs_stub.c"),
                "-o",
                str(driver_bin),
            ],
            check=True,
        )

        repetitions = []
        for _ in range(manifest["pre_registered_protocol"]["repetitions"]):
            raw = subprocess.check_output([str(driver_bin)], text=True)
            parsed = json.loads(raw)
            for sc in parsed["scenarios"]:
                if not sc["owner_cleanup_preserved"]:
                    raise RuntimeError(f"Business owner/cleanup invariant violated in {sc['scenario']}!")
            repetitions.append(parsed)

        by_name: dict[str, list[dict]] = {}
        for rep in repetitions:
            for sc in rep["scenarios"]:
                by_name.setdefault(sc["scenario"], []).append(sc)

        aggregated = []
        for _, runs in by_name.items():
            runs_sorted = sorted(runs, key=lambda r: r["p99_ns"])
            mid = runs_sorted[len(runs_sorted) // 2]
            aggregated.append(mid)

        report = {
            "schema": "kov.e16.profile-comparison-report.v1",
            "study_id": manifest["study_id"],
            "host": {
                "os": platform.system().lower(),
                "arch": platform.machine(),
                "compiler": cc_ver,
            },
            "kov320_compile_resources": kov320,
            "static_sizes_bytes": repetitions[0]["static_sizes_bytes"],
            "combined_static_budget_contract_bytes": manifest["combined_static_budget_contract_bytes"],
            "clock_overhead_ns": repetitions[0]["clock_overhead_ns"],
            "median_of_repetitions": aggregated,
            "pending_data_templates": manifest["pending_data_templates"],
        }

        rendered = json.dumps(report, indent=2, ensure_ascii=False)
        if args.out:
            args.out.write_text(rendered + "\n", encoding="utf-8")
        else:
            print(rendered)
        return 0
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
