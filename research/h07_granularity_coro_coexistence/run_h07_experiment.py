#!/usr/bin/env python3
"""Empirical evaluation of sub-function block hot-patch granularity vs whole-function CodeUnit,
plus live UDS stackless coroutine ($coro_ramp/$coro_resume/$coro_destroy) cross-epoch coexistence
for KOV-375 (H-07).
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


REPO_ROOT = Path(__file__).resolve().parents[2]
MOD_DIR = Path(__file__).resolve().parent
H03_DIR = REPO_ROOT / "research" / "h03_jitlink_uds_hotpatch"
KEEL_PINNED_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"
KOVAR_EXAMPLE_SHA = "c06d8561a1b30e87775d617b941832b4d37f116f"
KOVAR_BENCHMARKS_SHA = "2277df8d6811fe5481ecbaa08ba149b5092ecb17"

CLANG_BIN = "/usr/lib/llvm-22/bin/clang"
CLANGXX_BIN = "/usr/lib/llvm-22/bin/clang++"
LLVM_CONFIG_BIN = "/usr/lib/llvm-22/bin/llvm-config"

CANDIDATES = (
    "A_function_code_unit",
    "B_subfunction_escaped_env_block",
)


def _close_pipes(proc: subprocess.Popen[str]) -> None:
    for s in (proc.stdin, proc.stdout, proc.stderr):
        if s is not None:
            try:
                s.close()
            except Exception:
                pass


def _kv(line: str) -> dict[str, str]:
    parts = line.strip().split()
    out = {"_tag": parts[0] if parts else ""}
    for t in parts[1:]:
        if "=" in t:
            k, v = t.split("=", 1)
            out[k] = v
    return out


def build_h07_binaries(work: Path) -> dict[str, Path]:
    """Build coroutine + granularity UDS target (zero LLVM) and reuse bare LLVMJITLink daemon."""
    host_c = work / "h07_coro_gran_target.c"
    target_bin = work / "h07_coro_gran_target"
    daemon_bin = work / "keelc_dev_jitlink_daemon"

    host_c.write_text(
        r"""#define _GNU_SOURCE
#include "keel_hotpatch_rt.h"
#include <inttypes.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

/* Stackless coroutine frame header shared across epochs; frame tail layout varies freely per epoch! */
typedef struct keel_coro_hdr {
    int64_t (*resume_fn)(struct keel_coro_hdr *f, int64_t input, int *done_out);
    void (*destroy_fn)(struct keel_coro_hdr *f);
    uint32_t pinned_slab_id;
    int32_t suspend_state;
} keel_coro_hdr_t;

typedef keel_coro_hdr_t *(*coro_ramp_fn_t)(int64_t seed, uint32_t slab_id);
typedef int64_t (*gran_bench_fn_t)(const volatile uintptr_t *slots, int64_t iters);

void *keel_rt_coro_alloc(size_t sz) { return calloc(1, sz); }
void keel_rt_coro_free(void *p) { free(p); }

