#include "keel/runtime/rt_core.h"
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_sim.h"
#include "keel/runtime/rt_test.h"

#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define BUDGET_CLOSED (UINT32_C(1) << 31)

/* Keep public struct storage and alignment identical in C and C++. */
static atomic_flag domain_gate = ATOMIC_FLAG_INIT;
static atomic_flag test_alloc_gate = ATOMIC_FLAG_INIT;

static void lock_gate(atomic_flag* gate) {
    while (atomic_flag_test_and_set_explicit(gate, memory_order_acquire)) {}
}

static void unlock_gate(atomic_flag* gate) {
    atomic_flag_clear_explicit(gate, memory_order_release);
}

static void scoped_slot_cleanup(void* ctx, keel_cleanup_reason_t reason) {
    (void)reason;
    keel_scoped_slot_t* slot = ctx;
    if (slot->dispose) slot->dispose(slot);
}

static keel_scoped_slot_t* scoped_slot_find(keel_scoped_slot_id_t id) {
    for (keel_cleanup_node_t* node = keel_cleanup_top(); node; node = node->prev) {
        if (!node->armed || node->fn != scoped_slot_cleanup) continue;
        keel_scoped_slot_t* slot = node->ctx;
        if (slot->id == id) return slot;
    }
    return NULL;
}

void keel_scoped_slot_push(keel_scoped_slot_t* slot, keel_scoped_slot_id_t id,
                           const void* value, void (*dispose)(keel_scoped_slot_t*)) {
    for (keel_cleanup_node_t* node = keel_cleanup_top(); node; node = node->prev) {
        if (node == &slot->cleanup) keel_rt_fatal_trap("scoped slot already active");
    }
    slot->id = id;
    slot->value = value;
    slot->dispose = dispose;
    keel_cleanup_push(&slot->cleanup, KEEL_CLEANUP_KIND_EVIDENCE, scoped_slot_cleanup, slot);
}

void keel_scoped_slot_pop(keel_scoped_slot_t* slot) {
    if (scoped_slot_find(slot->id) != slot) keel_rt_fatal_trap("scoped slot pop out of order");
    keel_cleanup_remove(&slot->cleanup);
    scoped_slot_cleanup(slot, KEEL_CLEANUP_NORMAL);
}

const void* keel_scoped_slot_current(keel_scoped_slot_id_t id) {
    keel_scoped_slot_t* slot = scoped_slot_find(id);
    return slot ? slot->value : NULL;
}

keel_attenuation_cap_t keel_cap_intersect(keel_attenuation_cap_t captured, keel_attenuation_cap_t caller) {
    return (keel_attenuation_cap_t){captured.mask & caller.mask};
}

keel_attenuation_cap_t keel_cap_current(void) {
    const keel_domain_t* domain = keel_current_frame()->domain;
    keel_attenuation_cap_t ceiling = domain ? domain->capability_ceiling
                                           : (keel_attenuation_cap_t){UINT64_MAX};
    const keel_attenuation_cap_t* scoped = keel_scoped_slot_current(KEEL_SCOPED_SLOT_CAPABILITY);
    if (scoped) ceiling = keel_cap_intersect(*scoped, ceiling);
    if (keel_scoped_slot_current(KEEL_SCOPED_SLOT_NET_EGRESS)) {
        ceiling.mask &= ~(uint64_t)KEEL_CAP_UNRESTRICTED_EGRESS;
    }
    return ceiling;
}

keel_attenuation_cap_t keel_cap_snapshot(void) {
    keel_attenuation_cap_t cap = keel_cap_current();
    if (keel_scoped_slot_current(KEEL_SCOPED_SLOT_NET_EGRESS)) {
        cap.mask &= ~(uint64_t)KEEL_CAP_NET_EGRESS;
    }
    return cap;
}

static void cap_scope_push(keel_cap_scope_t* scope, keel_attenuation_cap_t cap,
                           void (*dispose)(keel_scoped_slot_t*)) {
    scope->previous = keel_cap_current();
    scope->effective = keel_cap_intersect(cap, scope->previous);
    keel_scoped_slot_push(&scope->slot, KEEL_SCOPED_SLOT_CAPABILITY, &scope->effective, dispose);
}

void keel_cap_scope_push(keel_cap_scope_t* scope, keel_attenuation_cap_t captured) {
    cap_scope_push(scope, captured, NULL);
}

void keel_cap_scope_pop(keel_cap_scope_t* scope) {
    keel_scoped_slot_pop(&scope->slot);
}

static void cap_scope_free(keel_scoped_slot_t* slot) { free(slot); }

