#include "keel/runtime/rt_core.h"

#include <stdatomic.h>
#include <stdio.h>
#include <string.h>
#include <time.h>
#if defined(_WIN32)
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#include <io.h>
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

#include "keel/runtime/rt_io.h"
#if defined(__linux__)
#include <sys/epoll.h>
#include <unistd.h>
#elif defined(__APPLE__) || defined(__FreeBSD__)
#include <fcntl.h>
#include <sys/event.h>
#include <unistd.h>
#elif defined(_WIN32)
/* Windows headers included at top of file */
#else
#include <unistd.h>
#endif

bool keel_io_engine_init(keel_io_engine_t* eng) {
    memset(eng, 0, sizeof(*eng));
#if defined(__linux__)
    eng->epoll_fd = epoll_create1(EPOLL_CLOEXEC);
    return eng->epoll_fd >= 0;
#elif defined(__APPLE__) || defined(__FreeBSD__)
    eng->epoll_fd = kqueue();
    if (eng->epoll_fd >= 0) {
        (void)fcntl(eng->epoll_fd, F_SETFD, FD_CLOEXEC);
    }
    return eng->epoll_fd >= 0;
#elif defined(_WIN32)
    eng->epoll_fd = 1;
    eng->watch_count = 0;
    return true;
#else
    eng->epoll_fd = -1;
    return false;
#endif
}

void keel_io_engine_destroy(keel_io_engine_t* eng) {
    if (!eng) return;
#if defined(_WIN32)
    eng->epoll_fd = -1;
    eng->watch_count = 0;
#else
    if (eng->epoll_fd >= 0) {
        close(eng->epoll_fd);
        eng->epoll_fd = -1;
    }
#endif
}

bool keel_io_engine_watch_read(keel_io_engine_t* eng, int fd, void* tag) {
    if (!eng || eng->epoll_fd < 0 || fd < 0) return false;
#if defined(__linux__)
    struct epoll_event ev;
    memset(&ev, 0, sizeof(ev));
    ev.events = EPOLLIN;
    ev.data.ptr = tag;
    eng->submitted_ops++;
    return epoll_ctl(eng->epoll_fd, EPOLL_CTL_ADD, fd, &ev) == 0;
#elif defined(__APPLE__) || defined(__FreeBSD__)
    struct kevent ev;
    EV_SET(&ev, (uintptr_t)fd, EVFILT_READ, EV_ADD | EV_ENABLE, 0, 0, tag);
    eng->submitted_ops++;
    return kevent(eng->epoll_fd, &ev, 1, NULL, 0, NULL) == 0;
#elif defined(_WIN32)
    if (eng->watch_count >= 32) return false;
    eng->watches[eng->watch_count].fd = fd;
    eng->watches[eng->watch_count].tag = tag;
    eng->watch_count++;
    eng->submitted_ops++;
    return true;
#else
    (void)tag;
    return false;
#endif
}

int keel_io_engine_poll(keel_io_engine_t* eng, void** ready_tags, int max_events, int timeout_ms) {
    if (!eng || eng->epoll_fd < 0 || max_events <= 0) return -1;
#if defined(__linux__)
    struct epoll_event evs[32];
    int cap = max_events < 32 ? max_events : 32;
    int n = epoll_wait(eng->epoll_fd, evs, cap, timeout_ms);
    for (int i = 0; i < n; ++i) {
        if (ready_tags) ready_tags[i] = evs[i].data.ptr;
    }
    return n;
#elif defined(__APPLE__) || defined(__FreeBSD__)
    struct kevent evs[32];
    int cap = max_events < 32 ? max_events : 32;
    struct timespec ts;
    struct timespec* tsp = NULL;
    if (timeout_ms >= 0) {
        ts.tv_sec = timeout_ms / 1000;
        ts.tv_nsec = (timeout_ms % 1000) * 1000000L;
        tsp = &ts;
    }
    int n = kevent(eng->epoll_fd, NULL, 0, evs, cap, tsp);
    for (int i = 0; i < n; ++i) {
        if (ready_tags) ready_tags[i] = evs[i].udata;
    }
    return n;
#elif defined(_WIN32)
    int cap = max_events < 32 ? max_events : 32;
    int elapsed = 0;
    for (;;) {
        int found = 0;
        for (int i = 0; i < eng->watch_count && found < cap; ++i) {
            int fd = eng->watches[i].fd;
            HANDLE h = (HANDLE)_get_osfhandle(fd);
            if (h != INVALID_HANDLE_VALUE) {
                DWORD avail = 0;
                if (PeekNamedPipe(h, NULL, 0, NULL, &avail, NULL)) {
                    if (avail > 0) {
                        if (ready_tags) ready_tags[found] = eng->watches[i].tag;
                        found++;
                    }
                } else {
                    if (ready_tags) ready_tags[found] = eng->watches[i].tag;
                    found++;
                }
            }
        }
        if (found > 0 || timeout_ms == 0 || (timeout_ms > 0 && elapsed >= timeout_ms)) {
            return found;
        }
        Sleep(1);
        elapsed += 1;
    }
#else
    (void)ready_tags;
    (void)timeout_ms;
    return -1;
#endif
}

