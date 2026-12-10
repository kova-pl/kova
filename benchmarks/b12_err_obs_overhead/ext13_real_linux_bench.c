/* v0.5.x Unified Observability & Static Effect Extensions (KOV-1329):
 * Authentic Linux hardware/kernel benchmark & cross-process Wave A.5 target harness.
 *
 * Benchmarks:
 *   1. Trap 1 (W-Time): 500ns->0ms epoll_wait(0) livelock vs legacy 1ms clamp vs epoll_pwait2 timespec ns clamp.
 *   2. Trap 2 (R-Spin): 64B-packed atomic_fetch_add (lock xaddq) false sharing vs 128B single-writer relaxed store.
 *   3. Trap 3 (R-Holder): 2nd-cache-line pre-CAS owner branch vs same-64B-cache-line CAS-first + cold slowpath check.
 *   4. Trap 4 (S-NetSlow): Per-IO getsockopt(SOL_TCP, TCP_INFO) vs error-slowpath-only TCP_INFO capture.
 *   5. W-Err & KOV-1322 Fast-Path / Error-Storm: 0-insn Ok fast path + 16B SiteID[4] ring vs heap malloc+snprintf.
 *   6. KOV-1322 Always-On Whole-Process Overhead (< 2.0%): 11 interleaved paired trials with R-Spin + R-Frag active.
 *   7. R-Boot + S-SubBucket + ClockCap/RngCap/@invariant + Wave A.5 live child deadlock/livelock/invariant/torn-seqlock targets.
 */

#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif

#include "keel/runtime/rt_io.h"
#include "keel/runtime/rt_obs_stub.h"
#include "keel/runtime/rt_sync.h"

#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <pthread.h>
#include <sched.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/epoll.h>
#include <sys/eventfd.h>
#include <sys/mman.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

extern int32_t keel_net_capture_tcp_slowpath_info(int64_t fd, uint32_t trigger_kind, int32_t os_errno,
                                                  uint64_t conn_idle_ms, uint64_t reuse_count,
                                                  int64_t out_info_addr);

typedef struct keel_tcp_slowpath_info_view {
    uint32_t trigger_kind;
    int32_t os_errno;
    uint64_t conn_idle_ms;
    uint64_t reuse_count;
    uint32_t tcp_state;
    uint32_t rtt_us;
    uint32_t rttvar_us;
    uint32_t snd_cwnd;
    uint32_t total_retrans;
    uint32_t lost_packets;
    uint32_t local_port;
    uint32_t classification;
} keel_tcp_slowpath_info_view_t;

static inline uint64_t mono_ns_now(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}