keel_attenuation_cap_t keel_cap_push_attenuated(keel_attenuation_cap_t cap) {
    keel_cap_scope_t* scope = malloc(sizeof(*scope));
    if (!scope) keel_rt_fatal_trap("capability scope allocation failed");
    cap_scope_push(scope, cap, cap_scope_free);
    return scope->previous;
}

void keel_cap_pop(keel_attenuation_cap_t prev) {
    keel_scoped_slot_t* slot = scoped_slot_find(KEEL_SCOPED_SLOT_CAPABILITY);
    if (!slot || slot->dispose != cap_scope_free || ((keel_cap_scope_t*)slot)->previous.mask != prev.mask) {
        keel_rt_fatal_trap("capability pop does not match active scope");
    }
    keel_scoped_slot_pop(slot);
}

bool keel_cap_require(uint64_t bit) {
    return (keel_cap_current().mask & bit) == bit;
}

void keel_budget_ledger_init(keel_budget_ledger_t* ledger, keel_budget_ledger_t* parent, int64_t limit) {
    ledger->parent = parent;
    atomic_init(&ledger->used, 0);
    atomic_init(&ledger->direct_used, 0);
    ledger->limit = limit > 0 ? limit : 0;
}

static bool budget_reserve(keel_budget_ledger_t* ledger, int64_t bytes) {
    int64_t used = atomic_load_explicit(&ledger->used, memory_order_relaxed);
    do {
        if (bytes > ledger->limit - used) return false;
    } while (!atomic_compare_exchange_weak_explicit(&ledger->used, &used, used + bytes,
                                                     memory_order_relaxed, memory_order_relaxed));
    return true;
}

static void budget_unreserve(keel_budget_ledger_t* first, const keel_budget_ledger_t* end, int64_t bytes) {
    for (; first != end; first = first->parent) {
        atomic_fetch_sub_explicit(&first->used, bytes, memory_order_relaxed);
    }
}

bool keel_budget_ledger_try_charge(keel_budget_ledger_t* ledger, int64_t bytes) {
    if (!ledger || bytes < 0) return false;
    for (keel_budget_ledger_t* entry = ledger; entry; entry = entry->parent) {
        if (!budget_reserve(entry, bytes)) {
            budget_unreserve(ledger, entry, bytes);
            return false;
        }
    }
    /* Only completed reservations can be released at this ledger. */
    atomic_fetch_add_explicit(&ledger->direct_used, bytes, memory_order_release);
    return true;
}

bool keel_budget_ledger_release(keel_budget_ledger_t* ledger, int64_t bytes) {
    if (!ledger || bytes < 0) return false;
    int64_t used = atomic_load_explicit(&ledger->direct_used, memory_order_relaxed);
    do {
        if (bytes > used) return false;
    } while (!atomic_compare_exchange_weak_explicit(&ledger->direct_used, &used, used - bytes,
                                                     memory_order_acquire, memory_order_relaxed));
    budget_unreserve(ledger, NULL, bytes);
    return true;
}

int64_t keel_budget_ledger_used(const keel_budget_ledger_t* ledger) {
    return ledger ? atomic_load_explicit(&ledger->used, memory_order_relaxed) : 0;
}

int64_t keel_budget_ledger_remaining(const keel_budget_ledger_t* ledger) {
    if (!ledger) return 0;
    int64_t remaining = INT64_MAX;
    for (; ledger; ledger = ledger->parent) {
        int64_t available = ledger->limit - keel_budget_ledger_used(ledger);
        if (available < remaining) remaining = available;
    }
    return remaining;
}

void keel_domain_boot(keel_domain_t* dom, uint64_t domain_id, int64_t budget_bytes, uint64_t rng_seed) {
    keel_domain_boot_with_cap(dom, domain_id, budget_bytes, rng_seed,
                              (keel_attenuation_cap_t){UINT64_MAX});
}

void keel_domain_boot_with_cap(keel_domain_t* dom, uint64_t domain_id, int64_t budget_bytes,
                               uint64_t rng_seed, keel_attenuation_cap_t ceiling) {
    memset(dom, 0, sizeof(*dom));
    dom->capability_ceiling = ceiling;
    dom->domain_id = domain_id;
    dom->rng_seed = rng_seed ? rng_seed : 0x517CC1B727220A95ULL;
    dom->root_budget_bytes = budget_bytes;
    keel_budget_ledger_init(&dom->budget_ledger, NULL, budget_bytes > 0 ? budget_bytes : INT64_MAX);
    dom->accepting_tasks = true;
}

bool keel_domain_accepts_tasks(const keel_domain_t* dom) {
    if (!dom) return false;
    lock_gate(&domain_gate);
    bool accepting = dom->accepting_tasks;
    unlock_gate(&domain_gate);
    return accepting;
}

