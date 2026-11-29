#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif
#include "keel/runtime/rt_internal.h"

#if defined(_MSC_VER)
#include <intrin.h>
#endif
#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>

/* The caller-owned legacy ring retains its manual, FIFO drain semantics.
 * A drain owns its synchronization only while it can have parked tasks. */
typedef struct legacy_drain {
    keel_task_mgr_t* mgr;
    struct legacy_drain* parent;
    keel_os_mutex_t gate;
    keel_os_cond_t changed;
    keel_deadline_queue_t deadlines;
    keel_exec_cache_t fibers;
} legacy_drain_t;

static KEEL_THREAD_LOCAL legacy_drain_t* current_drain;

size_t keel_coro_stack_remaining(void) {
#if defined(_MSC_VER)
    uintptr_t sp = (uintptr_t)_AddressOfReturnAddress();
#else
    uintptr_t sp = (uintptr_t)__builtin_frame_address(0);
#endif
#if defined(_WIN32)
    if (!keel_carrier_on_coro_stack()) return SIZE_MAX;
    MEMORY_BASIC_INFORMATION region;
    if (!VirtualQuery((void*)sp, &region, sizeof(region))) return 0;
    uintptr_t limit = (uintptr_t)region.AllocationBase + KEEL_CORO_GUARD_SIZE;
#else
    uintptr_t limit = keel_coro_current_stack_limit();
    if (!limit) return SIZE_MAX;
#endif
    return sp > limit ? sp - limit : 0;
}

/* The self-hosted parser also runs on native worker threads. Cache the OS
 * thread bound separately from the limit that changes on each fiber switch. */
int64_t keel_execution_stack_remaining(void) {
    size_t fiber = keel_coro_stack_remaining();
    if (fiber != SIZE_MAX) return (int64_t)fiber;
#if defined(_MSC_VER)
    uintptr_t sp = (uintptr_t)_AddressOfReturnAddress();
#else
    uintptr_t sp = (uintptr_t)__builtin_frame_address(0);
#endif
    static KEEL_THREAD_LOCAL uintptr_t native_low;
    if (!native_low) {
#if defined(__APPLE__)
        pthread_t thread = pthread_self();
        native_low = (uintptr_t)pthread_get_stackaddr_np(thread) - pthread_get_stacksize_np(thread);
#elif defined(__linux__)
        pthread_attr_t attrs;
        if (pthread_getattr_np(pthread_self(), &attrs)) return -1;
        void* base = NULL;
        size_t bytes;
        int status = pthread_attr_getstack(&attrs, &base, &bytes);
        pthread_attr_destroy(&attrs);
        if (status) return -1;
        native_low = (uintptr_t)base;
#elif defined(_WIN32)
        MEMORY_BASIC_INFORMATION region;
        if (!VirtualQuery((void*)sp, &region, sizeof(region))) return -1;
        native_low = (uintptr_t)region.AllocationBase;
#else
        return -1;
#endif
    }
    return sp > native_low ? (int64_t)(sp - native_low) : 0;
}

void keel_trap_if_stack_budget_exceeded(const char* symbol) {
    size_t remaining = keel_coro_stack_remaining();
    if (remaining < KEEL_CORO_GUARD_SIZE)
        keel_debug_stack_budget_exceeded(symbol, remaining);
}

static legacy_drain_t* find_drain(const keel_task_mgr_t* mgr) {
    for (legacy_drain_t* drain = current_drain; drain; drain = drain->parent) {
        if (drain->mgr == mgr) return drain;
    }
    return NULL;
}

static void ring_push(keel_task_mgr_t* mgr, keel_coro_t* coro) {
    mgr->queue[mgr->q_tail] = coro;
    mgr->q_tail = (mgr->q_tail + 1) % 256;
    ++mgr->q_count;
}

static keel_coro_t* ring_pop(keel_task_mgr_t* mgr) {
    keel_coro_t* coro = mgr->queue[mgr->q_head];
    mgr->queue[mgr->q_head] = NULL;
    mgr->q_head = (mgr->q_head + 1) % 256;
    --mgr->q_count;
    return coro;
}

static void legacy_ready(void* owner, keel_exec_rec_t* rec) {
    legacy_drain_t* drain = owner;
    keel_os_mutex_lock(&drain->gate);
    ring_push(drain->mgr, keel_exec_legacy_coro(rec));
    keel_os_cond_signal(&drain->changed);
    keel_os_mutex_unlock(&drain->gate);
}

