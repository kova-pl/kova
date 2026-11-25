#include "keel/runtime/rt_core.h"

#include <stdatomic.h>
#include <stdio.h>
#include <string.h>
#include <time.h>
#if defined(_WIN32)
#include <windows.h>
#endif

#if defined(_MSC_VER) && !defined(__clang__)
#define KEEL_THREAD_LOCAL __declspec(thread)
#else
#define KEEL_THREAD_LOCAL _Thread_local
#endif

static KEEL_THREAD_LOCAL int g_shared_write_lock_depth = 0;

static int64_t monotonic_now_ns(void) {
#if defined(_WIN32)
    LARGE_INTEGER frequency;
    LARGE_INTEGER now;
    if (!QueryPerformanceFrequency(&frequency) || !QueryPerformanceCounter(&now)) return 0;
    const int64_t freq = frequency.QuadPart;
    return (now.QuadPart / freq) * 1000000000LL + ((now.QuadPart % freq) * 1000000000LL) / freq;
#else
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (int64_t)ts.tv_sec * 1000000000LL + (int64_t)ts.tv_nsec;
#endif
}

void keel_domain_boot(keel_domain_t* dom, uint64_t domain_id, int64_t budget_bytes, uint64_t rng_seed) {
    memset(dom, 0, sizeof(*dom));
    dom->domain_id = domain_id;
    dom->rng_seed = rng_seed ? rng_seed : 0x517CC1B727220A95ULL;
    dom->root_budget_bytes = budget_bytes;
    dom->accepting_tasks = true;
}

void keel_domain_shutdown(keel_domain_t* dom) {
    if (!dom) return;
    dom->shutdown_count = 0;
    /* Phase 1: Stop accepting new tasks */
    dom->accepting_tasks = false;
    dom->shutdown_phases[dom->shutdown_count++] = 1;
    /* Phase 2: Cancel and drain TaskManager coroutines & in-flight I/O */
    dom->shutdown_phases[dom->shutdown_count++] = 2;
    /* Phase 3: Flush trace telemetry */
    dom->shutdown_phases[dom->shutdown_count++] = 3;
    /* Phase 4: Destroy io / clock / rng */
    dom->shutdown_phases[dom->shutdown_count++] = 4;
    /* Phase 5: Destroy root MemManager */
    dom->used_budget_bytes = 0;
    dom->shutdown_phases[dom->shutdown_count++] = 5;
}

void keel_task_scope_init(keel_task_scope_t* scope, keel_domain_t* dom,
                          int64_t parent_deadline_ns, int64_t timeout_ns, int64_t budget_limit) {
    memset(scope, 0, sizeof(*scope));
    scope->domain = dom;
    scope->budget_limit = budget_limit;
    if (timeout_ns > 0) {
        int64_t cand = monotonic_now_ns() + timeout_ns;
        scope->deadline_ns = (parent_deadline_ns > 0 && parent_deadline_ns < cand) ? parent_deadline_ns : cand;
    } else {
        scope->deadline_ns = parent_deadline_ns;
    }
}

bool keel_task_budget_charge(keel_task_scope_t* scope, int64_t bytes) {
    if (!scope || bytes <= 0) return true;
    if (scope->budget_limit > 0 && scope->budget_used + bytes > scope->budget_limit) {
        return false;
    }
    if (scope->domain && scope->domain->root_budget_bytes > 0 &&
        scope->domain->used_budget_bytes + bytes > scope->domain->root_budget_bytes) {
        return false;
    }
    scope->budget_used += bytes;
    if (scope->domain) scope->domain->used_budget_bytes += bytes;
    return true;
}

void keel_rt_enter_shared_write_lock(void) {
    ++g_shared_write_lock_depth;
}

void keel_rt_exit_shared_write_lock(void) {
    if (g_shared_write_lock_depth > 0) --g_shared_write_lock_depth;
}

keel_trap_action_t keel_rt_evaluate_trap(const char* kind, const char* msg) {
    (void)kind;
    (void)msg;
    if (g_shared_write_lock_depth > 0) {
        return KEEL_TRAP_POISON_AND_ABORT;
    }
    return KEEL_TRAP_ISOLATE_TASK;
}