int64_t keel_domain_budget_used(const keel_domain_t* dom) {
    if (!dom) return 0;
    lock_gate(&domain_gate);
    int64_t used = dom->budget_users ? 0 : keel_budget_ledger_used(&dom->budget_ledger);
    unlock_gate(&domain_gate);
    return used;
}

bool keel_domain_on_shutdown(keel_domain_t* dom, keel_shutdown_phase_t phase,
                             keel_shutdown_fn fn, void* ctx) {
    if (!dom || !fn || phase < KEEL_SHUTDOWN_CLOSE_ADMISSION ||
        phase > KEEL_SHUTDOWN_DESTROY_ROOT_MEM) return false;
    lock_gate(&domain_gate);
    bool added = dom->accepting_tasks &&
                 dom->shutdown_hook_count < KEEL_DOMAIN_MAX_SHUTDOWN_HOOKS;
    if (added) {
        size_t i = dom->shutdown_hook_count++;
        dom->shutdown_hooks[i].phase = phase;
        dom->shutdown_hooks[i].fn = fn;
        dom->shutdown_hooks[i].ctx = ctx;
    }
    unlock_gate(&domain_gate);
    return added;
}

void keel_domain_shutdown(keel_domain_t* dom) {
    if (!dom) return;
    lock_gate(&domain_gate);
    bool first = dom->accepting_tasks;
    dom->accepting_tasks = false;
    unlock_gate(&domain_gate);
    if (!first) return;

    for (keel_shutdown_phase_t phase = KEEL_SHUTDOWN_CLOSE_ADMISSION;
         phase <= KEEL_SHUTDOWN_DESTROY_ROOT_MEM; ++phase) {
        for (size_t i = 0; i < dom->shutdown_hook_count; ++i) {
            if (dom->shutdown_hooks[i].phase == phase) {
                dom->shutdown_hooks[i].fn(dom, phase, dom->shutdown_hooks[i].ctx);
            }
        }
        if (phase == KEEL_SHUTDOWN_DESTROY_ROOT_MEM) {
            lock_gate(&domain_gate);
            dom->budget_users = BUDGET_CLOSED;
            dom->used_budget_bytes = 0;
            unlock_gate(&domain_gate);
        }
        dom->shutdown_phases[dom->shutdown_count++] = phase;
    }
}

void keel_task_scope_init(keel_task_scope_t* scope, keel_domain_t* dom,
                          int64_t parent_deadline_ns, int64_t timeout_ns, int64_t budget_limit) {
    memset(scope, 0, sizeof(*scope));
    scope->domain = dom;
    scope->budget_limit = budget_limit;
    keel_budget_ledger_init(&scope->budget_ledger, dom ? &dom->budget_ledger : NULL,
                            budget_limit > 0 ? budget_limit : INT64_MAX);
    if (timeout_ns > 0) {
        uint64_t now = keel_monotonic_now_ns();
        int64_t cand = now > (uint64_t)(INT64_MAX - timeout_ns)
            ? INT64_MAX : (int64_t)now + timeout_ns;
        scope->deadline_ns = (parent_deadline_ns > 0 && parent_deadline_ns < cand) ? parent_deadline_ns : cand;
    } else {
        scope->deadline_ns = parent_deadline_ns;
    }
}

static bool task_budget_adjust(keel_task_scope_t* scope, int64_t bytes, bool release) {
    keel_domain_t* dom = scope->domain;
    lock_gate(&domain_gate);
    bool adjusted = (!dom || !dom->budget_users) &&
        (release ? keel_budget_ledger_release(&scope->budget_ledger, bytes)
                 : keel_budget_ledger_try_charge(&scope->budget_ledger, bytes));
    if (adjusted) {
        scope->budget_used = keel_budget_ledger_used(&scope->budget_ledger);
        if (dom) dom->used_budget_bytes = keel_budget_ledger_used(&dom->budget_ledger);
    }
    unlock_gate(&domain_gate);
    return adjusted;
}

bool keel_task_budget_charge(keel_task_scope_t* scope, int64_t bytes) {
    return !scope || bytes <= 0 || task_budget_adjust(scope, bytes, false);
}

bool keel_task_budget_release(keel_task_scope_t* scope, int64_t bytes) {
    return !scope || bytes <= 0 || task_budget_adjust(scope, bytes, true);
}

enum { FATAL_EMPTY, FATAL_READY, FATAL_EMITTED };
_Static_assert(ATOMIC_INT_LOCK_FREE == 2, "fatal packet requires lock-free publication");
static _Atomic unsigned int fatal_state;
static _Atomic(keel_os_thread_id_t) fatal_owner;
static keel_fatal_packet_t fatal_packet;