static void legacy_deadline_add(void* owner, keel_wake_target_t* target, uint64_t deadline_ns) {
    legacy_drain_t* drain = owner;
    keel_os_mutex_lock(&drain->gate);
    keel_deadline_insert(&drain->deadlines, target, deadline_ns);
    keel_os_mutex_unlock(&drain->gate);
}

static void legacy_deadline_remove(void* owner, keel_wake_target_t* target) {
    legacy_drain_t* drain = owner;
    keel_os_mutex_lock(&drain->gate);
    keel_deadline_remove(&drain->deadlines, target);
    keel_os_mutex_unlock(&drain->gate);
}

static const keel_exec_scheduler_ops_t legacy_ops = {
    legacy_ready, legacy_deadline_add, legacy_deadline_remove,
};

void keel_coro_yield(void) { keel_carrier_yield(); }

void keel_task_mgr_init(keel_task_mgr_t* mgr, keel_conc_mode_t mode, size_t max_tasks) {
    memset(mgr, 0, sizeof(*mgr));
    mgr->mode = mode;
    mgr->max_tasks = (max_tasks > 0 && max_tasks <= 256) ? max_tasks : 256;
}

keel_spawn_err_t keel_task_mgr_spawn(keel_task_mgr_t* mgr, keel_coro_fn_t fn, void* arg) {
    if (!mgr || mgr->shutting_down) return KEEL_SPAWN_SHUTTING_DOWN;
    if (mgr->active_tasks >= mgr->max_tasks) return KEEL_SPAWN_OVERLOADED;
    if (!mgr->active_tasks && keel_stack_slab_size()) {
        mgr->stack_pool = malloc(sizeof(*mgr->stack_pool));
        if (!mgr->stack_pool) return KEEL_SPAWN_OVERLOADED;
        if (!keel_stack_pool_init(mgr->stack_pool, 0, 0)) {
            free(mgr->stack_pool);
            mgr->stack_pool = NULL;
            return KEEL_SPAWN_OVERLOADED;
        }
    }
    legacy_drain_t* drain = find_drain(mgr);
    keel_exec_rec_t* rec = keel_exec_create(fn, arg, mgr->stack_pool, drain ? &drain->fibers : NULL);
    if (!rec) {
        if (!mgr->active_tasks && mgr->stack_pool) {
            keel_stack_pool_destroy(mgr->stack_pool);
            free(mgr->stack_pool);
            mgr->stack_pool = NULL;
        }
        return KEEL_SPAWN_OVERLOADED;
    }

    if (drain) {
        keel_exec_attach(rec, drain, &legacy_ops);
        keel_os_mutex_lock(&drain->gate);
    }
    ring_push(mgr, keel_exec_legacy_coro(rec));
    ++mgr->active_tasks;
    if (drain) keel_os_mutex_unlock(&drain->gate);
    return KEEL_SPAWN_OK;
}

void keel_task_mgr_run_all(keel_task_mgr_t* mgr) {
    if (!mgr || mgr->active_tasks == 0 || find_drain(mgr)) return;
    legacy_drain_t drain = {.mgr = mgr, .parent = current_drain};
    if (!keel_exec_cache_init(&drain.fibers)) abort();
    if (!keel_os_mutex_init(&drain.gate)) abort();
    if (!keel_os_cond_init(&drain.changed)) abort();
    keel_machine_ctx_t scheduler = {0};
    bool converted;
    if (!keel_stack_enter_thread(&scheduler, &converted)) abort();

    current_drain = &drain;
    for (size_t i = 0; i < mgr->q_count; ++i) {
        keel_coro_t* coro = mgr->queue[(mgr->q_head + i) % 256];
        keel_exec_attach(keel_exec_from_legacy_coro(coro), &drain, &legacy_ops);
    }

    keel_os_mutex_lock(&drain.gate);
    while (mgr->active_tasks) {
        keel_wake_target_t* target = keel_deadline_pop(&drain.deadlines, keel_monotonic_now_ns());
        if (target) {
            keel_os_mutex_unlock(&drain.gate);
            keel_deadline_deliver(target);
            keel_os_mutex_lock(&drain.gate);
        } else if (mgr->q_count) {
            keel_exec_rec_t* rec = keel_exec_from_legacy_coro(ring_pop(mgr));
            keel_os_mutex_unlock(&drain.gate);
            bool done = keel_exec_dispatch(rec, &scheduler);
            if (done) keel_exec_recycle(rec, &drain.fibers);
            keel_os_mutex_lock(&drain.gate);
            if (done) --mgr->active_tasks;
        } else {
            keel_os_cond_wait(&drain.changed, &drain.gate, keel_deadline_next(&drain.deadlines));
        }
    }
    keel_os_mutex_unlock(&drain.gate);
    keel_exec_cache_clear(&drain.fibers);
    keel_exec_cache_destroy(&drain.fibers);
    if (mgr->stack_pool) {
        keel_stack_pool_destroy(mgr->stack_pool);
        free(mgr->stack_pool);
        mgr->stack_pool = NULL;
    }
    current_drain = drain.parent;
    keel_stack_leave_thread(converted);
    keel_os_cond_destroy(&drain.changed);
    keel_os_mutex_destroy(&drain.gate);
}