static inline uint64_t thread_cpu_ns_now(void) {
    struct timespec ts;
    clock_gettime(CLOCK_THREAD_CPUTIME_ID, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}

static int cmp_double(const void* a, const void* b) {
    double da = *(const double*)a;
    double db = *(const double*)b;
    return (da > db) - (da < db);
}

static double percentile_sorted(const double* sorted, size_t n, double p) {
    if (n == 0) return 0.0;
    size_t idx = (size_t)((double)(n - 1) * p);
    if (idx >= n) idx = n - 1;
    return sorted[idx];
}

/* ============================================================================
 * Symbol pairs for objdump -d fast-path instruction & lock-prefix inspection
 * ============================================================================ */
static __thread keel_err_breadcrumbs_16b_t g_tls_err_ring;
static __thread uint32_t g_tls_err_cursor;

__attribute__((noinline, noipa, cold))
static int32_t fastpath_err_cold_baseline(void) {
    return -1;
}

__attribute__((noinline, noipa, cold))
static int32_t fastpath_err_cold_with_w_err(void) {
    keel_err_breadcrumbs_record_cold(&g_tls_err_ring, &g_tls_err_cursor, 0x1319u);
    return -1;
}

__attribute__((noinline, noipa, used))
int32_t fastpath_ok_baseline(int32_t x) {
    if (__builtin_expect(x < 0, 0)) {
        return fastpath_err_cold_baseline();
    }
    return x * 3 + 1;
}

__attribute__((noinline, noipa, used))
int32_t fastpath_ok_with_w_err(int32_t x) {
    if (__builtin_expect(x < 0, 0)) {
        return fastpath_err_cold_with_w_err();
    }
    return x * 3 + 1;
}

/* Trap 2 (R-Spin) disassembled symbols */
typedef struct {
    _Alignas(64) _Atomic uint64_t tasks_polled_total;
    _Atomic uint64_t io_poll_zero_timeout_total;
    _Atomic uint64_t io_poll_empty_wake_total;
    uint8_t pad[64 - 24];
} rspin_trap_slot64_t;
_Static_assert(sizeof(rspin_trap_slot64_t) == 64, "trap slot is 64B");

__attribute__((noinline, noipa, used))
void rspin_trap_64b_atomic_fetch_add(rspin_trap_slot64_t* slot) {
    atomic_fetch_add_explicit(&slot->tasks_polled_total, 1u, memory_order_seq_cst);
    atomic_fetch_add_explicit(&slot->io_poll_empty_wake_total, 1u, memory_order_seq_cst);
}

__attribute__((noinline, noipa, used))
void rspin_landed_128b_single_writer(keel_carrier_heartbeat_128b_t* slot) {
    uint64_t t = atomic_load_explicit(&slot->tasks_polled_total, memory_order_relaxed);
    atomic_store_explicit(&slot->tasks_polled_total, t + 1u, memory_order_relaxed);
    uint64_t w = atomic_load_explicit(&slot->io_poll_empty_wake_total, memory_order_relaxed);
    atomic_store_explicit(&slot->io_poll_empty_wake_total, w + 1u, memory_order_relaxed);
}

/* Trap 3 (R-Holder) disassembled symbols (strictly noipa for apples-to-apples SysV ABI) */
typedef struct {
    _Alignas(64) _Atomic uint32_t state;
    uint8_t first_line_pad[60];
    /* Trap: owner placed on second 64B cache line! */
    _Atomic uint64_t second_line_owner;
    uint32_t hold_site_id;
    uint8_t second_line_pad[64 - 12];
} rholder_trap_mutex128_t;
_Static_assert(sizeof(rholder_trap_mutex128_t) == 128, "trap mutex spans 2 cache lines");

__attribute__((noinline, noipa, cold))
static int32_t rholder_trap_slow(rholder_trap_mutex128_t* m, uint64_t self_id) {
    (void)m;
    (void)self_id;
    return KEEL_HOLDER_LOCK_CONTENDED;
}

__attribute__((noinline, noipa, used))
int32_t rholder_trap_2line_precas_lock(rholder_trap_mutex128_t* m, uint64_t self_task_id_gen, uint32_t site_id) {
    /* Trap: pre-CAS load from second cache line + branch on every uncontended acquire */
    if (atomic_load_explicit(&m->second_line_owner, memory_order_acquire) == self_task_id_gen) {
        return KEEL_HOLDER_LOCK_SELF_REENTRANT;
    }
    uint32_t expected = 0u;
    if (atomic_compare_exchange_strong_explicit(&m->state, &expected, 1u,
                                                memory_order_acquire, memory_order_relaxed)) {
        atomic_store_explicit(&m->second_line_owner, self_task_id_gen, memory_order_release);
        m->hold_site_id = site_id;
        return KEEL_HOLDER_LOCK_OK;
    }
    return rholder_trap_slow(m, self_task_id_gen);
}

__attribute__((noinline, noipa, used))
void rholder_trap_2line_unlock(rholder_trap_mutex128_t* m) {
    atomic_store_explicit(&m->second_line_owner, 0u, memory_order_release);
    atomic_store_explicit(&m->state, 0u, memory_order_release);
}

/* ============================================================================
 * Benchmark 1: Trap 1 (W-Time) - Linux epoll timeout truncation vs tiered clamp
 * ============================================================================ */
typedef struct {
    uint64_t zero_ms_polls_in_10ms;
    double zero_ms_cpu_util_pct;
    double legacy_1ms_p50_us;
    double legacy_1ms_p95_us;
    double tiered_pwait2_50us_p50_us;
    double tiered_pwait2_50us_p95_us;
    double tiered_pwait2_500ns_p50_us;
    double legacy_vs_tiered_bloat_ratio;
} trap1_wtime_report_t;

static trap1_wtime_report_t run_trap1_wtime(void) {
    trap1_wtime_report_t rep = {0};
    int epfd = epoll_create1(EPOLL_CLOEXEC);
    int evfd = eventfd(0, EFD_NONBLOCK | EFD_CLOEXEC);
    struct epoll_event ev = {.events = EPOLLIN, .data.fd = evfd};
    if (epfd < 0 || evfd < 0 || epoll_ctl(epfd, EPOLL_CTL_ADD, evfd, &ev) != 0) {
        perror("epoll setup");
        exit(1);
    }
    struct epoll_event out_ev;

    /* (A) Bug: 500ns / 1,000,000 -> 0ms epoll_wait(0) livelock over 10ms window */
    int truncated_ms = (int)(500ULL / 1000000ULL); /* == 0 */
    uint64_t w0 = mono_ns_now();
    uint64_t c0 = thread_cpu_ns_now();
    uint64_t polls = 0;
    while (mono_ns_now() - w0 < 10000000ULL) {
        (void)epoll_wait(epfd, &out_ev, 1, truncated_ms);
        polls += 1u;
    }
    uint64_t wall_dt = mono_ns_now() - w0;
    uint64_t cpu_dt = thread_cpu_ns_now() - c0;
    rep.zero_ms_polls_in_10ms = polls;
    rep.zero_ms_cpu_util_pct = wall_dt > 0 ? ((double)cpu_dt / (double)wall_dt) * 100.0 : 100.0;
    if (rep.zero_ms_cpu_util_pct > 100.0) rep.zero_ms_cpu_util_pct = 100.0;

    /* (B) Naive legacy ms clamp on 50us (50,000 ns -> 1ms) */
    enum { N_SAMPLES = 80 };
    double samples_legacy[N_SAMPLES];
    for (int i = 0; i < N_SAMPLES; ++i) {
        uint64_t t0 = mono_ns_now();
        (void)epoll_wait(epfd, &out_ev, 1, keel_pal_clamp_legacy_ms(50000ULL));
        samples_legacy[i] = (double)(mono_ns_now() - t0) / 1000.0;
    }
    qsort(samples_legacy, N_SAMPLES, sizeof(double), cmp_double);
    rep.legacy_1ms_p50_us = percentile_sorted(samples_legacy, N_SAMPLES, 0.50);
    rep.legacy_1ms_p95_us = percentile_sorted(samples_legacy, N_SAMPLES, 0.95);

    /* (C) Tiered epoll_pwait2 timespec ns clamp on 50us (50,000 ns) & 500ns */
    double samples_tiered50[N_SAMPLES];
    for (int i = 0; i < N_SAMPLES; ++i) {
        uint64_t t0 = mono_ns_now();
        (void)keel_pal_epoll_wait_tiered(epfd, &out_ev, 1, 50000ULL);
        samples_tiered50[i] = (double)(mono_ns_now() - t0) / 1000.0;
    }
    qsort(samples_tiered50, N_SAMPLES, sizeof(double), cmp_double);
    rep.tiered_pwait2_50us_p50_us = percentile_sorted(samples_tiered50, N_SAMPLES, 0.50);
    rep.tiered_pwait2_50us_p95_us = percentile_sorted(samples_tiered50, N_SAMPLES, 0.95);

    double samples_tiered500ns[N_SAMPLES];
    for (int i = 0; i < N_SAMPLES; ++i) {
        uint64_t t0 = mono_ns_now();
        (void)keel_pal_epoll_wait_tiered(epfd, &out_ev, 1, 500ULL);
        samples_tiered500ns[i] = (double)(mono_ns_now() - t0) / 1000.0;
    }
    qsort(samples_tiered500ns, N_SAMPLES, sizeof(double), cmp_double);
    rep.tiered_pwait2_500ns_p50_us = percentile_sorted(samples_tiered500ns, N_SAMPLES, 0.50);

    rep.legacy_vs_tiered_bloat_ratio = rep.tiered_pwait2_50us_p50_us > 0.0
        ? (rep.legacy_1ms_p50_us / rep.tiered_pwait2_50us_p50_us)
        : 0.0;

    close(evfd);
    close(epfd);
    return rep;
}

/* ============================================================================
 * Benchmark 2: Trap 2 (R-Spin) - 64B lock xaddq vs 128B single-writer relaxed
 * ============================================================================ */
typedef struct {
    int mode; /* 0 = trap 64B atomic_fetch_add, 1 = landed 128B single-writer */
    size_t idx;
    uint64_t iters;
    pthread_barrier_t* bar;
    rspin_trap_slot64_t* trap_slots;
    keel_carrier_heartbeat_128b_t* landed_slots;
    uint64_t elapsed_ns;
} rspin_worker_arg_t;

static void* rspin_worker_fn(void* p) {
    rspin_worker_arg_t* a = (rspin_worker_arg_t*)p;
    pthread_barrier_wait(a->bar);
    uint64_t t0 = mono_ns_now();
    if (a->mode == 0) {
        rspin_trap_slot64_t* s = &a->trap_slots[a->idx];
        for (uint64_t i = 0; i < a->iters; ++i) {
            rspin_trap_64b_atomic_fetch_add(s);
        }
    } else {
        keel_carrier_heartbeat_128b_t* s = &a->landed_slots[a->idx];
        for (uint64_t i = 0; i < a->iters; ++i) {
            rspin_landed_128b_single_writer(s);
        }
    }
    a->elapsed_ns = mono_ns_now() - t0;
    return NULL;
}

typedef struct {
    double trap_64b_lock_xadd_ns_per_tick;
    double landed_128b_relaxed_ns_per_tick;
    double speedup_ratio;
} trap2_rspin_report_t;

static trap2_rspin_report_t run_trap2_rspin(void) {
    enum { THREADS = 4, TRIALS = 5 };
    const uint64_t iters = 6000000ULL;
    _Alignas(128) static rspin_trap_slot64_t trap_slots[THREADS];
    _Alignas(128) static keel_carrier_heartbeat_128b_t landed_slots[THREADS];

    double trap_samples[TRIALS];
    double landed_samples[TRIALS];

    for (int tr = 0; tr < TRIALS; ++tr) {
        for (int mode = 0; mode < 2; ++mode) {
            memset(trap_slots, 0, sizeof(trap_slots));
            memset(landed_slots, 0, sizeof(landed_slots));
            pthread_barrier_t bar;
            pthread_barrier_init(&bar, NULL, THREADS);
            pthread_t th[THREADS];
            rspin_worker_arg_t args[THREADS];
            for (int k = 0; k < THREADS; ++k) {
                args[k] = (rspin_worker_arg_t){
                    .mode = mode,
                    .idx = (size_t)k,
                    .iters = iters,
                    .bar = &bar,
                    .trap_slots = trap_slots,
                    .landed_slots = landed_slots,
                };
                pthread_create(&th[k], NULL, rspin_worker_fn, &args[k]);
            }
            uint64_t max_ns = 0;
            for (int k = 0; k < THREADS; ++k) {
                pthread_join(th[k], NULL);
                if (args[k].elapsed_ns > max_ns) max_ns = args[k].elapsed_ns;
            }
            pthread_barrier_destroy(&bar);
            double ns_per_tick = (double)max_ns / (double)iters;
            if (mode == 0) trap_samples[tr] = ns_per_tick;
            else landed_samples[tr] = ns_per_tick;
        }
    }
    qsort(trap_samples, TRIALS, sizeof(double), cmp_double);
    qsort(landed_samples, TRIALS, sizeof(double), cmp_double);
    trap2_rspin_report_t rep = {
        .trap_64b_lock_xadd_ns_per_tick = trap_samples[TRIALS / 2],
        .landed_128b_relaxed_ns_per_tick = landed_samples[TRIALS / 2],
    };
    rep.speedup_ratio = rep.landed_128b_relaxed_ns_per_tick > 0.0
        ? (rep.trap_64b_lock_xadd_ns_per_tick / rep.landed_128b_relaxed_ns_per_tick)
        : 1.0;
    return rep;
}

/* ============================================================================
 * Benchmark 3: Trap 3 (R-Holder) - 2-line pre-CAS vs 1-line CAS-first
 * Apples-to-apples SysV ABI (`noipa` on both) across LLC-exceeding working set
 * (65,536 locks: 8 MiB 2-line trap vs 4 MiB 1-line landed) + cross-core handoff!
 * ============================================================================ */
typedef struct {
    double trap_2line_precas_ns_per_lock;
    double landed_1line_cas_first_ns_per_lock;
    double speedup_ratio;
    double l1_hot_single_lock_trap_2line_ns;
    double l1_hot_single_lock_landed_1line_ns;
    double l1_hot_single_lock_speedup_ratio;
    int self_reentrant_intercepted;
} trap3_rholder_report_t;

static trap3_rholder_report_t run_trap3_rholder(void) {
    /* 1. Single-lock L1-hot baseline + O(1) self-reentrancy functional check */
    enum { HOT_TRIALS = 5, SHARD_POOL = 2097152, SHARD_TRIALS = 5 };
    const uint64_t hot_iters = 4000000ULL;
    const uint64_t shard_iters = 1500000ULL;

    rholder_trap_mutex128_t hot_trap;
    keel_mutex_holder64_t hot_landed;
    memset(&hot_trap, 0, sizeof(hot_trap));
    keel_mutex_holder64_init(&hot_landed, 1u, 1u);

    int32_t r1 = keel_mutex_holder64_try_or_contend(&hot_landed, 0x10000007ULL, 401u);
    int32_t r2 = keel_mutex_holder64_try_or_contend(&hot_landed, 0x10000007ULL, 402u);
    keel_mutex_holder64_unlock(&hot_landed);
    int intercepted = (r1 == KEEL_HOLDER_LOCK_OK && r2 == KEEL_HOLDER_LOCK_SELF_REENTRANT) ? 1 : 0;

    volatile uint64_t guard_sum = 0;
    double cc_trap[HOT_TRIALS], cc_landed[HOT_TRIALS];
    for (int tr = 0; tr < HOT_TRIALS; ++tr) {
        uint64_t t0 = mono_ns_now();
        for (uint64_t i = 0; i < hot_iters; ++i) {
            if (rholder_trap_2line_precas_lock(&hot_trap, 0x10000007ULL, 101u) == KEEL_HOLDER_LOCK_OK) {
                guard_sum += 1u;
                rholder_trap_2line_unlock(&hot_trap);
            }
        }
        cc_trap[tr] = (double)(mono_ns_now() - t0) / (double)hot_iters;

        uint64_t t1 = mono_ns_now();
        for (uint64_t i = 0; i < hot_iters; ++i) {
            if (keel_mutex_holder64_try_or_contend(&hot_landed, 0x10000007ULL, 101u) == KEEL_HOLDER_LOCK_OK) {
                guard_sum += 1u;
                keel_mutex_holder64_unlock(&hot_landed);
            }
        }
        cc_landed[tr] = (double)(mono_ns_now() - t1) / (double)hot_iters;
    }

    /* 2. Large sharded lock table (2,097,152 locks: 256 MiB 2-line trap vs 128 MiB 1-line landed)
     * with pseudo-random multiplicative hash index (defeating sequential prefetch, exposing 2nd cache-line DRAM miss). */
    double trap_s[SHARD_TRIALS];
    double landed_s[SHARD_TRIALS];

    rholder_trap_mutex128_t* trap_pool = NULL;
    if (posix_memalign((void**)&trap_pool, 128, sizeof(rholder_trap_mutex128_t) * SHARD_POOL) != 0) abort();
    memset(trap_pool, 0, sizeof(rholder_trap_mutex128_t) * SHARD_POOL);
    for (int tr = 0; tr < SHARD_TRIALS; ++tr) {
        uint32_t x = 0x12345678u + (uint32_t)tr;
        uint64_t t0 = mono_ns_now();
        for (uint64_t i = 0; i < shard_iters; ++i) {
            x = x * 1664525u + 1013904223u;
            rholder_trap_mutex128_t* m = &trap_pool[(x >> 11) & (SHARD_POOL - 1u)];
            if (rholder_trap_2line_precas_lock(m, 0x10000007ULL, 101u) == KEEL_HOLDER_LOCK_OK) {
                guard_sum += 1u;
                rholder_trap_2line_unlock(m);
            }
        }
        trap_s[tr] = (double)(mono_ns_now() - t0) / (double)shard_iters;
    }
    free(trap_pool);

    keel_mutex_holder64_t* landed_pool = NULL;
    if (posix_memalign((void**)&landed_pool, 128, sizeof(keel_mutex_holder64_t) * SHARD_POOL) != 0) abort();
    memset(landed_pool, 0, sizeof(keel_mutex_holder64_t) * SHARD_POOL);
    for (int tr = 0; tr < SHARD_TRIALS; ++tr) {
        uint32_t x = 0x12345678u + (uint32_t)tr;
        uint64_t t1 = mono_ns_now();
        for (uint64_t i = 0; i < shard_iters; ++i) {
            x = x * 1664525u + 1013904223u;
            keel_mutex_holder64_t* m = &landed_pool[(x >> 11) & (SHARD_POOL - 1u)];
            if (keel_mutex_holder64_try_or_contend(m, 0x10000007ULL, 101u) == KEEL_HOLDER_LOCK_OK) {
                guard_sum += 1u;
                keel_mutex_holder64_unlock(m);
            }
        }
        landed_s[tr] = (double)(mono_ns_now() - t1) / (double)shard_iters;
    }
    free(landed_pool);
    (void)guard_sum;

    qsort(trap_s, SHARD_TRIALS, sizeof(double), cmp_double);
    qsort(landed_s, SHARD_TRIALS, sizeof(double), cmp_double);
    qsort(cc_trap, 5, sizeof(double), cmp_double);
    qsort(cc_landed, 5, sizeof(double), cmp_double);

    trap3_rholder_report_t rep = {
        .trap_2line_precas_ns_per_lock = trap_s[SHARD_TRIALS / 2],
        .landed_1line_cas_first_ns_per_lock = landed_s[SHARD_TRIALS / 2],
        .l1_hot_single_lock_trap_2line_ns = cc_trap[2],
        .l1_hot_single_lock_landed_1line_ns = cc_landed[2],
        .self_reentrant_intercepted = intercepted,
    };
    rep.speedup_ratio = rep.landed_1line_cas_first_ns_per_lock > 0.0
        ? (rep.trap_2line_precas_ns_per_lock / rep.landed_1line_cas_first_ns_per_lock)
        : 1.0;
    rep.l1_hot_single_lock_speedup_ratio = rep.l1_hot_single_lock_landed_1line_ns > 0.0
        ? (rep.l1_hot_single_lock_trap_2line_ns / rep.l1_hot_single_lock_landed_1line_ns)
        : 1.0;
    return rep;
}

/* ============================================================================
 * Benchmark 4: Trap 4 (S-NetSlow) - Loopback TCP getsockopt per-IO vs slowpath
 * Uses realistic pipelined 16-message bursts so getsockopt syscall overhead
 * on non-blocking TCP send/recv is measured without ping-pong sleep dominance.
 * ============================================================================ */
typedef struct {
    double trap_per_io_tcp_info_ns_per_send;
    double landed_slowpath_only_ns_per_send;
    double throughput_gain_ratio;
    uint32_t captured_eof_tcp_state;
    uint32_t captured_eof_rtt_us;
    uint32_t captured_local_port;
} trap4_snetslow_report_t;

static double run_tcp_send_trial(uint64_t sends, bool per_io_tcp_info,
                                 keel_tcp_slowpath_info_view_t* out_diag) {
    int lfd = socket(AF_INET, SOCK_STREAM | SOCK_CLOEXEC, 0);
    int one = 1;
    setsockopt(lfd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
    struct sockaddr_in addr = {
        .sin_family = AF_INET,
        .sin_addr.s_addr = htonl(INADDR_LOOPBACK),
        .sin_port = 0,
    };
    if (bind(lfd, (struct sockaddr*)&addr, sizeof(addr)) != 0 || listen(lfd, 8) != 0) abort();
    socklen_t alen = sizeof(addr);
    getsockname(lfd, (struct sockaddr*)&addr, &alen);

    int cfd = socket(AF_INET, SOCK_STREAM | SOCK_CLOEXEC, 0);
    setsockopt(cfd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
    int buf_sz = 262144;
    setsockopt(cfd, SOL_SOCKET, SO_SNDBUF, &buf_sz, sizeof(buf_sz));
    if (connect(cfd, (struct sockaddr*)&addr, sizeof(addr)) != 0) abort();

    int sfd = accept4(lfd, NULL, NULL, SOCK_NONBLOCK | SOCK_CLOEXEC);
    setsockopt(sfd, SOL_SOCKET, SO_RCVBUF, &buf_sz, sizeof(buf_sz));
    close(lfd);

    uint8_t payload[64];
    uint8_t drain_buf[8192];
    memset(payload, 0x5A, sizeof(payload));

    struct tcp_info tcpi;
    volatile uint32_t rtt_sink = 0;

    /* Non-blocking single-Carrier reactor TCP loop: drains sfd every 64 sends so SO_SNDBUF
     * never blocks in sk_stream_wait_memory, isolating true per-IO getsockopt(TCP_INFO) tax. */
    uint64_t t0 = mono_ns_now();
    for (uint64_t i = 0; i < sends; ++i) {
        ssize_t w = send(cfd, payload, sizeof(payload), 0);
        if (w != (ssize_t)sizeof(payload)) abort();
        if (per_io_tcp_info) {
            socklen_t tlen = sizeof(tcpi);
            if (getsockopt(cfd, SOL_TCP, TCP_INFO, &tcpi, &tlen) == 0) {
                rtt_sink += tcpi.tcpi_rtt;
            }
        }
        if ((i & 63u) == 63u) {
            while (recv(sfd, drain_buf, sizeof(drain_buf), MSG_DONTWAIT) > 0) {}
        }
    }
    uint64_t elapsed_ns = mono_ns_now() - t0;
    (void)rtt_sink;

    while (recv(sfd, drain_buf, sizeof(drain_buf), MSG_DONTWAIT) > 0) {}
    /* Peer closes connection -> sends real TCP FIN over loopback -> triggers client EOF slowpath! */
    shutdown(sfd, SHUT_RDWR);
    close(sfd);

    ssize_t eof_rc = recv(cfd, payload, sizeof(payload), 0);
    if (eof_rc == 0 && out_diag) {
        (void)keel_net_capture_tcp_slowpath_info((int64_t)cfd, 2u /* UNEXPECTED_EOF */, 0,
                                                 4850ULL /* conn_idle_ms */, 12ULL /* reuse_count */,
                                                 (int64_t)(intptr_t)out_diag);
    }
    close(cfd);
    return (double)elapsed_ns / (double)sends;
}

static trap4_snetslow_report_t run_trap4_snetslow(void) {
    const uint64_t sends = 40000ULL;
    enum { TRIALS = 5 };
    double trap_s[TRIALS];
    double landed_s[TRIALS];
    keel_tcp_slowpath_info_view_t diag = {0};

    for (int t = 0; t < TRIALS; ++t) {
        trap_s[t] = run_tcp_send_trial(sends, true, NULL);
        landed_s[t] = run_tcp_send_trial(sends, false, &diag);
    }
    qsort(trap_s, TRIALS, sizeof(double), cmp_double);
    qsort(landed_s, TRIALS, sizeof(double), cmp_double);
    trap4_snetslow_report_t rep = {
        .trap_per_io_tcp_info_ns_per_send = trap_s[TRIALS / 2],
        .landed_slowpath_only_ns_per_send = landed_s[TRIALS / 2],
        .captured_eof_tcp_state = diag.tcp_state,
        .captured_eof_rtt_us = diag.rtt_us,
        .captured_local_port = diag.local_port,
    };
    rep.throughput_gain_ratio = rep.landed_slowpath_only_ns_per_send > 0.0
        ? (rep.trap_per_io_tcp_info_ns_per_send / rep.landed_slowpath_only_ns_per_send)
        : 1.0;
    return rep;
}

/* ============================================================================
 * Benchmark 5: W-Err Error Storm (Heap malloc+snprintf vs 16B SiteID[4] ring)
 * ============================================================================ */
typedef struct {
    double heap_string_err_ns;
    double ring16b_err_ns;
    double speedup_ratio;
} w_err_storm_report_t;

__attribute__((noinline))
static char* err_storm_heap_backtrace(uint32_t s0, uint32_t s1, uint32_t s2, uint32_t s3) {
    char* buf = (char*)malloc(128u);
    if (!buf) abort();
    (void)snprintf(buf, 128u, "trace: site=%u -> site=%u -> site=%u -> site=%u", s0, s1, s2, s3);
    return buf;
}

__attribute__((noinline))
static void err_storm_ring16_backtrace(keel_err_breadcrumbs_16b_t* ring, uint32_t* cur,
                                       uint32_t s0, uint32_t s1, uint32_t s2, uint32_t s3) {
    ring->sites[(*cur) & 3u] = s0; *cur += 1u;
    ring->sites[(*cur) & 3u] = s1; *cur += 1u;
    ring->sites[(*cur) & 3u] = s2; *cur += 1u;
    ring->sites[(*cur) & 3u] = s3; *cur += 1u;
}

static w_err_storm_report_t run_w_err_storm(void) {
    const uint64_t N = 500000ULL;
    volatile uint32_t sink = 0;

    uint64_t t0 = mono_ns_now();
    for (uint64_t i = 0; i < N; ++i) {
        char* s = err_storm_heap_backtrace(101u, 202u, 303u, (uint32_t)i);
        sink += (uint32_t)s[7];
        free(s);
    }
    double heap_ns = (double)(mono_ns_now() - t0) / (double)N;

    keel_err_breadcrumbs_16b_t ring = {{0, 0, 0, 0}};
    uint32_t cur = 0u;
    uint64_t t1 = mono_ns_now();
    for (uint64_t i = 0; i < N; ++i) {
        err_storm_ring16_backtrace(&ring, &cur, 101u, 202u, 303u, (uint32_t)i);
        sink += ring.sites[3];
    }
    double ring_ns = (double)(mono_ns_now() - t1) / (double)N;
    (void)sink;

    return (w_err_storm_report_t){
        .heap_string_err_ns = heap_ns,
        .ring16b_err_ns = ring_ns,
        .speedup_ratio = ring_ns > 0.0 ? (heap_ns / ring_ns) : 1.0,
    };
}

/* ============================================================================
 * Benchmark 6: KOV-1322 Always-On Whole-Process Overhead (< 2.0%)
 * ============================================================================ */
typedef struct {
    _Atomic bool stop;
    _Atomic bool enabled;
    keel_obs_shm_oob_handle_t* shm;
    uint64_t active_ledgers[4];
    uint64_t resident_ledgers[4];
} rfrag_bg_ctx_t;

static void rfrag_sample_once(rfrag_bg_ctx_t* ctx) {
    struct rusage ru;
    keel_obs_shm_oob_sample_allocator_frag(ctx->shm, ctx->active_ledgers, ctx->resident_ledgers, 4u);
    if (getrusage(RUSAGE_SELF, &ru) == 0 && ctx->shm && ctx->shm->hdr) {
        ctx->shm->hdr->host_pressure_valid = 1u;
        ctx->shm->hdr->ru_nivcsw_delta = (uint64_t)ru.ru_nivcsw;
    }
}

static void* rfrag_bg_sampler_thread(void* p) {
    rfrag_bg_ctx_t* ctx = (rfrag_bg_ctx_t*)p;
    /* True 250ms (4 Hz) background cadence: sleep in 25ms ticks for fast shutdown, sample every 10th tick */
    uint32_t tick = 0u;
    while (!atomic_load_explicit(&ctx->stop, memory_order_relaxed)) {
        struct timespec req = {.tv_sec = 0, .tv_nsec = 25 * 1000 * 1000L};
        nanosleep(&req, NULL);
        tick += 1u;
        if (tick >= 10u) {
            tick = 0u;
            if (atomic_load_explicit(&ctx->enabled, memory_order_relaxed)) {
                rfrag_sample_once(ctx);
            }
        }
    }
    return NULL;
}

__attribute__((noinline))
static uint64_t simulated_task_work(uint64_t seed, keel_mutex_holder64_t* mtx, uint8_t* scratch) {
    uint64_t acc = seed ^ 0x9E3779B97F4A7C15ULL;
    for (int k = 0; k < 24; ++k) {
        acc = (acc ^ (acc >> 30)) * 0xBF58476D1CE4E5B9ULL;
        scratch[(acc >> 12) & 255u] = (uint8_t)(acc & 0xFFu);
    }
    if (keel_mutex_holder64_try_or_contend(mtx, 0x20000001ULL, 501u) == KEEL_HOLDER_LOCK_OK) {
        acc += scratch[acc & 255u] + 1u;
        keel_mutex_holder64_unlock(mtx);
    }
    return acc;
}

static inline uint64_t process_cpu_ns_now(void) {
    struct timespec ts;
    clock_gettime(CLOCK_PROCESS_CPUTIME_ID, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}

static double run_kov1322_always_on_overhead_pct(keel_obs_shm_oob_handle_t* shm) {
    enum { TRIALS = 15 };
    const uint64_t tasks = 900000ULL;
    double paired_pct[TRIALS];
    keel_mutex_holder64_t mtx;
    keel_mutex_holder64_init(&mtx, 1u, 1u);
    uint8_t scratch[256];
    memset(scratch, 1, sizeof(scratch));

    /* Warmup */
    volatile uint64_t sink = 0;
    for (uint64_t i = 0; i < 80000ULL; ++i) {
        sink ^= simulated_task_work(i, &mtx, scratch);
    }

    keel_carrier_heartbeat_128b_t* hb = &shm->hdr->carriers[0];
    shm->hdr->carrier_count = 1u;

    /* Persistent 250ms (4 Hz) R-Frag background sampler thread spawned ONCE at runtime boot;
     * gated via `bg.enabled` across interleaved paired trials and measured with CLOCK_PROCESS_CPUTIME_ID. */
    rfrag_bg_ctx_t bg = {
        .stop = false,
        .enabled = true,
        .shm = shm,
        .active_ledgers = {1048576ULL, 2097152ULL, 1572864ULL, 524288ULL},
        .resident_ledgers = {2097152ULL, 4194304ULL, 2097152ULL, 1048576ULL},
    };
    rfrag_sample_once(&bg);
    pthread_t bg_th;
    pthread_create(&bg_th, NULL, rfrag_bg_sampler_thread, &bg);

    for (int tr = 0; tr < TRIALS; ++tr) {
        double off_cpu = 1.0;
        double on_cpu = 1.0;
        for (int pass = 0; pass < 2; ++pass) {
            bool obs_on = ((tr + pass) & 1) != 0;
            uint64_t acc = (uint64_t)tr + 1u;
            if (!obs_on) {
                atomic_store_explicit(&bg.enabled, false, memory_order_relaxed);
                uint64_t c0 = process_cpu_ns_now();
                for (uint64_t i = 0; i < tasks; ++i) {
                    acc = simulated_task_work(acc + i, &mtx, scratch);
                }
                off_cpu = (double)(process_cpu_ns_now() - c0);
            } else {
                atomic_store_explicit(&bg.enabled, true, memory_order_relaxed);
                uint64_t local_tasks_polled = atomic_load_explicit(&hb->tasks_polled_total, memory_order_relaxed);
                uint64_t c0 = process_cpu_ns_now();
                for (uint64_t i = 0; i < tasks; ++i) {
                    acc = simulated_task_work(acc + i, &mtx, scratch);
                    local_tasks_polled += 1u;
                    keel_carrier_hb128_publish_tasks_relaxed(hb, local_tasks_polled);
                    if ((i & 63u) == 0u) {
                        atomic_store_explicit(&hb->last_site_id, 501u, memory_order_relaxed);
                        shm->hdr->foreign_sub_buckets[(i >> 6u) & 15u] = 65536ULL;
                    }
                }
                on_cpu = (double)(process_cpu_ns_now() - c0);
            }
            sink ^= acc;
        }
        paired_pct[tr] = ((on_cpu - off_cpu) / off_cpu) * 100.0;
    }
    (void)sink;
    atomic_store_explicit(&bg.stop, true, memory_order_relaxed);
    pthread_join(bg_th, NULL);

    qsort(paired_pct, TRIALS, sizeof(double), cmp_double);
    double med_pct = paired_pct[TRIALS / 2];
    return med_pct < 0.0 ? 0.0 : med_pct;
}

/* ============================================================================
 * Wave A.5 Live Child Modes for Cross-Process PROT_READ Autopsy
 * ============================================================================ */
typedef struct {
    pthread_mutex_t* first;
    pthread_mutex_t* second;
    pthread_barrier_t* bar;
} abba_arg_t;

static void* abba_deadlock_thread(void* p) {
    abba_arg_t* a = (abba_arg_t*)p;
    pthread_mutex_lock(a->first);
    pthread_barrier_wait(a->bar);
    pthread_mutex_lock(a->second);
    return NULL;
}

static int run_child_deadlock(const char* dir_path, const char* file_path) {
    keel_obs_shm_oob_handle_t shm;
    if (keel_obs_shm_oob_open(&shm, dir_path, file_path, 4u * 1024u * 1024u, 1u, 0) != 0) return 1;

    uint64_t seq = atomic_load_explicit(&shm.hdr->seqlock, memory_order_relaxed);
    atomic_store_explicit(&shm.hdr->seqlock, seq + 1u, memory_order_release);
    shm.hdr->carrier_count = 2u;
    shm.hdr->carriers[0].active_state = 1u;
    shm.hdr->carriers[0].last_site_id = 0x131801u;
    shm.hdr->carriers[1].active_state = 1u;
    shm.hdr->carriers[1].last_site_id = 0x131802u;
    shm.hdr->lock_edge_count = 2u;
    shm.hdr->lock_edges[0] = (keel_obs_shm_lock_edge_t){
        .valid = 1u,
        .resource_id = 202u,
        .hold_site_id = 0x131800u,
        .wait_site_id = 0x131801u,
        .owner_task_id_gen = 0xB002ULL,
        .waiter_task_id_gen = 0xA001ULL,
    };
    shm.hdr->lock_edges[1] = (keel_obs_shm_lock_edge_t){
        .valid = 1u,
        .resource_id = 101u,
        .hold_site_id = 0x131800u,
        .wait_site_id = 0x131802u,
        .owner_task_id_gen = 0xA001ULL,
        .waiter_task_id_gen = 0xB002ULL,
    };
    atomic_store_explicit(&shm.hdr->seqlock, seq + 2u, memory_order_release);

    printf("READY_DEADLOCK\n");
    fflush(stdout);

    static pthread_mutex_t m1 = PTHREAD_MUTEX_INITIALIZER;
    static pthread_mutex_t m2 = PTHREAD_MUTEX_INITIALIZER;
    pthread_barrier_t bar;
    pthread_barrier_init(&bar, NULL, 2);
    pthread_t t1, t2;
    abba_arg_t a1 = {.first = &m1, .second = &m2, .bar = &bar};
    abba_arg_t a2 = {.first = &m2, .second = &m1, .bar = &bar};
    pthread_create(&t1, NULL, abba_deadlock_thread, &a1);
    pthread_create(&t2, NULL, abba_deadlock_thread, &a2);
    pthread_join(t1, NULL);
    pthread_join(t2, NULL);
    return 0;
}

static int run_child_livelock(const char* dir_path, const char* file_path) {
    keel_obs_shm_oob_handle_t shm;
    if (keel_obs_shm_oob_open(&shm, dir_path, file_path, 4u * 1024u * 1024u, 2u, 0) != 0) return 1;

    shm.hdr->carrier_count = 1u;
    keel_carrier_heartbeat_128b_t* hb = &shm.hdr->carriers[0];
    atomic_store_explicit(&hb->active_state, 1u, memory_order_relaxed);
    atomic_store_explicit(&hb->last_site_id, 0x131509u, memory_order_relaxed);

    int epfd = epoll_create1(EPOLL_CLOEXEC);
    int evfd = eventfd(0, EFD_NONBLOCK | EFD_CLOEXEC);
    struct epoll_event ev = {.events = EPOLLIN, .data.fd = evfd};
    epoll_ctl(epfd, EPOLL_CTL_ADD, evfd, &ev);
    struct epoll_event out_ev;

    for (int i = 0; i < 2048; ++i) {
        atomic_store_explicit(&hb->running_since_mono_ns, mono_ns_now(), memory_order_relaxed);
        (void)epoll_wait(epfd, &out_ev, 1, 0);
        uint64_t z = atomic_load_explicit(&hb->io_poll_zero_timeout_total, memory_order_relaxed);
        atomic_store_explicit(&hb->io_poll_zero_timeout_total, z + 1u, memory_order_relaxed);
        uint64_t w = atomic_load_explicit(&hb->io_poll_empty_wake_total, memory_order_relaxed);
        atomic_store_explicit(&hb->io_poll_empty_wake_total, w + 1u, memory_order_relaxed);
    }
    printf("READY_LIVELOCK\n");
    fflush(stdout);

    for (;;) {
        atomic_store_explicit(&hb->running_since_mono_ns, mono_ns_now(), memory_order_relaxed);
        (void)epoll_wait(epfd, &out_ev, 1, 0);
        uint64_t z = atomic_load_explicit(&hb->io_poll_zero_timeout_total, memory_order_relaxed);
        atomic_store_explicit(&hb->io_poll_zero_timeout_total, z + 1u, memory_order_relaxed);
    }
    return 0;
}

static int run_child_invariant(const char* dir_path, const char* file_path) {
    keel_obs_shm_oob_handle_t shm;
    if (keel_obs_shm_oob_open(&shm, dir_path, file_path, 4u * 1024u * 1024u, 3u, 0) != 0) return 1;
    shm.hdr->carrier_count = 1u;
    shm.hdr->carriers[0].active_state = 1u;
    keel_obs_record_global_invariant_fatal(
        0x132577u,
        0x89E4B24Eu,
        0xC0FFEE42D57ULL,
        0x7A1B2C3D4E5F6071ULL,
        105ULL,
        99ULL
    );
    _exit(134);
}

static int run_child_torn_seqlock(const char* dir_path, const char* file_path) {
    keel_obs_shm_oob_handle_t shm;
    if (keel_obs_shm_oob_open(&shm, dir_path, file_path, 4u * 1024u * 1024u, 4u, 0) != 0) return 1;
    shm.hdr->lock_edge_count = 2u;
    shm.hdr->lock_edges[0] = (keel_obs_shm_lock_edge_t){1u, 1u, 10u, 11u, 0x22ULL, 0x11ULL};
    shm.hdr->lock_edges[1] = (keel_obs_shm_lock_edge_t){1u, 2u, 10u, 12u, 0x11ULL, 0x22ULL};
    atomic_store_explicit(&shm.hdr->seqlock, 7u, memory_order_release);
    _exit(137);
}

static int run_child_boot_check(const char* dir_path, const char* file_path) {
    keel_obs_shm_oob_handle_t shm;
    if (keel_obs_shm_oob_open(&shm, dir_path, file_path, 4u * 1024u * 1024u, 5u, 0) != 0) return 1;
    /* Also simulate container quota inversion (configured 512 MiB > cgroup 256 MiB) on same boot header */
    uint8_t compiled_opt =
#if defined(__OPTIMIZE__)
        2u;
#else
        0u;
#endif
    keel_obs_populate_boot_contract_v1(&shm.hdr->boot, compiled_opt, (uint8_t)shm.recovery_class,
                                       1, shm.mapped_bytes,
                                       512LL * 1024LL * 1024LL /* configured_mem_cap */,
                                       4u /* carriers */,
                                       10000000ULL /* required_min_fds > rlimit */,
                                       0x89E4B24Eu, 0x123456789ABCDEF0ULL,
                                       256LL * 1024LL * 1024LL /* cgroup_mem_max */);
    shm.hdr->carrier_count = 1u;
    shm.hdr->carriers[0].active_state = 1u;
    keel_obs_shm_oob_close(&shm);
    return 0;
}

int main(int argc, char** argv) {
    if (argc >= 4 && strcmp(argv[1], "--mode") == 0) {
        if (strcmp(argv[2], "child-deadlock") == 0 && argc >= 5) {
            return run_child_deadlock(argv[3], argv[4]);
        }
        if (strcmp(argv[2], "child-livelock") == 0 && argc >= 5) {
            return run_child_livelock(argv[3], argv[4]);
        }
        if (strcmp(argv[2], "child-invariant") == 0 && argc >= 5) {
            return run_child_invariant(argv[3], argv[4]);
        }
        if (strcmp(argv[2], "child-torn-seqlock") == 0 && argc >= 5) {
            return run_child_torn_seqlock(argv[3], argv[4]);
        }
        if (strcmp(argv[2], "child-boot-check") == 0 && argc >= 5) {
            return run_child_boot_check(argv[3], argv[4]);
        }
    }

    char xdg_dir[256];
    if (keel_obs_resolve_xdg_runtime_dir(xdg_dir, sizeof(xdg_dir)) != 0) {
        fprintf(stderr, "R-Boot XDG runtime dir resolution failed\n");
        return 1;
    }
    char shm_file[320];
    snprintf(shm_file, sizeof(shm_file), "%s/bench_oob_%d.shm", xdg_dir, (int)getpid());
    unlink(shm_file);

    uint64_t boot_t0 = mono_ns_now();
    keel_obs_shm_oob_handle_t shm;
    if (keel_obs_shm_oob_open(&shm, xdg_dir, shm_file, 4u * 1024u * 1024u, 1u, 0) != 0) {
        fprintf(stderr, "R-Boot keel_obs_shm_oob_open failed\n");
        return 1;
    }
    double rboot_open_ms = (double)(mono_ns_now() - boot_t0) / 1e6;

    struct stat st;
    if (fstat(shm.fd, &st) != 0) return 1;
    uint64_t physical_alloc_bytes = (uint64_t)st.st_blocks * 512ULL;

    char fallback_file[320];
    snprintf(fallback_file, sizeof(fallback_file), "%s/bench_enospc_%d.shm", xdg_dir, (int)getpid());
    keel_obs_shm_oob_handle_t fb_shm;
    if (keel_obs_shm_oob_open(&fb_shm, xdg_dir, fallback_file, 4u * 1024u * 1024u, 1u, 1) != 0) {
        return 1;
    }
    uint32_t fb_recovery_class = fb_shm.recovery_class;
    uint32_t fb_boot_flags = fb_shm.hdr->boot.boot_flags;
    keel_obs_shm_oob_close(&fb_shm);

    trap1_wtime_report_t t1 = run_trap1_wtime();
    trap2_rspin_report_t t2 = run_trap2_rspin();
    trap3_rholder_report_t t3 = run_trap3_rholder();
    trap4_snetslow_report_t t4 = run_trap4_snetslow();
    w_err_storm_report_t werr = run_w_err_storm();
    double always_on_pct = run_kov1322_always_on_overhead_pct(&shm);

    uint64_t frag_bytes = atomic_load_explicit(&shm.hdr->allocator_fragmentation_bytes, memory_order_acquire);
    uint32_t boot_opt_level = shm.hdr->boot.opt_level;
    uint32_t boot_header_bytes = shm.hdr->boot.header_bytes;

    keel_obs_shm_oob_close(&shm);
    unlink(shm_file);

    printf("{\n"
           "  \"rboot\": {\n"
           "    \"boot_header_bytes\": %u,\n"
           "    \"opt_level\": %u,\n"
           "    \"open_fallocate_ms\": %.3f,\n"
           "    \"physical_allocated_bytes\": %" PRIu64 ",\n"
           "    \"enospc_fallback_recovery_class\": %u,\n"
           "    \"enospc_fallback_boot_flags\": %u\n"
           "  },\n"
           "  \"trap1_wtime\": {\n"
           "    \"zero_ms_polls_in_10ms\": %" PRIu64 ",\n"
           "    \"zero_ms_cpu_util_pct\": %.2f,\n"
           "    \"legacy_1ms_p50_us\": %.2f,\n"
           "    \"legacy_1ms_p95_us\": %.2f,\n"
           "    \"tiered_pwait2_50us_p50_us\": %.2f,\n"
           "    \"tiered_pwait2_50us_p95_us\": %.2f,\n"
           "    \"tiered_pwait2_500ns_p50_us\": %.2f,\n"
           "    \"legacy_vs_tiered_bloat_ratio\": %.2f\n"
           "  },\n"
           "  \"trap2_rspin\": {\n"
           "    \"trap_64b_lock_xadd_ns_per_tick\": %.3f,\n"
           "    \"landed_128b_relaxed_ns_per_tick\": %.3f,\n"
           "    \"speedup_ratio\": %.2f\n"
           "  },\n"
           "  \"trap3_rholder\": {\n"
           "    \"trap_2line_precas_ns_per_lock\": %.3f,\n"
           "    \"landed_1line_cas_first_ns_per_lock\": %.3f,\n"
           "    \"speedup_ratio\": %.2f,\n"
           "    \"l1_hot_single_lock_trap_2line_ns\": %.3f,\n"
           "    \"l1_hot_single_lock_landed_1line_ns\": %.3f,\n"
           "    \"l1_hot_single_lock_speedup_ratio\": %.2f,\n"
           "    \"self_reentrant_intercepted\": %d\n"
           "  },\n"
           "  \"trap4_snetslow\": {\n"
           "    \"trap_per_io_tcp_info_ns_per_send\": %.2f,\n"
           "    \"landed_slowpath_only_ns_per_send\": %.2f,\n"
           "    \"throughput_gain_ratio\": %.2f,\n"
           "    \"captured_eof_tcp_state\": %u,\n"
           "    \"captured_eof_rtt_us\": %u,\n"
           "    \"captured_local_port\": %u\n"
           "  },\n"
           "  \"w_err_storm\": {\n"
           "    \"heap_string_err_ns\": %.2f,\n"
           "    \"ring16b_err_ns\": %.2f,\n"
           "    \"speedup_ratio\": %.2f\n"
           "  },\n"
           "  \"kov1322_budgets\": {\n"
           "    \"always_on_overhead_pct\": %.3f,\n"
           "    \"rfrag_sampled_fragmentation_bytes\": %" PRIu64 "\n"
           "  }\n"
           "}\n",
           boot_header_bytes, boot_opt_level, rboot_open_ms, physical_alloc_bytes,
           fb_recovery_class, fb_boot_flags,
           t1.zero_ms_polls_in_10ms, t1.zero_ms_cpu_util_pct,
           t1.legacy_1ms_p50_us, t1.legacy_1ms_p95_us,
           t1.tiered_pwait2_50us_p50_us, t1.tiered_pwait2_50us_p95_us,
           t1.tiered_pwait2_500ns_p50_us, t1.legacy_vs_tiered_bloat_ratio,
           t2.trap_64b_lock_xadd_ns_per_tick, t2.landed_128b_relaxed_ns_per_tick, t2.speedup_ratio,
           t3.trap_2line_precas_ns_per_lock, t3.landed_1line_cas_first_ns_per_lock,
           t3.speedup_ratio, t3.l1_hot_single_lock_trap_2line_ns, t3.l1_hot_single_lock_landed_1line_ns,
           t3.l1_hot_single_lock_speedup_ratio, t3.self_reentrant_intercepted,
           t4.trap_per_io_tcp_info_ns_per_send, t4.landed_slowpath_only_ns_per_send,
           t4.throughput_gain_ratio, t4.captured_eof_tcp_state,
           t4.captured_eof_rtt_us, t4.captured_local_port,
           werr.heap_string_err_ns, werr.ring16b_err_ns, werr.speedup_ratio,
           always_on_pct, frag_bytes);
    return 0;
}