static void fatal_copy(char* dst, size_t capacity, const char* src) {
    size_t i = 0;
    if (src) {
        while (i + 1 < capacity && src[i]) {
            dst[i] = src[i];
            ++i;
        }
    }
    dst[i] = '\0';
}

static bool record_fatal(const char* kind, const char* message, const keel_trap_info_t* info,
                         uint64_t domain_id, uint64_t task_id) {
    keel_os_thread_id_t tid = keel_os_thread_id();
    keel_os_thread_id_t expected = 0;
    if (!atomic_compare_exchange_strong_explicit(&fatal_owner, &expected, tid,
                                                  memory_order_relaxed, memory_order_relaxed)) return false;
    fatal_copy(fatal_packet.kind, sizeof(fatal_packet.kind), kind);
    fatal_copy(fatal_packet.message, sizeof(fatal_packet.message), message);
    fatal_packet.domain_id = domain_id;
    _Static_assert(sizeof(tid) <= sizeof(fatal_packet.thread_id), "unsupported OS thread ID width");
    memcpy(&fatal_packet.thread_id, &tid, sizeof(tid));
    fatal_packet.task_id = task_id;
    fatal_packet.timestamp_ns = keel_monotonic_now_ns();
    if (info) {
        fatal_packet.trap_kind = info->kind;
        uint32_t capacity = sizeof(fatal_packet.pcs) / sizeof(fatal_packet.pcs[0]);
        fatal_packet.pc_count = info->pc_count < capacity ? info->pc_count : capacity;
        memcpy(fatal_packet.pcs, info->pcs, fatal_packet.pc_count * sizeof(info->pcs[0]));
        fatal_packet.holding_shared_lock = info->holding_shared_lock;
    }
    atomic_store_explicit(&fatal_state, FATAL_READY, memory_order_release);
    return true;
}

bool keel_rt_record_fatal_packet(const char* kind, const char* message,
                                 uint64_t domain_id, uint64_t task_id) {
    return record_fatal(kind, message, NULL, domain_id, task_id);
}

bool keel_rt_record_fatal_trap(const char* kind, const keel_trap_info_t* info,
                              uint64_t domain_id, uint64_t task_id) {
    return record_fatal(kind, info->message, info, domain_id, task_id);
}

const keel_fatal_packet_t* keel_rt_get_fatal_packet(void) {
    return atomic_load_explicit(&fatal_state, memory_order_acquire) >= FATAL_READY
        ? &fatal_packet : NULL;
}

void keel_rt_mark_fatal_emitted(void) {
    if (atomic_load_explicit(&fatal_owner, memory_order_relaxed) == keel_os_thread_id() &&
        atomic_load_explicit(&fatal_state, memory_order_relaxed) == FATAL_READY) {
        atomic_store_explicit(&fatal_state, FATAL_EMITTED, memory_order_release);
    }
}

bool keel_rt_wait_fatal_emitted(void) {
    keel_os_thread_id_t owner = atomic_load_explicit(&fatal_owner, memory_order_relaxed);
    if (!owner || owner == keel_os_thread_id()) return false;
    uint64_t start = keel_monotonic_now_ns();
    while (atomic_load_explicit(&fatal_state, memory_order_acquire) != FATAL_EMITTED) {
        if (keel_monotonic_now_ns() - start >= UINT64_C(500000000)) return false;
#if defined(_WIN32)
        Sleep(1);
#else
        nanosleep(&(struct timespec){.tv_nsec = 1000000}, NULL);
#endif
    }
    return true;
}

void keel_rt_reset_fatal_packet_for_test(void) {
    memset(&fatal_packet, 0, sizeof(fatal_packet));
    atomic_store_explicit(&fatal_state, FATAL_EMPTY, memory_order_relaxed);
    atomic_store_explicit(&fatal_owner, 0, memory_order_relaxed);
}

void keel_rt_enter_shared_write_lock(void) {
    ++keel_current_frame()->shared_write_lock_depth;
}

void keel_rt_exit_shared_write_lock(void) {
    keel_context_frame_t* frame = keel_current_frame();
    if (frame->shared_write_lock_depth > 0) --frame->shared_write_lock_depth;
}

keel_trap_action_t keel_rt_evaluate_trap(const char* kind, const char* msg) {
    (void)kind;
    (void)msg;
    if (keel_current_frame()->shared_write_lock_depth > 0) {
        return KEEL_TRAP_POISON_AND_ABORT;
    }
    return KEEL_TRAP_ISOLATE_TASK;
}

void keel_manual_clock_init(keel_manual_clock_t* clk, int64_t start_ns) {
    memset(clk, 0, sizeof(*clk));
    clk->now_ns = start_ns;
    clk->next_timer_id = 1;
}