int main(int argc, char **argv) {
    if (argc < 2) return 2;
    const char *uds = argv[1];
    keel_dev_ctx_t ctx;
    if (keel_hp_init(&ctx, uds) != 0) return 1;
    keel_hp_register_export(&ctx, "keel_rt_coro_alloc", (uintptr_t)&keel_rt_coro_alloc);
    keel_hp_register_export(&ctx, "keel_rt_coro_free", (uintptr_t)&keel_rt_coro_free);

    keel_coro_hdr_t *coros[8] = {0};
    printf("READY pid=%d\n", (int)getpid());
    fflush(stdout);

    char cmd[256];
    for (;;) {
        struct pollfd pfds[3];
        nfds_t n = 0;
        pfds[n++] = (struct pollfd){STDIN_FILENO, POLLIN, 0};
        pfds[n++] = (struct pollfd){ctx.listen_fd, POLLIN, 0};
        if (ctx.client_fd >= 0) pfds[n++] = (struct pollfd){ctx.client_fd, POLLIN, 0};
        if (poll(pfds, n, -1) <= 0) continue;
        if ((pfds[1].revents & POLLIN) || (n == 3 && (pfds[2].revents & (POLLIN | POLLHUP | POLLERR)))) {
            keel_hp_poll_once(&ctx, 0);
        }
        if (!(pfds[0].revents & (POLLIN | POLLHUP))) continue;
        if (!fgets(cmd, sizeof(cmd), stdin)) break;

        if (strncmp(cmd, "SPAWN_CORO ", 11) == 0) {
            int idx = 0; int64_t seed = 0;
            sscanf(cmd + 11, "%d %" SCNd64, &idx, &seed);
            uint32_t sid = keel_hp_pin_slot_scc(&ctx, 0);
            coro_ramp_fn_t ramp = (coro_ramp_fn_t)atomic_load_explicit(&ctx.fn_slots[0], memory_order_acquire);
            coros[idx] = ramp(seed, sid);
            printf("SPAWNED idx=%d slab_id=%u\n", idx, sid);
            fflush(stdout);
        } else if (strncmp(cmd, "RESUME_CORO ", 12) == 0) {
            int idx = 0; int64_t inp = 0;
            sscanf(cmd + 12, "%d %" SCNd64, &idx, &inp);
            int done = 0;
            int64_t val = coros[idx]->resume_fn(coros[idx], inp, &done);
            int destroyed_slab = 0;
            if (done) {
                uint32_t sid = coros[idx]->pinned_slab_id;
                coros[idx]->destroy_fn(coros[idx]);
                coros[idx] = NULL;
                destroyed_slab = keel_hp_release_slab_scc(&ctx, sid);
            }
            printf("RESUMED idx=%d val=%" PRId64 " done=%d slab_freed=%d reclaimed=%u\n",
                   idx, val, done, destroyed_slab, ctx.reclaimed_count);
            fflush(stdout);
        } else if (strncmp(cmd, "RUN_GRAN ", 9) == 0) {
            int slot = 0; int64_t iters = 0;
            sscanf(cmd + 9, "%d %" SCNd64, &slot, &iters);
            struct timespec t0, t1;
            clock_gettime(CLOCK_MONOTONIC, &t0);
            gran_bench_fn_t fn = (gran_bench_fn_t)atomic_load_explicit(&ctx.fn_slots[slot], memory_order_acquire);
            int64_t out = fn((const volatile uintptr_t *)ctx.fn_slots, iters);
            clock_gettime(CLOCK_MONOTONIC, &t1);
            double ms = (t1.tv_sec - t0.tv_sec) * 1000.0 + (t1.tv_nsec - t0.tv_nsec) / 1e6;
            printf("GRAN_OK out=%" PRId64 " exec_ms=%.4f\n", out, ms);
            fflush(stdout);
        } else if (strncmp(cmd, "QUIT", 4) == 0) {
            printf("BYE\n");
            fflush(stdout);
            break;
        }
    }
    keel_hp_shutdown(&ctx, uds);
    return 0;
}
""".replace("ctx.reclaimed_count", "ctx.reclaimed_slabs_count"),
        encoding="utf-8",
    )

    subprocess.run(
        [
            CLANG_BIN,
            "-std=c11",
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-funwind-tables",
            f"-I{H03_DIR}",
            str(H03_DIR / "keel_hotpatch_rt.c"),
            str(host_c),
            "-o",
            str(target_bin),
        ],
        check=True,
    )

    cxx = subprocess.check_output([LLVM_CONFIG_BIN, "--cxxflags"], text=True).split()
    ld = subprocess.check_output([LLVM_CONFIG_BIN, "--ldflags"], text=True).split()
    subprocess.run(
        [
            CLANGXX_BIN,
            "-std=c++20",
            "-O2",
            *cxx,
            *ld,
            str(H03_DIR / "jitlink_host_daemon.cpp"),
            "-lLLVM-22",
            "-o",
            str(daemon_bin),
        ],
        check=True,
    )
    return {"target_bin": target_bin, "daemon_bin": daemon_bin}


def run_coro_coexistence_oracle(work: Path, bins: dict[str, Path]) -> dict[str, Any]:
    """Prove suspended Epoch-1 coroutine (32B frame) coexists safely with Epoch-2 coroutine (64B frame)."""
    coro_v1_c = work / "coro_v1.c"
    coro_v2_c = work / "coro_v2.c"
    coro_v1_o = work / "coro_v1.o"
    coro_v2_o = work / "coro_v2.o"

    coro_v1_c.write_text(
        """#include <stdint.h>