#include "keel/runtime/rt_test.h"
#include <stdio.h>
#include <stdlib.h>

void keel_manual_clock_init(keel_manual_clock_t* clk, int64_t start_ns) {
    memset(clk, 0, sizeof(*clk));
    clk->now_ns = start_ns;
}

int64_t keel_manual_clock_now(const keel_manual_clock_t* clk) {
    return clk ? clk->now_ns : 0;
}

bool keel_manual_clock_schedule(keel_manual_clock_t* clk, int64_t delay_ns, void (*cb)(void*), void* ctx) {
    if (!clk || clk->timer_count >= 64) return false;
    clk->timers[clk->timer_count].fire_at_ns = clk->now_ns + delay_ns;
    clk->timers[clk->timer_count].cb = cb;
    clk->timers[clk->timer_count].ctx = ctx;
    clk->timers[clk->timer_count].fired = false;
    clk->timer_count++;
    return true;
}

size_t keel_manual_clock_advance(keel_manual_clock_t* clk, int64_t delta_ns) {
    if (!clk || delta_ns < 0) return 0;
    clk->now_ns += delta_ns;
    size_t fired = 0;
    for (size_t i = 0; i < clk->timer_count; ++i) {
        if (!clk->timers[i].fired && clk->timers[i].fire_at_ns <= clk->now_ns) {
            clk->timers[i].fired = true;
            if (clk->timers[i].cb) clk->timers[i].cb(clk->timers[i].ctx);
            fired++;
        }
    }
    return fired;
}

void keel_test_domain_init(keel_test_domain_t* td, uint64_t seed) {
    memset(td, 0, sizeof(*td));
    td->seed = seed;
    td->rng_state = seed ? seed : 0x9e3779b97f4a7c15ULL;
    keel_manual_clock_init(&td->clock, 0);
}

uint64_t keel_test_domain_rng_next(keel_test_domain_t* td) {
    uint64_t x = td->rng_state;
    x ^= x >> 12;
    x ^= x << 25;
    x ^= x >> 27;
    td->rng_state = x;
    return x * 0x2545f4914f6cdd1dULL;
}

bool keel_test_domain_audit(const keel_test_domain_t* td, char* err_buf, size_t err_cap) {
    if (!td) return true;
    if (td->live_objects != 0 || td->open_handles != 0 || td->active_tasks != 0) {
        if (err_buf && err_cap > 0) {
            snprintf(err_buf, err_cap,
                     "TestDomain resource leak: live_objects=%lld open_handles=%lld active_tasks=%lld",
                     (long long)td->live_objects, (long long)td->open_handles, (long long)td->active_tasks);
        }
        return false;
    }
    return true;
}

int64_t keel_black_box_i64(int64_t v) {
    volatile int64_t sink = v;
    return sink;
}

static int cmp_i64_asc(const void* a, const void* b) {
    int64_t va = *(const int64_t*)a;
    int64_t vb = *(const int64_t*)b;
    return (va > vb) - (va < vb);
}

keel_bench_stats_t keel_bench_compute_percentiles(int64_t* samples_ns, size_t count) {
    keel_bench_stats_t st = {count, 0, 0, 0};
    if (!samples_ns || count == 0) return st;
    qsort(samples_ns, count, sizeof(int64_t), cmp_i64_asc);
    st.p50_ns = samples_ns[(count * 50) / 100];
    st.p99_ns = samples_ns[(count * 99) / 100];
    st.p999_ns = samples_ns[(count * 999) / 1000];
    return st;
}

bool keel_fuzz_run(uint64_t seed, size_t iterations, keel_fuzz_target_fn fn, uint64_t* failing_iter) {
    uint64_t state = seed ? seed : 0xdeadbeefcafeULL;
    for (size_t i = 0; i < iterations; ++i) {
        keel_test_domain_t td;
        keel_test_domain_init(&td, seed ^ (uint64_t)i);
        uint8_t buf[32];
        size_t len = (size_t)(keel_test_domain_rng_next(&td) % sizeof(buf)) + 1;
        for (size_t j = 0; j < len; ++j) {
            state ^= state << 13; state ^= state >> 7; state ^= state << 17;
            buf[j] = (uint8_t)(state & 0xFF);
        }
        if (!fn(buf, len, &td)) {
            if (failing_iter) *failing_iter = (uint64_t)i;
            return false;
        }
        if (!keel_test_domain_audit(&td, NULL, 0)) {
            if (failing_iter) *failing_iter = (uint64_t)i;
            return false;
        }
    }
    return true;
}