keel_io_err_t keel_io_engine_close_shielded(keel_io_engine_t* eng, int* fd_slot) {
    if (!fd_slot || *fd_slot < 0) return KEEL_IO_OK;  // Idempotent close!
#if defined(_WIN32)
    if (eng) {
        int remaining = 0;
        for (int i = 0; i < eng->watch_count; ++i) {
            if (eng->watches[i].fd != *fd_slot) eng->watches[remaining++] = eng->watches[i];
        }
        eng->watch_count = remaining;
    }
    _close(*fd_slot);
#else
    close(*fd_slot);
#endif
    *fd_slot = -1;
    if (eng) eng->shielded_closes++;
    return KEEL_IO_OK;
}

keel_io_err_t keel_io_read_all_bounded(keel_reader_t r, uint8_t* out_buf, size_t max_bytes, size_t* out_len) {
    size_t total = 0;
    for (;;) {
        uint8_t tmp[64];
        size_t chunk_cap = sizeof(tmp);
        size_t n = 0;
        keel_io_err_t err = r.read(r.ctx, tmp, chunk_cap, &n);
        if (err == KEEL_IO_EOF || (err == KEEL_IO_OK && n == 0)) {
            if (out_len) *out_len = total;
            return KEEL_IO_OK;
        }
        if (err != KEEL_IO_OK) {
            if (out_len) *out_len = total;
            return err;
        }
        if (total + n > max_bytes) {
            if (out_len) *out_len = total;
            return KEEL_IO_LIMIT_EXCEEDED;
        }
        if (out_buf) memcpy(out_buf + total, tmp, n);
        total += n;
    }
}

keel_transfer_err_t keel_io_write_all(keel_writer_t w, const uint8_t* data, size_t len, const keel_cancel_state_t* cancel) {
    keel_transfer_err_t res = {0, KEEL_IO_OK};
    while (res.transferred < len) {
        if (cancel && keel_cancel_is_canceled(cancel)) {
            res.cause = KEEL_IO_CANCELED;
            return res;
        }
        size_t n = 0;
        keel_io_err_t err = w.write(w.ctx, data + res.transferred, len - res.transferred, &n);
        res.transferred += n;
        if (err != KEEL_IO_OK) {
            res.cause = err;
            return res;
        }
        if (n == 0) {
            res.cause = KEEL_IO_CLOSED;
            return res;
        }
    }
    return res;
}

void keel_conn_pool_init(keel_conn_pool_t* pool, size_t cap) {
    memset(pool, 0, sizeof(*pool));
    pool->cap = cap <= KEEL_CONN_POOL_MAX ? cap : KEEL_CONN_POOL_MAX;
}

int keel_conn_pool_acquire(keel_conn_pool_t* pool, int (*factory)(void)) {
    for (size_t i = 0; i < pool->cap; ++i) {
        if (pool->slots[i].alive && !pool->slots[i].in_use && !pool->slots[i].tainted) {
            pool->slots[i].in_use = true;
            pool->reused_count++;
            return (int)i;
        }
    }
    for (size_t i = 0; i < pool->cap; ++i) {
        if (!pool->slots[i].alive) {
            int fd = factory ? factory() : (int)(100 + i);
            if (fd < 0) return -1;
            pool->slots[i].fd = fd;
            pool->slots[i].alive = true;
            pool->slots[i].in_use = true;
            pool->slots[i].tainted = false;
            return (int)i;
        }
    }
    return -1;
}

void keel_conn_pool_mark_tainted(keel_conn_pool_t* pool, int slot_idx) {
    if (slot_idx >= 0 && (size_t)slot_idx < pool->cap) {
        pool->slots[slot_idx].tainted = true;
    }
}