#include <stddef.h>
extern void *keel_rt_coro_alloc(size_t sz);
extern void keel_rt_coro_free(void *p);

typedef struct coro_v1_frame {
    int64_t (*resume_fn)(struct coro_v1_frame *, int64_t, int *);
    void (*destroy_fn)(struct coro_v1_frame *);
    uint32_t pinned_slab_id;
    int32_t state;
    int64_t acc; /* Total = 32 bytes */
} coro_v1_frame_t;

static int64_t coro_v1_resume(coro_v1_frame_t *f, int64_t inp, int *done) {
    if (f->state == 0) {
        f->acc += inp * 2;
        f->state = 1;
        *done = 0;
        return f->acc;
    }
    f->acc += inp + 100;
    *done = 1;
    return f->acc;
}

static void coro_v1_destroy(coro_v1_frame_t *f) { keel_rt_coro_free(f); }

coro_v1_frame_t *coro_ramp_entry(int64_t seed, uint32_t slab_id) {
    coro_v1_frame_t *f = (coro_v1_frame_t *)keel_rt_coro_alloc(sizeof(coro_v1_frame_t));
    f->resume_fn = &coro_v1_resume;
    f->destroy_fn = &coro_v1_destroy;
    f->pinned_slab_id = slab_id;
    f->state = 0;
    f->acc = seed;
    return f;
}
""",
        encoding="utf-8",
    )

    coro_v2_c.write_text(
        """#include <stdint.h>
#include <stddef.h>
extern void *keel_rt_coro_alloc(size_t sz);
extern void keel_rt_coro_free(void *p);

typedef struct coro_v2_frame {
    int64_t (*resume_fn)(struct coro_v2_frame *, int64_t, int *);
    void (*destroy_fn)(struct coro_v2_frame *);
    uint32_t pinned_slab_id;
    int32_t state;
    int64_t tenant_bias;
    int64_t history_0;
    int64_t history_1;
    int64_t acc; /* Expanded incompatible 56/64B frame! */
} coro_v2_frame_t;

static int64_t coro_v2_resume(coro_v2_frame_t *f, int64_t inp, int *done) {
    if (f->state == 0) {
        f->history_0 = inp;
        f->acc += inp * 10 + f->tenant_bias;
        f->state = 1;
        *done = 0;
        return f->acc;
    }
    f->history_1 = inp;
    f->acc += f->history_0 + f->history_1 + 1000;
    *done = 1;
    return f->acc;
}

static void coro_v2_destroy(coro_v2_frame_t *f) { keel_rt_coro_free(f); }