#include "keel/runtime/rt_sim.h"

void keel_sim_storage_init(keel_sim_storage_t* st) {
    memset(st, 0, sizeof(*st));
}

int keel_sim_storage_create(keel_sim_storage_t* st, const char* name) {
    if (!st || !name || st->file_count >= KEEL_SIM_MAX_FILES) return -1;
    int fd = (int)st->file_count++;
    keel_sim_file_t* f = &st->files[fd];
    memset(f, 0, sizeof(*f));
    strncpy(f->name, name, sizeof(f->name) - 1);
    f->exists_pending = true;
    f->exists_durable = false;  // Not durable until fsync_dir!
    return fd;
}

bool keel_sim_storage_write_page(keel_sim_storage_t* st, int fd, size_t page_idx, const uint8_t* data_4k) {
    if (!st || fd < 0 || (size_t)fd >= st->file_count || page_idx >= KEEL_SIM_MAX_PAGES || !data_4k) return false;
    keel_sim_file_t* f = &st->files[fd];
    if (!f->exists_pending && !f->exists_durable) return false;
    memcpy(f->dirty_pages[page_idx], data_4k, KEEL_SIM_PAGE_SIZE);
    f->page_dirty[page_idx] = true;
    return true;
}

bool keel_sim_storage_read_page(const keel_sim_storage_t* st, int fd, size_t page_idx, uint8_t* out_4k) {
    if (!st || fd < 0 || (size_t)fd >= st->file_count || page_idx >= KEEL_SIM_MAX_PAGES || !out_4k) return false;
    const keel_sim_file_t* f = &st->files[fd];
    if (!f->exists_pending && !f->exists_durable) return false;
    if (f->page_dirty[page_idx]) memcpy(out_4k, f->dirty_pages[page_idx], KEEL_SIM_PAGE_SIZE);
    else memcpy(out_4k, f->durable_pages[page_idx], KEEL_SIM_PAGE_SIZE);
    return true;
}

void keel_sim_storage_fsync_file(keel_sim_storage_t* st, int fd) {
    if (!st || fd < 0 || (size_t)fd >= st->file_count) return;
    keel_sim_file_t* f = &st->files[fd];
    for (size_t p = 0; p < KEEL_SIM_MAX_PAGES; ++p) {
        if (f->page_dirty[p]) {
            memcpy(f->durable_pages[p], f->dirty_pages[p], KEEL_SIM_PAGE_SIZE);
            f->page_dirty[p] = false;
        }
    }
}

void keel_sim_storage_fsync_dir(keel_sim_storage_t* st) {
    if (!st) return;
    for (size_t i = 0; i < st->file_count; ++i) {
        if (st->files[i].exists_pending) st->files[i].exists_durable = true;
    }
}

void keel_sim_storage_crash_and_reboot(keel_sim_storage_t* st) {
    if (!st) return;
    for (size_t i = 0; i < st->file_count; ++i) {
        keel_sim_file_t* f = &st->files[i];
        // Drop unsynced directory entries and all dirty (un-fsync'd) pages
        f->exists_pending = f->exists_durable;
        for (size_t p = 0; p < KEEL_SIM_MAX_PAGES; ++p) {
            if (f->page_dirty[p]) {
                memcpy(f->dirty_pages[p], f->durable_pages[p], KEEL_SIM_PAGE_SIZE);
                f->page_dirty[p] = false;
            }
        }
    }
}

bool keel_sim_storage_file_exists(const keel_sim_storage_t* st, const char* name) {
    if (!st || !name) return false;
    for (size_t i = 0; i < st->file_count; ++i) {
        if ((st->files[i].exists_durable || st->files[i].exists_pending) &&
            strcmp(st->files[i].name, name) == 0) {
            return true;
        }
    }
    return false;
}