void keel_task_mgr_shutdown(keel_task_mgr_t* mgr) {
    if (!mgr) return;
    mgr->shutting_down = true;
    keel_task_mgr_run_all(mgr);
}

void keel_chan_i64_init(keel_chan_i64_t* ch, size_t cap) {
    memset(ch, 0, sizeof(*ch));
    ch->cap = cap > 0 ? cap : 1;
    ch->buf = (int64_t*)calloc(ch->cap, sizeof(int64_t));
}

void keel_chan_i64_free(keel_chan_i64_t* ch) {
    free(ch->buf);
    memset(ch, 0, sizeof(*ch));
}

bool keel_chan_i64_try_send(keel_chan_i64_t* ch, int64_t val) {
    if (!ch || ch->count >= ch->cap) return false;
    ch->buf[ch->tail] = val;
    ch->tail = (ch->tail + 1) % ch->cap;
    ++ch->count;
    return true;
}

bool keel_chan_i64_try_recv(keel_chan_i64_t* ch, int64_t* out) {
    if (!ch || ch->count == 0) return false;
    if (out) *out = ch->buf[ch->head];
    ch->head = (ch->head + 1) % ch->cap;
    --ch->count;
    return true;
}

static memory_order keel_to_c11_order(keel_mem_order_t o) {
    switch (o) {
        case KEEL_MEM_RELAXED: return memory_order_relaxed;
        case KEEL_MEM_ACQUIRE: return memory_order_acquire;
        case KEEL_MEM_RELEASE: return memory_order_release;
        case KEEL_MEM_ACQ_REL: return memory_order_acq_rel;
        default: return memory_order_seq_cst;
    }
}

keel_task_stats_t keel_task_mgr_stats(const keel_task_mgr_t* mgr) {
    keel_task_stats_t st = {0, 0, 0, 0};
    if (mgr) {
        legacy_drain_t* drain = find_drain(mgr);
        if (drain) keel_os_mutex_lock(&drain->gate);
        st.active_tasks = mgr->active_tasks;
        st.spawned_total = mgr->q_count + mgr->active_tasks;
        if (drain) keel_os_mutex_unlock(&drain->gate);
    }
    return st;
}

int64_t keel_atomic_i64_load(const keel_atomic_i64_t* a, keel_mem_order_t order) {
    return atomic_load_explicit((const _Atomic int64_t*)&a->value, keel_to_c11_order(order));
}

void keel_atomic_i64_store(keel_atomic_i64_t* a, int64_t val, keel_mem_order_t order) {
    atomic_store_explicit((_Atomic int64_t*)&a->value, val, keel_to_c11_order(order));
}

int64_t keel_atomic_i64_fetch_add(keel_atomic_i64_t* a, int64_t delta, keel_mem_order_t order) {
    return atomic_fetch_add_explicit((_Atomic int64_t*)&a->value, delta, keel_to_c11_order(order));
}

bool keel_atomic_i64_cas(keel_atomic_i64_t* a, int64_t* expected, int64_t desired, keel_mem_order_t order) {
    return atomic_compare_exchange_strong_explicit(
        (_Atomic int64_t*)&a->value, expected, desired,
        keel_to_c11_order(order), memory_order_relaxed);
}