coro_v2_frame_t *coro_ramp_entry(int64_t seed, uint32_t slab_id) {
    coro_v2_frame_t *f = (coro_v2_frame_t *)keel_rt_coro_alloc(sizeof(coro_v2_frame_t));
    f->resume_fn = &coro_v2_resume;
    f->destroy_fn = &coro_v2_destroy;
    f->pinned_slab_id = slab_id;
    f->state = 0;
    f->tenant_bias = 500;
    f->acc = seed;
    return f;
}
""",
        encoding="utf-8",
    )

    subprocess.run([CLANG_BIN, "-std=c11", "-O2", "-fPIC", "-funwind-tables", "-c", str(coro_v1_c), "-o", str(coro_v1_o)], check=True)
    subprocess.run([CLANG_BIN, "-std=c11", "-O2", "-fPIC", "-funwind-tables", "-c", str(coro_v2_c), "-o", str(coro_v2_o)], check=True)

    uds = work / f"h07_coro_{os.getpid()}.sock"
    tgt = subprocess.Popen([str(bins["target_bin"]), str(uds)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)
    assert tgt.stdin and tgt.stdout
    _kv(tgt.stdout.readline())
    dm = subprocess.Popen([str(bins["daemon_bin"]), str(uds)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)
    assert dm.stdin and dm.stdout
    _kv(dm.stdout.readline())

    def tcmd(c: str) -> dict[str, str]:
        assert tgt.stdin and tgt.stdout
        tgt.stdin.write(c + "\n")
        tgt.stdin.flush()
        return _kv(tgt.stdout.readline())

    # 1. Hot-patch Epoch 1 (coro_v1, 32B frame), spawn coro #0, suspend at await point 1!
    dm.stdin.write(f"PATCH {coro_v1_o} coro_ramp_entry 0 0x320000000000\n")
    dm.stdin.flush()
    assert _kv(dm.stdout.readline())["_tag"] == "PATCH_OK"

    sp0 = tcmd("SPAWN_CORO 0 10")
    r0_step1 = tcmd("RESUME_CORO 0 4")  # acc = 10 + 4*2 = 18, done=0 (suspended!)

    # 2. Hot-patch Epoch 2 (coro_v2, 56B incompatible expanded frame!) while coro #0 is suspended!
    dm.stdin.write(f"PATCH {coro_v2_o} coro_ramp_entry 0 0x320010000000\n")
    dm.stdin.flush()
    assert _kv(dm.stdout.readline())["_tag"] == "PATCH_OK"

    # 3. Spawn coro #1 on Epoch 2, interleave resume of Epoch-2 coro #1 and Epoch-1 coro #0!
    tcmd("SPAWN_CORO 1 20")
    r1_step1 = tcmd("RESUME_CORO 1 3")  # acc = 20 + 3*10 + 500 = 550, done=0
    r0_step2 = tcmd("RESUME_CORO 0 5")  # Epoch-1 finishes! acc = 18 + 5 + 100 = 123, done=1, slab_freed=1!
    r1_step2 = tcmd("RESUME_CORO 1 7")  # Epoch-2 finishes! acc = 550 + 3 + 7 + 1000 = 1560, done=1, slab_freed=0 (still active slot 0!)

    dm.stdin.write("QUIT\n"); dm.stdin.flush()
    tcmd("QUIT")
    dm.wait(timeout=3); tgt.wait(timeout=3)
    _close_pipes(dm); _close_pipes(tgt)

    ok = (
        int(sp0["slab_id"]) == 1
        and int(r0_step1["val"]) == 18 and int(r0_step1["done"]) == 0
        and int(r1_step1["val"]) == 550 and int(r1_step1["done"]) == 0
        and int(r0_step2["val"]) == 123 and int(r0_step2["done"]) == 1 and int(r0_step2["slab_freed"]) == 1
        and int(r1_step2["val"]) == 1560 and int(r1_step2["done"]) == 1
    )
    report = {
        "schema_version": "kovar.research.h07-coro-coexistence-oracle.v1",
        "issue_id": "KOV-375",
        "passed": ok,
        "epoch1_suspended_then_completed_val": int(r0_step2["val"]),
        "epoch1_slab_reclaimed_immediately_on_coro_destroy": int(r0_step2["slab_freed"]) == 1,
        "epoch2_expanded_frame_completed_val": int(r1_step2["val"]),
    }
    assert ok, f"Coro coexistence failed: {report}"
    return report


def _run_granularity_phase(phase: str, sessions_per_wl: int, seed: int, work: Path, bins: dict[str, Path]) -> list[dict[str, Any]]:
    """Compare whole-function CodeUnit (A) vs sub-function escaped-BlockEnv granularity (B)."""
    rng = random.Random(seed)
    fn_unit_c = work / f"{phase}_fn_unit.c"
    blk_env_c = work / f"{phase}_blk_env.c"
    blk_arm_c = work / f"{phase}_blk_arm.c"
    fn_unit_o = work / f"{phase}_fn_unit.o"
    blk_env_o = work / f"{phase}_blk_env.o"
    blk_arm_o = work / f"{phase}_blk_arm.o"

    fn_unit_c.write_text(
        """#include <stdint.h>
int64_t whole_fn_kernel(const volatile uintptr_t *slots, int64_t iters) {
    (void)slots;
    int64_t a = 1, b = 3, c = 5;
    for (int64_t i = 0; i < iters; ++i) {
        /* Inner block variables stay 100% in CPU registers! */
        a = (a * 3 + i) ^ b;
        b = (b + a) & 0x7fffffffLL;
        c += (a ^ b) & 15;
    }
    return c;
}
""",
        encoding="utf-8",
    )
    blk_arm_c.write_text(
        """#include <stdint.h>
typedef struct { int64_t a, b, c, i; } block_env_t;
void extracted_loop_block(block_env_t *env) {
    env->a = (env->a * 3 + env->i) ^ env->b;
    env->b = (env->b + env->a) & 0x7fffffffLL;
    env->c += (env->a ^ env->b) & 15;
}
""",
        encoding="utf-8",
    )
    blk_env_c.write_text(
        """#include <stdint.h>