int64_t keel_manual_clock_now(const keel_manual_clock_t* clk) {
    return clk ? clk->now_ns : 0;
}

static int64_t time_add_delay(int64_t now, int64_t delay) {
    if (delay <= 0) return now;
    return now > INT64_MAX - delay ? INT64_MAX : now + delay;
}

uint64_t keel_manual_clock_schedule_timer(keel_manual_clock_t* clk, int64_t delay_ns,
                                          void (*cb)(void*), void* ctx) {
    if (!clk || !clk->next_timer_id || clk->timer_count == sizeof(clk->timers) / sizeof(clk->timers[0])) {
        return 0;
    }
    int64_t fire_at = time_add_delay(clk->now_ns, delay_ns);
    size_t pos = clk->timer_count++;
    while (pos > 0 && clk->timers[pos - 1].fire_at_ns > fire_at) {
        clk->timers[pos] = clk->timers[pos - 1];
        --pos;
    }
    uint64_t id = clk->next_timer_id++;
    clk->timers[pos] = (keel_timer_entry_t){fire_at, cb, ctx, false, id};
    return id;
}

bool keel_manual_clock_schedule(keel_manual_clock_t* clk, int64_t delay_ns, void (*cb)(void*), void* ctx) {
    return keel_manual_clock_schedule_timer(clk, delay_ns, cb, ctx) != 0;
}

static void clock_remove_timer(keel_manual_clock_t* clk, size_t index) {
    --clk->timer_count;
    memmove(&clk->timers[index], &clk->timers[index + 1],
            (clk->timer_count - index) * sizeof(clk->timers[0]));
}

bool keel_manual_clock_cancel(keel_manual_clock_t* clk, uint64_t timer_id) {
    if (!clk || !timer_id) return false;
    for (size_t i = 0; i < clk->timer_count; ++i) {
        if (clk->timers[i].id == timer_id) {
            clock_remove_timer(clk, i);
            return true;
        }
    }
    return false;
}

size_t keel_manual_clock_advance(keel_manual_clock_t* clk, int64_t delta_ns) {
    if (!clk || delta_ns < 0 || clk->advancing) return 0;
    int64_t until = time_add_delay(clk->now_ns, delta_ns);
    clk->advancing = true;
    size_t fired = 0;
    while (clk->timer_count && clk->timers[0].fire_at_ns <= until) {
        keel_timer_entry_t timer = clk->timers[0];
        clock_remove_timer(clk, 0);
        clk->now_ns = timer.fire_at_ns;
        if (timer.cb) timer.cb(timer.ctx);
        ++fired;
    }
    clk->now_ns = until;
    clk->advancing = false;
    return fired;
}

void keel_test_domain_init(keel_test_domain_t* td, uint64_t seed) {
    memset(td, 0, sizeof(*td));
    td->seed = seed;
    td->rng_state = seed ? seed : 0x9e3779b97f4a7c15ULL;
    keel_manual_clock_init(&td->clock, 0);
    keel_domain_boot(&td->domain, seed ? seed : 1, 0, seed);
}

uint64_t keel_test_domain_rng_next(keel_test_domain_t* td) {
    uint64_t x = td->rng_state;
    x ^= x >> 12;
    x ^= x << 25;
    x ^= x >> 27;
    td->rng_state = x;
    return x * 0x2545f4914f6cdd1dULL;
}

static void test_domain_adjust_allocations(keel_test_domain_t* td, int count_delta,
                                           size_t old_size, size_t new_size) {
    lock_gate(&test_alloc_gate);
    if (count_delta > 0) ++td->live_allocations;
    if (count_delta < 0) --td->live_allocations;
    td->allocated_bytes = td->allocated_bytes - old_size + new_size;
    unlock_gate(&test_alloc_gate);
}

static void* test_domain_alloc(void* ctx, keel_layout_t layout, keel_alloc_err_t* err) {
    keel_test_domain_t* td = ctx;
    keel_allocator_t inner = keel_system_allocator();
    void* ptr = inner.alloc(inner.ctx, layout, err);
    if (ptr) test_domain_adjust_allocations(td, 1, 0, layout.size);
    return ptr;
}

static bool test_domain_try_resize(void* ctx, void* ptr, size_t old_size, size_t align, size_t new_size) {
    keel_allocator_t inner = keel_system_allocator();
    if (!inner.try_resize(inner.ctx, ptr, old_size, align, new_size)) return false;
    test_domain_adjust_allocations(ctx, 0, old_size, new_size);
    return true;
}

static void test_domain_free(void* ctx, void* ptr, size_t size, size_t align) {
    if (!ptr) return;
    keel_test_domain_t* td = ctx;
    keel_allocator_t inner = keel_system_allocator();
    inner.free(inner.ctx, ptr, size, align);
    test_domain_adjust_allocations(td, -1, size, 0);
}