void keel_sim_universe_init(keel_sim_universe_t* u, uint64_t seed, int64_t max_drift_ns) {
    memset(u, 0, sizeof(*u));
    u->seed = seed;
    u->rng_state = seed ? seed : 0x517cc1b727220a95ULL;
    u->max_drift_ns = max_drift_ns;
}

uint64_t keel_sim_rng_next(keel_sim_universe_t* u) {
    uint64_t x = u->rng_state;
    x ^= x >> 12;
    x ^= x << 25;
    x ^= x >> 27;
    u->rng_state = x;
    return x * 0x2545f4914f6cdd1dULL;
}

keel_node_proxy_t keel_sim_spawn_node(keel_sim_universe_t* u, keel_sim_storage_t* storage) {
    keel_node_proxy_t proxy = {0, 0};
    if (!u || u->node_count >= KEEL_SIM_MAX_NODES) return proxy;
    uint32_t nid = (uint32_t)u->node_count++;
    keel_sim_node_t* n = &u->nodes[nid];
    n->node_id = nid;
    n->domain_id = 1000ULL + nid;
    n->clock_drift_ns = u->max_drift_ns > 0 ? (int64_t)(keel_sim_rng_next(u) % (uint64_t)u->max_drift_ns) : 0;
    n->crashed = false;
    n->storage = storage;
    proxy.node_id = nid;
    proxy.domain_id = n->domain_id;
    return proxy;
}

int64_t keel_sim_node_clock_ns(const keel_sim_universe_t* u, uint32_t node_id) {
    if (!u || node_id >= u->node_count) return 0;
    return u->now_ns + u->nodes[node_id].clock_drift_ns;
}

void keel_sim_net_partition(keel_sim_universe_t* u, uint32_t src, uint32_t dst, bool blocked) {
    if (!u || src >= KEEL_SIM_MAX_NODES || dst >= KEEL_SIM_MAX_NODES) return;
    u->partitioned[src][dst] = blocked;
}

bool keel_sim_net_send(keel_sim_universe_t* u, uint32_t src, uint32_t dst,
                       int64_t base_latency_ns, int64_t jitter_ns,
                       int64_t payload, keel_sim_deliver_fn cb, void* ctx) {
    if (!u || u->event_count >= KEEL_SIM_MAX_EVENTS) return false;
    int64_t jitter = jitter_ns > 0 ? (int64_t)(keel_sim_rng_next(u) % (uint64_t)jitter_ns) : 0;
    keel_sim_event_t* ev = &u->events[u->event_count++];
    ev->deliver_at_ns = u->now_ns + base_latency_ns + jitter;
    ev->src_node = src;
    ev->dst_node = dst;
    ev->payload = payload;
    ev->cb = cb;
    ev->ctx = ctx;
    ev->active = true;
    return true;
}

void keel_sim_crash_node(keel_sim_universe_t* u, uint32_t node_id) {
    if (!u || node_id >= u->node_count) return;
    u->nodes[node_id].crashed = true;
    if (u->nodes[node_id].storage) {
        keel_sim_storage_crash_and_reboot(u->nodes[node_id].storage);
    }
}

size_t keel_sim_run_until_idle(keel_sim_universe_t* u) {
    size_t processed = 0;
    for (;;) {
        size_t best = (size_t)-1;
        for (size_t i = 0; i < u->event_count; ++i) {
            if (!u->events[i].active) continue;
            if (best == (size_t)-1 || u->events[i].deliver_at_ns < u->events[best].deliver_at_ns) {
                best = i;
            }
        }
        if (best == (size_t)-1) break;
        keel_sim_event_t ev = u->events[best];
        u->events[best].active = false;
        if (ev.deliver_at_ns > u->now_ns) u->now_ns = ev.deliver_at_ns;
        if (u->partitioned[ev.src_node][ev.dst_node] ||
            (ev.dst_node < u->node_count && u->nodes[ev.dst_node].crashed)) {
            u->dropped_count++;
            continue;
        }
        u->delivered_count++;
        processed++;
        if (ev.cb) ev.cb(ev.dst_node, ev.src_node, ev.payload, ev.ctx);
    }
    return processed;
}