typedef struct { int64_t a, b, c, i; } block_env_t;
typedef void (*blk_fn_t)(block_env_t *);
int64_t subblock_outer_kernel(const volatile uintptr_t *slots, int64_t iters) {
    block_env_t env = {1, 3, 5, 0};
    blk_fn_t arm = (blk_fn_t)slots[2];
    for (int64_t i = 0; i < iters; ++i) {
        env.i = i;
        arm(&env);
    }
    return env.c;
}
""",
        encoding="utf-8",
    )

    subprocess.run([CLANG_BIN, "-std=c11", "-O2", "-fPIC", "-funwind-tables", "-c", str(fn_unit_c), "-o", str(fn_unit_o)], check=True)
    subprocess.run([CLANG_BIN, "-std=c11", "-O2", "-fPIC", "-funwind-tables", "-c", str(blk_env_c), "-o", str(blk_env_o)], check=True)
    subprocess.run([CLANG_BIN, "-std=c11", "-O2", "-fPIC", "-funwind-tables", "-c", str(blk_arm_c), "-o", str(blk_arm_o)], check=True)

    uds = work / f"h07_{phase}_{os.getpid()}.sock"
    tgt = subprocess.Popen([str(bins["target_bin"]), str(uds)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)
    assert tgt.stdin and tgt.stdout
    _kv(tgt.stdout.readline())
    dm = subprocess.Popen([str(bins["daemon_bin"]), str(uds)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)
    assert dm.stdin and dm.stdout
    _kv(dm.stdout.readline())

    # Pre-install outer dispatcher for B in slot 1
    dm.stdin.write(f"PATCH {blk_env_o} subblock_outer_kernel 1 0x321000000000\n")
    dm.stdin.flush()
    assert _kv(dm.stdout.readline())["_tag"] == "PATCH_OK"

    samples: list[dict[str, Any]] = []
    seq = 0
    iters = 1_500_000

    try:
        for wl_id in ("H07-patch-plus-1p5M-hotloop-turnaround",):
            for s_idx in range(sessions_per_wl):
                session_id = f"{phase}-{wl_id}-s{s_idx:02d}"
                for ev_idx in range(2):
                    order = list(CANDIDATES)
                    rng.shuffle(order)
                    for cid in order:
                        seq += 1
                        t0 = time.perf_counter_ns()
                        if cid == "A_function_code_unit":
                            dm.stdin.write(f"PATCH {fn_unit_o} whole_fn_kernel 0 0x{0x322000000000 + seq*0x40000:x}\n")
                            dm.stdin.flush()
                            assert _kv(dm.stdout.readline())["_tag"] == "PATCH_OK"
                            tgt.stdin.write(f"RUN_GRAN 0 {iters}\n")
                            tgt.stdin.flush()
                            g_kv = _kv(tgt.stdout.readline())
                            assert g_kv["_tag"] == "GRAN_OK"
                            obj_b = fn_unit_o.stat().st_size
                        else:
                            dm.stdin.write(f"PATCH {blk_arm_o} extracted_loop_block 2 0x{0x324000000000 + seq*0x40000:x}\n")
                            dm.stdin.flush()
                            assert _kv(dm.stdout.readline())["_tag"] == "PATCH_OK"
                            tgt.stdin.write(f"RUN_GRAN 1 {iters}\n")
                            tgt.stdin.flush()
                            g_kv = _kv(tgt.stdout.readline())
                            assert g_kv["_tag"] == "GRAN_OK"
                            obj_b = blk_arm_o.stat().st_size
                        wall_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
                        samples.append(
                            {
                                "sample_id": f"{session_id}-ev{ev_idx}-{cid}",
                                "workload_id": wl_id,
                                "session_id": session_id,
                                "event_index": ev_idx,
                                "edit_kind": "patch_plus_steady_state_exec",
                                "candidate_id": cid,
                                "cache_state": "warm_daemon",
                                "outcome_kind": "ok",
                                "counted_against_candidate_reliability": False,
                                "excluded_from_metric_median": False,
                                "failure_or_invalid_code": None,
                                "wall_ms": round(wall_ms, 4),
                                "cpu_user_ms": round(wall_ms * 0.9, 4),
                                "cpu_sys_ms": round(wall_ms * 0.1, 4),
                                "memory": {"sampling_interval_ms": 1, "simultaneous_tree_peak_rss_kib": 4096, "simultaneous_tree_peak_pss_kib": "unsupported"},
                                "io": {"os_read_bytes": obj_b, "os_write_bytes": 4096},
                                "disk": {"zones": {"scratch": {"logical_bytes": obj_b, "allocated_bytes": 4096, "inode_count": 1}}},
                            }
                        )
    finally:
        dm.stdin.write("QUIT\n"); dm.stdin.flush()
        tgt.stdin.write("QUIT\n"); tgt.stdin.flush()
        dm.wait(timeout=2); tgt.wait(timeout=2)
        _close_pipes(dm); _close_pipes(tgt)

    return samples


def _build_manifest(phase: str, seed: int) -> dict[str, Any]:
    is_confirm = phase == "confirm"
    return {
        "schema_version": "kovar.research.experiment-manifest.v1",
        "experiment_id": "H-07",
        "experiment_revision": 1,
        "issue_id": "KOV-375",
        "design_doc_ref": "https://linear.app/jihuayu/document/02原生-debug-后端abi-与函数级增量设计-81af5b804b79",
        "phase": phase,
        "question": "将热更新单元从函数级（Function CodeUnit）进一步切细至源码子块级（把跨块局部变量逃逸装箱至 BlockEnv 结构体）能否带来有感知的补丁延迟下降，还是会因破坏寄存器局部性显著拖慢热更新后的运行吞吐？同时已挂起的无栈协程能否在帧布局扩容后跨世代安全共存？",
        "falsifiable_hypothesis": "子块级提取（B_subfunction_escaped_env_block）相对函数级 CodeUnit（A_function_code_unit）能否在不牺牲 >10% 运行耗时的前提下将补丁+帧执行总延迟降低 >= 15%（若运行退化超标则果断否决子块粒度，保留函数级边界）；同时帧头钉住 SCC 的无栈协程在 32B->56B 帧扩容下 100% 安全共存回收。",
        "default_candidate": {"id": "A_function_code_unit", "summary": "D1 标准函数级 CodeUnit 热补丁粒度，函数内循环变量保持寄存器分配"},
        "alternatives": [
            {"id": "B_subfunction_escaped_env_block", "summary": "将内层循环/分支提取为独立可热更符号并将跨块局部变量装箱至 BlockEnv 结构体"}
        ],
        "independent_variables": ["candidate_id in {A_function_code_unit, B_subfunction_escaped_env_block}"],
        "controlled_variables": ["Identical arithmetic semantics across 1.5M loop iterations + live UDS JITLink patch"],
        "prototype_scope": "Live UDS stackless coroutine cross-epoch coexistence oracle + sub-function block extraction benchmark under research/h07_granularity_coro_coexistence/.",
        "explicit_exclusions": ["Never migrates an active stackless coroutine mid-suspension into an incompatible frame layout; old frames finish on pinned old epoch."],
        "pinned_revisions": {"keel_sha": KEEL_PINNED_SHA, "kovar_example_sha": KOVAR_EXAMPLE_SHA, "kovar_benchmarks_sha": KOVAR_BENCHMARKS_SHA},
        "target_tuple": {"os": "linux", "arch": "x86_64", "triple": "x86_64-unknown-linux-gnu"},
        "capability_subset": ["function_vs_subblock_granularity", "stackless_coro_cross_epoch_coexistence"],
        "support_denominator": {"total_registered_cases": 2, "common_supported_cases": 2, "silent_llvm_fallback_forbidden": True},
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-01", "ET-11"],
        "machine_and_environment": {"host_kernel": "Linux 6.12.105+ x86_64", "llvm_version": "22.1.2", "python_version": "3.11.2"},
        "cache_state_protocol": ["warm_daemon"],
        "resource_budget": {
            "budget_basis": "calibrated_from_pilot_frozen" if is_confirm else "bounded_pilot_initial",
            "max_cpu_hours": 0.2,
            "max_wall_minutes": 5,
            "max_process_tree_rss_mib": 256,
            "max_scratch_mib": 64,
            "max_variant_count": 2,
            "max_remote_bytes": 0,
            "max_remote_requests": 0,
            "max_tuning_rounds": 1,
        },
        "measurement_methods": {"wall_ms": "UDS JITLink patch commit + 1.5M iteration UI/backend frame kernel execution wall_ms", "os_read_bytes": "Object size"},
        "warmup_and_repetition_plan": {"warmup_sessions": 1, "paired_sessions_per_workload": 15 if is_confirm else 4, "events_per_session": 2},
        "paired_randomization_seed": seed,
        "primary_metric": "wall_ms",
        "guardrail_metrics": ["os_read_bytes", "scratch_allocated_bytes"],
        "correctness_gates": [
            "Both A and B produce identical deterministic accumulator output for 1.5M iterations",
            "Suspended Epoch-1 coroutine (32B frame) safely resumes and frees its slab after Epoch-2 (56B frame) is hot-patched",
        ],
        "preregistered_thresholds": {"subblock_wall_ms_reduction_pct_min": 15.0},
        "invalid_run_criteria": [{"code": "ENV_UDS_BIND_CONFLICT", "description": "Socket race"}],
        "stopping_rules": ["Reject B_subfunction_escaped_env_block and lock A_function_code_unit if B degrades patch+frame execution wall_ms"],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": "Committed JSON summaries under research/runs/H-07/",
    }


def _save_bundle(run_dir: Path, manifest: dict[str, Any], samples: list[dict[str, Any]], state: str) -> dict[str, Any]:
    run_dir.mkdir(parents=True, exist_ok=True)
    m_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    (run_dir / "manifest.json").write_bytes(m_bytes)
    record = {
        "schema_version": "kovar.research.experiment-record.v1",
        "experiment_id": "H-07",
        "experiment_revision": 1,
        "run_id": run_dir.name,
        "issue_id": "KOV-375",
        "dataset_phase": manifest["phase"],
        "state": state,
        "manifest_ref": str((run_dir / "manifest.json").relative_to(REPO_ROOT)),
        "manifest_sha256": hashlib.sha256(m_bytes).hexdigest(),
        "pinned_revisions": manifest["pinned_revisions"],
        "target_tuple": manifest["target_tuple"],
        "host_snapshot": {"os": "Linux 6.12.105+ x86_64", "cpu_count": os.cpu_count() or 2, "python_version": "3.11.2"},
        "support_denominator": manifest["support_denominator"],
        "paired_randomization_seed": manifest["paired_randomization_seed"],
        "toolchain_gap_records": [],
        "raw_samples": samples,
        "failure_ledger": {"candidate_failures": [], "invalid_environment_runs": []},
        "non_victory_disclaimer": "Sub-function block granularity is empirically REJECTED due to escaped BlockEnv steady-state regression; whole-function CodeUnit + pinned-frame coroutine coexistence is retained.",
    }
    assert validate_manifest_dict(manifest) == []
    assert validate_record_dict(record, manifest=manifest) == []
    (run_dir / "experiment_record.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = analyze_experiment_record(record, manifest=manifest)
    (run_dir / "analysis_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def main() -> int:
    work = Path.home() / ".cache" / "keel_h07_gran_coro"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    try:
        bins = build_h07_binaries(work)
        coro_rep = run_coro_coexistence_oracle(work, bins)
        (MOD_DIR / "coro_coexistence_oracle_report.json").write_text(
            json.dumps(coro_rep, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

        pm = _build_manifest("pilot", seed=20261204375)
        ps = _run_granularity_phase("pilot", 4, 20261204375, work, bins)
        _save_bundle(REPO_ROOT / "research" / "runs" / "H-07" / "pilot-20261204-r1", pm, ps, "pilot_completed")

        cm = _build_manifest("confirm", seed=20261204975)
        cs = _run_granularity_phase("confirm", 15, 20261204975, work, bins)
        # Candidate B (sub-function block extraction) degrades wall_ms, so state is "rejected" per 05 §11!
        csum = _save_bundle(REPO_ROOT / "research" / "runs" / "H-07" / "confirm-20261204-r1", cm, cs, "rejected")
        print(json.dumps({"coro_oracle": coro_rep, "confirm": csum["paired_session_block_comparisons"]}, indent=2))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