static void* test_domain_realloc(void* ctx, void* ptr, size_t old_size, size_t align,
                                 size_t new_size, keel_alloc_err_t* err) {
    if (!new_size) {
        test_domain_free(ctx, ptr, old_size, align);
        if (err) *err = KEEL_ALLOC_OK;
        return NULL;
    }
    if (!ptr) return test_domain_alloc(ctx, (keel_layout_t){new_size, align}, err);
    keel_allocator_t inner = keel_system_allocator();
    void* replacement = inner.realloc(inner.ctx, ptr, old_size, align, new_size, err);
    if (replacement) test_domain_adjust_allocations(ctx, 0, old_size, new_size);
    return replacement;
}

keel_allocator_t keel_test_domain_allocator(keel_test_domain_t* td) {
    return (keel_allocator_t){td, test_domain_alloc, test_domain_try_resize,
                              test_domain_realloc, test_domain_free};
}

void keel_test_domain_watch_scheduler(keel_test_domain_t* td, keel_ws_sched_t* scheduler) {
    td->scheduler = scheduler;
}

bool keel_test_domain_audit(const keel_test_domain_t* td, char* err_buf, size_t err_cap) {
    if (err_buf && err_cap) err_buf[0] = '\0';
    if (!td) return true;
    lock_gate(&test_alloc_gate);
    size_t allocations = td->live_allocations;
    size_t bytes = td->allocated_bytes;
    unlock_gate(&test_alloc_gate);
    int64_t budget = keel_domain_budget_used(&td->domain);
    size_t tasks = td->scheduler ? keel_ws_sched_stats(td->scheduler).active_tasks : 0;
    size_t stacks = td->scheduler ? keel_ws_sched_stack_stats(td->scheduler).live_stacks : 0;
    if (!td->live_objects && !td->open_handles && !td->active_tasks && !allocations &&
        !bytes && !budget && !tasks && !stacks && !td->clock.timer_count) return true;
    if (err_buf && err_cap) {
        snprintf(err_buf, err_cap,
                 "TestDomain resource leak: live_objects=%lld open_handles=%lld active_tasks=%lld "
                 "scheduled_tasks=%zu live_stacks=%zu live_allocations=%zu allocated_bytes=%zu "
                 "budget_bytes=%lld pending_timers=%zu",
                 (long long)td->live_objects, (long long)td->open_handles, (long long)td->active_tasks,
                 tasks, stacks, allocations, bytes, (long long)budget, td->clock.timer_count);
    }
    return false;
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

enum sim_trace_kind {
    SIM_TRACE_INIT = 1, SIM_TRACE_SPAWN, SIM_TRACE_PARTITION, SIM_TRACE_DROP_RATE,
    SIM_TRACE_SEND, SIM_TRACE_DELIVER, SIM_TRACE_DROP, SIM_TRACE_CRASH, SIM_TRACE_REBOOT,
    SIM_TRACE_STORAGE_CREATE, SIM_TRACE_STORAGE_WRITE, SIM_TRACE_STORAGE_FILE_SYNC,
    SIM_TRACE_STORAGE_DIR_SYNC, SIM_TRACE_STORAGE_CRASH,
};

#define SIM_HASH_OFFSET UINT64_C(14695981039346656037)
#define SIM_HASH_PRIME UINT64_C(1099511628211)

static void sim_hash_bytes(uint64_t* hash, const uint8_t* bytes, size_t count) {
    for (size_t i = 0; i < count; ++i) *hash = (*hash ^ bytes[i]) * SIM_HASH_PRIME;
}

static void sim_hash_u64(uint64_t* hash, uint64_t value) {
    /* A canonical byte order keeps the trace independent of ABI and padding. */
    for (unsigned i = 0; i < 8; ++i) {
        *hash = (*hash ^ (value & UINT64_C(255))) * SIM_HASH_PRIME;
        value >>= 8;
    }
}

static void sim_trace(keel_sim_universe_t* u, enum sim_trace_kind kind,
                      uint64_t first, uint64_t second, uint64_t third) {
    sim_hash_u64(&u->trace_hash, kind);
    sim_hash_u64(&u->trace_hash, (uint64_t)u->now_ns);
    sim_hash_u64(&u->trace_hash, first);
    sim_hash_u64(&u->trace_hash, second);
    sim_hash_u64(&u->trace_hash, third);
}

void keel_sim_storage_init(keel_sim_storage_t* st) {
    memset(st, 0, sizeof(*st));
    st->trace_hash = SIM_HASH_OFFSET;
}

int keel_sim_storage_create(keel_sim_storage_t* st, const char* name) {
    if (!st || !name || st->file_count >= KEEL_SIM_MAX_FILES) return -1;
    int fd = (int)st->file_count++;
    keel_sim_file_t* f = &st->files[fd];
    memset(f, 0, sizeof(*f));
    strncpy(f->name, name, sizeof(f->name) - 1);
    f->exists_pending = true;
    f->exists_durable = false;  // Not durable until fsync_dir!
    sim_hash_u64(&st->trace_hash, SIM_TRACE_STORAGE_CREATE);
    sim_hash_u64(&st->trace_hash, (uint64_t)fd);
    sim_hash_bytes(&st->trace_hash, (const uint8_t*)f->name, sizeof(f->name));
    return fd;
}

bool keel_sim_storage_write_page(keel_sim_storage_t* st, int fd, size_t page_idx, const uint8_t* data_4k) {
    if (!st || fd < 0 || (size_t)fd >= st->file_count || page_idx >= KEEL_SIM_MAX_PAGES || !data_4k) return false;
    keel_sim_file_t* f = &st->files[fd];
    if (!f->exists_pending && !f->exists_durable) return false;
    memcpy(f->dirty_pages[page_idx], data_4k, KEEL_SIM_PAGE_SIZE);
    f->page_dirty[page_idx] = true;
    sim_hash_u64(&st->trace_hash, SIM_TRACE_STORAGE_WRITE);
    sim_hash_u64(&st->trace_hash, (uint64_t)fd);
    sim_hash_u64(&st->trace_hash, page_idx);
    sim_hash_bytes(&st->trace_hash, data_4k, KEEL_SIM_PAGE_SIZE);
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
    if (!f->exists_pending && !f->exists_durable) return;
    sim_hash_u64(&st->trace_hash, SIM_TRACE_STORAGE_FILE_SYNC);
    sim_hash_u64(&st->trace_hash, (uint64_t)fd);
    for (size_t p = 0; p < KEEL_SIM_MAX_PAGES; ++p) {
        if (f->page_dirty[p]) {
            memcpy(f->durable_pages[p], f->dirty_pages[p], KEEL_SIM_PAGE_SIZE);
            f->page_dirty[p] = false;
        }
    }
}

void keel_sim_storage_fsync_dir(keel_sim_storage_t* st) {
    if (!st) return;
    sim_hash_u64(&st->trace_hash, SIM_TRACE_STORAGE_DIR_SYNC);
    for (size_t i = 0; i < st->file_count; ++i) {
        if (st->files[i].exists_pending) st->files[i].exists_durable = true;
    }
}

void keel_sim_storage_crash_and_reboot(keel_sim_storage_t* st) {
    if (!st) return;
    sim_hash_u64(&st->trace_hash, SIM_TRACE_STORAGE_CRASH);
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
    u->trace_hash = SIM_HASH_OFFSET;
    sim_trace(u, SIM_TRACE_INIT, seed, (uint64_t)max_drift_ns, 0);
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
    n->incarnation = 1;
    proxy.node_id = nid;
    proxy.domain_id = n->domain_id;
    sim_trace(u, SIM_TRACE_SPAWN, nid, n->domain_id, (uint64_t)n->clock_drift_ns);
    return proxy;
}

int64_t keel_sim_node_clock_ns(const keel_sim_universe_t* u, uint32_t node_id) {
    if (!u || node_id >= u->node_count) return 0;
    return time_add_delay(u->now_ns, u->nodes[node_id].clock_drift_ns);
}

void keel_sim_net_partition(keel_sim_universe_t* u, uint32_t src, uint32_t dst, bool blocked) {
    if (!u || src >= KEEL_SIM_MAX_NODES || dst >= KEEL_SIM_MAX_NODES) return;
    u->partitioned[src][dst] = blocked;
    sim_trace(u, SIM_TRACE_PARTITION, src, dst, blocked);
}

#define SIM_DROP_SCALE UINT32_C(1000000)

bool keel_sim_net_set_drop_rate(keel_sim_universe_t* u, uint32_t src, uint32_t dst, uint32_t drop_ppm) {
    if (!u || src >= KEEL_SIM_MAX_NODES || dst >= KEEL_SIM_MAX_NODES || drop_ppm > SIM_DROP_SCALE) return false;
    u->drop_ppm[src][dst] = drop_ppm;
    sim_trace(u, SIM_TRACE_DROP_RATE, src, dst, drop_ppm);
    return true;
}

bool keel_sim_net_send(keel_sim_universe_t* u, uint32_t src, uint32_t dst,
                       int64_t base_latency_ns, int64_t jitter_ns,
                       int64_t payload, keel_sim_deliver_fn cb, void* ctx) {
    if (!u || src >= u->node_count || dst >= u->node_count ||
        u->event_count >= KEEL_SIM_MAX_EVENTS) return false;
    int64_t jitter = jitter_ns > 0 ? (int64_t)(keel_sim_rng_next(u) % (uint64_t)jitter_ns) : 0;
    int64_t deliver_at = time_add_delay(time_add_delay(u->now_ns, base_latency_ns), jitter);
    size_t pos = u->event_count++;
    while (pos > 0 && u->events[pos - 1].deliver_at_ns > deliver_at) {
        u->events[pos] = u->events[pos - 1];
        --pos;
    }
    const keel_sim_node_t* from = &u->nodes[src];
    const keel_sim_node_t* to = &u->nodes[dst];
    u->events[pos] = (keel_sim_event_t){deliver_at, src, dst, payload, cb, ctx, true,
                                       from->incarnation, to->incarnation, !from->crashed && !to->crashed};
    sim_trace(u, SIM_TRACE_SEND, src, dst, (uint64_t)payload);
    sim_hash_u64(&u->trace_hash, (uint64_t)deliver_at);
    return true;
}

void keel_sim_crash_node(keel_sim_universe_t* u, uint32_t node_id) {
    if (!u || node_id >= u->node_count || u->nodes[node_id].crashed) return;
    keel_sim_node_t* node = &u->nodes[node_id];
    node->crashed = true;
    ++node->incarnation;
    if (node->storage) {
        keel_sim_storage_crash_and_reboot(node->storage);
    }
    sim_trace(u, SIM_TRACE_CRASH, node_id, node->incarnation,
              node->storage ? node->storage->trace_hash : 0);
}

bool keel_sim_reboot_node(keel_sim_universe_t* u, uint32_t node_id) {
    if (!u || node_id >= u->node_count || !u->nodes[node_id].crashed) return false;
    keel_sim_node_t* node = &u->nodes[node_id];
    node->crashed = false;
    sim_trace(u, SIM_TRACE_REBOOT, node_id, node->incarnation,
              node->storage ? node->storage->trace_hash : 0);
    return true;
}

typedef enum { SIM_DROP_NONE, SIM_DROP_NODE, SIM_DROP_PARTITION, SIM_DROP_SEEDED } sim_drop_reason_t;

static sim_drop_reason_t sim_drop_reason(keel_sim_universe_t* u, const keel_sim_event_t* ev) {
    const keel_sim_node_t* src = &u->nodes[ev->src_node];
    const keel_sim_node_t* dst = &u->nodes[ev->dst_node];
    if (!ev->endpoints_online || src->crashed || dst->crashed ||
        src->incarnation != ev->src_incarnation || dst->incarnation != ev->dst_incarnation) {
        return SIM_DROP_NODE;
    }
    if (u->partitioned[ev->src_node][ev->dst_node]) return SIM_DROP_PARTITION;
    uint32_t rate = u->drop_ppm[ev->src_node][ev->dst_node];
    if (rate && keel_sim_rng_next(u) % SIM_DROP_SCALE < rate) return SIM_DROP_SEEDED;
    return SIM_DROP_NONE;
}

size_t keel_sim_run_until_idle(keel_sim_universe_t* u) {
    if (!u || u->running) return 0;
    u->running = true;
    size_t processed = 0;
    while (u->event_count) {
        keel_sim_event_t ev = u->events[0];
        --u->event_count;
        memmove(u->events, u->events + 1, u->event_count * sizeof(u->events[0]));
        u->now_ns = ev.deliver_at_ns;
        sim_drop_reason_t reason = sim_drop_reason(u, &ev);
        if (reason != SIM_DROP_NONE) {
            sim_trace(u, SIM_TRACE_DROP, ev.src_node, ev.dst_node, (uint64_t)ev.payload);
            sim_hash_u64(&u->trace_hash, reason);
            u->dropped_count++;
            continue;
        }
        sim_trace(u, SIM_TRACE_DELIVER, ev.src_node, ev.dst_node, (uint64_t)ev.payload);
        u->delivered_count++;
        processed++;
        if (ev.cb) ev.cb(ev.dst_node, ev.src_node, ev.payload, ev.ctx);
    }
    u->running = false;
    return processed;
}

uint64_t keel_sim_trace_hash(const keel_sim_universe_t* u) {
    if (!u) return 0;
    uint64_t hash = u->trace_hash;
    for (size_t i = 0; i < u->node_count; ++i) {
        const keel_sim_storage_t* storage = u->nodes[i].storage;
        sim_hash_u64(&hash, i);
        sim_hash_u64(&hash, storage ? storage->trace_hash : 0);
    }
    return hash;
}