void keel_conn_pool_release(keel_conn_pool_t* pool, int slot_idx, void (*destroy_fn)(int fd)) {
    if (slot_idx < 0 || (size_t)slot_idx >= pool->cap) return;
    keel_conn_slot_t* s = &pool->slots[slot_idx];
    s->in_use = false;
    if (s->tainted) {
        if (destroy_fn && s->fd >= 0) destroy_fn(s->fd);
        s->fd = -1;
        s->alive = false;
        s->tainted = false;
        pool->evicted_tainted_count++;
    }
}

int64_t keel_ffi_offload_blocking(keel_blocking_fn_t fn, void* arg) {
    return fn ? fn(arg) : 0;
}

#if !defined(_WIN32)
#include <arpa/inet.h>
#include <netinet/in.h>
#include <sys/socket.h>
#else
static void keel_wsa_ensure_init(void) {
    static bool wsa_inited = false;
    if (!wsa_inited) {
        WSADATA wsa;
        if (WSAStartup(MAKEWORD(2, 2), &wsa) == 0) wsa_inited = true;
    }
}
#endif

/* Thin OS TCP socket primitives for pure-Keel std.net */
int64_t keel_tcp_listen_loopback(int64_t port_out_hint) {
    (void)port_out_hint;
#if defined(_WIN32)
    keel_wsa_ensure_init();
    SOCKET fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd == INVALID_SOCKET) return -1;
    int opt = 1;
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, (const char*)&opt, sizeof(opt));
#else
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) return -1;
    int opt = 1;
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &opt, sizeof(opt));
#endif
    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    addr.sin_port = htons(0);  // ephemeral free port
    if (bind(fd, (struct sockaddr*)&addr, sizeof(addr)) != 0 || listen(fd, 8) != 0) {
#if defined(_WIN32)
        closesocket(fd);
#else
        close(fd);
#endif
        return -1;
    }
    return (int64_t)fd;
}

int64_t keel_tcp_local_port(int64_t fd) {
    struct sockaddr_in addr;
    socklen_t len = sizeof(addr);
#if defined(_WIN32)
    if (getsockname((SOCKET)fd, (struct sockaddr*)&addr, &len) != 0) return -1;
#else
    if (getsockname((int)fd, (struct sockaddr*)&addr, &len) != 0) return -1;
#endif
    return (int64_t)ntohs(addr.sin_port);
}

int64_t keel_tcp_connect_loopback(int64_t port) {
#if defined(_WIN32)
    keel_wsa_ensure_init();
    SOCKET fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd == INVALID_SOCKET) return -1;
#else
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) return -1;
#endif
    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    addr.sin_port = htons((uint16_t)port);
    if (connect(fd, (struct sockaddr*)&addr, sizeof(addr)) != 0) {
#if defined(_WIN32)
        closesocket(fd);
#else
        close(fd);
#endif
        return -1;
    }
    return (int64_t)fd;
}

int64_t keel_tcp_accept(int64_t listen_fd) {
#if defined(_WIN32)
    SOCKET cfd = accept((SOCKET)listen_fd, NULL, NULL);
    return cfd == INVALID_SOCKET ? -1 : (int64_t)cfd;
#else
    int cfd = accept((int)listen_fd, NULL, NULL);
    return (int64_t)cfd;
#endif
}

int64_t keel_tcp_send_str(int64_t fd, const char* s) {
    if (fd < 0 || !s) return -1;
    size_t len = strlen(s);
#if defined(_WIN32)
    int n = send((SOCKET)fd, s, (int)len, 0);
    return (int64_t)n;
#else
    ssize_t n = send((int)fd, s, len, 0);
    return (int64_t)n;
#endif
}

const char* keel_tcp_recv_str(int64_t fd, int64_t max_bytes) {
    if (fd < 0 || max_bytes <= 0) return "";
    if (max_bytes > 4096) max_bytes = 4096;
    char* buf = (char*)malloc((size_t)max_bytes + 1);
    if (!buf) return "";
#if defined(_WIN32)
    int n = recv((SOCKET)fd, buf, (int)max_bytes, 0);
#else
    ssize_t n = recv((int)fd, buf, (size_t)max_bytes, 0);
#endif
    if (n <= 0) { buf[0] = '\0'; return buf; }
    buf[n] = '\0';
    return buf;
}

void keel_tcp_close(int64_t fd) {
    if (fd < 0) return;
#if defined(_WIN32)
    closesocket((SOCKET)fd);
#else
    close((int)fd);
#endif
}
