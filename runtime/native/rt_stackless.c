#include "../obs/carrier_heartbeat.h"
#if !defined(KEEL_WASM_MINIMAL)
#include "keel/runtime/rt_perf_counters.h"
#endif
#define KEEL_RT_WASM_INTERNAL
#include "rt_stackless_internal.h"
#include "keel/runtime/rt_wasm.h"

#if !defined(__wasm__)
#include "rt_causal_internal.h"
#include "rt_sched_sync_internal.h"
#include "rt_task_local_internal.h"
#include "../obs/task_envelope.h"
#include "keel/runtime/rt_keel_abi.h"
#include "keel/runtime/rt_io.h"
#include "keel/runtime/rt_sync.h"

#include <stdlib.h>
#include <string.h>

#define KEEL_SL_READY 0
#define KEEL_SL_RUNNING 1
#define KEEL_SL_PARKED 2

typedef struct keel_sl_task keel_sl_task_t;
typedef struct sl_wait_target sl_wait_target_t;

struct sl_wait_target {
    keel_sl_task_t* task;
};

struct keel_sl_sched {
    keel_os_mutex_t lock;
    keel_os_cond_t cond;
    keel_sl_task_t* ready_head;
    keel_sl_task_t* ready_tail;
    keel_sl_task_t* wait_head;
    keel_sl_task_t* wait_tail;
    keel_sl_task_t** timers;
    size_t timer_len;
    size_t timer_cap;
    size_t active;
    size_t spawned;
    size_t completed;
    size_t max_tasks;
    size_t worker_count;
    bool local;
    bool shutting_down;
    keel_os_thread_t* workers;
};

struct keel_sl_task {
    keel_sl_sched_t* sched;
    keel_sl_entry_fn_t entry;
    void* arg;
    void* handle;
    keel_async_slab_t slab;
    keel_async_frame_hdr_t* frame_head;
    keel_task_envelope_64b_t envelope;
    keel_task_causal_slot_t causal;
    keel_task_local_t* task_local;
    keel_exec_rec_t* carrier;
    uint64_t sleep_deadline;
    uint64_t wake_ns;
    int64_t last_status;
    int32_t state;
    int rearm_ready;
    int parked;
    int wait_armed;
    int destroying;
    int64_t wait_channel;
    keel_wait_op_t wait_op;
    keel_carrier_wait_node_t wait_node;
    sl_wait_target_t wait_target;
    keel_sl_task_t* next_ready;
    keel_sl_task_t* prev_wait;
    keel_sl_task_t* next_wait;
    int wait_linked;
};

static KEEL_THREAD_LOCAL keel_sl_task_t* sl_current_task;
static KEEL_THREAD_LOCAL int64_t sl_last_status;

keel_task_causal_slot_t* keel_stackless_causal_slot(void) {
    keel_sl_task_t* task = sl_current_task;
    return task && task->carrier == keel_task_current_exec() ? &task->causal : NULL;
}

keel_task_local_t** keel_stackless_task_local_slot(void) {
    keel_sl_task_t* task = sl_current_task;
    return task && task->carrier == keel_task_current_exec() ? &task->task_local : NULL;
}

uint64_t* keel_stackless_owner_id_slot(void) {
    return sl_current_task ? &sl_current_task->envelope.task_id_gen : NULL;
}

/* A native carrier or reactor owns this slot for its entire thread lifetime. */
static KEEL_THREAD_LOCAL keel_carrier_heartbeat_128b_t carrier_heartbeat;
#if defined(__linux__)
#include "../obs/flight_recorder.h"
static KEEL_THREAD_LOCAL keel_carrier_heartbeat_128b_t* shared_heartbeat;
static KEEL_THREAD_LOCAL keel_flight_carrier_state_t* shared_heartbeat_state;
static KEEL_THREAD_LOCAL unsigned heartbeat_users;
#endif

keel_carrier_heartbeat_128b_t* keel_carrier_hb128_current(void) {
#if defined(__linux__)
    if (shared_heartbeat) return shared_heartbeat;
#endif
    return &carrier_heartbeat;
}

void keel_heartbeat_attach(void) {
#if defined(__linux__)
    if (heartbeat_users++ == 0)
        shared_heartbeat = keel_obs_flight_attach(&shared_heartbeat_state);
#endif
}

void keel_heartbeat_detach(void) {
#if defined(__linux__)
    if (--heartbeat_users == 0 && shared_heartbeat_state) {
        keel_obs_flight_detach(shared_heartbeat_state);
        shared_heartbeat_state = NULL;
        shared_heartbeat = NULL;
    }
#endif
}

static void heartbeat_begin(void) {
#if defined(__linux__)
    if (shared_heartbeat_state) {
        _Atomic uint64_t* seq = &shared_heartbeat_state->sequence;
        atomic_store_explicit(seq, atomic_load_explicit(seq, memory_order_relaxed) + 1,
                              memory_order_relaxed);
        atomic_thread_fence(memory_order_release);
    }
#endif
}

static void heartbeat_end(void) {
#if defined(__linux__)
    if (shared_heartbeat_state) {
        _Atomic uint64_t* seq = &shared_heartbeat_state->sequence;
        atomic_store_explicit(seq, atomic_load_explicit(seq, memory_order_relaxed) + 1,
                              memory_order_release);
    }
#endif
}

static void heartbeat_store_sites(keel_carrier_heartbeat_128b_t* slot, uint32_t site,
                                  const uint32_t* sites) {
    atomic_store_explicit(&slot->last_site_id, site, memory_order_relaxed);
    for (unsigned i = 0; i < 4; ++i)
        atomic_store_explicit(&slot->async_sites[i], sites ? sites[i] : 0, memory_order_relaxed);
}

void keel_heartbeat_sites(uint32_t site, const uint32_t* sites) {
    heartbeat_begin();
    heartbeat_store_sites(keel_carrier_hb128_current(), site, sites);
    heartbeat_end();
}

keel_heartbeat_snapshot_t keel_heartbeat_enter(uint64_t now, uint32_t site, const uint32_t* sites) {
    keel_carrier_heartbeat_128b_t* slot = keel_carrier_hb128_current();
    keel_heartbeat_snapshot_t previous = keel_heartbeat_load(slot);
    heartbeat_begin();
    heartbeat_store_sites(slot, site, sites);
    atomic_store_explicit(&slot->in_systemstack, 0, memory_order_relaxed);
    atomic_store_explicit(&slot->active_state, 1u, memory_order_relaxed);
    atomic_store_explicit(&slot->running_since_mono_ns, now, memory_order_release);
    heartbeat_end();
    return previous;
}

void keel_heartbeat_leave(keel_heartbeat_snapshot_t previous) {
    keel_carrier_heartbeat_128b_t* slot = keel_carrier_hb128_current();
    heartbeat_begin();
    if (previous.active)
        heartbeat_store_sites(slot, previous.site, previous.sites);
    atomic_store_explicit(&slot->in_systemstack, previous.systemstack, memory_order_relaxed);
    atomic_store_explicit(&slot->active_state, previous.active, memory_order_relaxed);
    atomic_store_explicit(&slot->running_since_mono_ns, previous.since, memory_order_release);
    heartbeat_end();
}

uint32_t keel_heartbeat_systemstack(uint32_t entering) {
    keel_carrier_heartbeat_128b_t* slot = keel_carrier_hb128_current();
    uint32_t previous = atomic_load_explicit(&slot->in_systemstack, memory_order_relaxed);
    heartbeat_begin();
    atomic_store_explicit(&slot->in_systemstack, entering, memory_order_relaxed);
    heartbeat_end();
    return previous;
}

static void keel_sl_heartbeat_flatten_sites(const keel_async_frame_hdr_t* frame, uint32_t sites[4]) {
    for (unsigned i = 0; i < 4 && frame; ++i, frame = frame->parent)
        sites[i] = frame->suspend_point;
}

static KEEL_RT_ATOMIC(int64_t) g_sl_spawned;
static KEEL_RT_ATOMIC(int64_t) g_sl_completed;
static KEEL_RT_ATOMIC(int64_t) g_sl_active;
static KEEL_RT_ATOMIC(int64_t) g_sl_suspends;

#else
static KEEL_WASM_TLS keel_async_frame_hdr_t* sl_frame_head;

KEEL_WASM_ABI keel_async_frame_hdr_t* keel_wasm_swap_frame_head(keel_async_frame_hdr_t* head) {
    keel_async_frame_hdr_t* previous = sl_frame_head;
    sl_frame_head = head;
    return previous;
}
#endif

#if !defined(KEEL_WASM_MINIMAL)
static KEEL_RT_ATOMIC(int64_t) g_sl_fallbacks;

#if defined(__wasm__)
static keel_async_frame_hdr_t** keel_async_frame_slot(void) { return &sl_frame_head; }
#else
keel_async_frame_hdr_t** keel_async_frame_slot(void) {
    return sl_current_task ? &sl_current_task->frame_head : NULL;
}
#endif
#endif

KEEL_WASM_ABI void* keel_async_frame_alloc(size_t bytes) {
#if !defined(KEEL_WASM_MINIMAL)
    void* frame;
#if !defined(__wasm__)
    if (sl_current_task) frame = keel_async_slab_alloc(&sl_current_task->slab, bytes);
    else
#endif
        frame = malloc(bytes ? bytes : 1);
    if (frame) keel_perf_record_frame_size(bytes ? bytes : 1);
    return frame;
#else
#if !defined(__wasm__)
    if (sl_current_task) return keel_async_slab_alloc(&sl_current_task->slab, bytes);
#endif
    return malloc(bytes ? bytes : 1);
#endif
}

KEEL_WASM_ABI void keel_async_frame_free(void* ptr, size_t bytes) {
    if (!ptr) return;
#if defined(__wasm__)
    (void)bytes;
#else
    if (sl_current_task) {
        keel_async_slab_free(&sl_current_task->slab, ptr, bytes);
        return;
    }
#endif
    free(ptr);
}

#if defined(KEEL_WASM_MINIMAL)
/* A standalone link can replace the stubs with the debug pack. Shared
 * modules need strong definitions so LLD resolves local calls directly. */
#if defined(KEEL_WASM_LAYERED)
#define KEEL_WASM_DEBUG_STUB KEEL_WASM_ABI
#else
#define KEEL_WASM_DEBUG_STUB __attribute__((weak))
#endif

KEEL_WASM_DEBUG_STUB
void* keel_async_slab_alloc(keel_async_slab_t* slab, size_t bytes) { (void)slab; return keel_async_frame_alloc(bytes); }

KEEL_WASM_DEBUG_STUB
void keel_async_slab_free(keel_async_slab_t* slab, void* ptr, size_t bytes) { (void)slab; keel_async_frame_free(ptr, bytes); }

KEEL_WASM_DEBUG_STUB
void keel_async_frame_push(keel_async_frame_hdr_t* hdr, const char* fn_name, uint32_t frame_size) {
    (void)hdr;
    (void)fn_name;
    (void)frame_size;
}

KEEL_WASM_DEBUG_STUB
void keel_async_frame_set_point(keel_async_frame_hdr_t* hdr, uint32_t point) { (void)hdr; (void)point; }

KEEL_WASM_DEBUG_STUB
void keel_async_frame_pop(keel_async_frame_hdr_t* hdr) { (void)hdr; }
#undef KEEL_WASM_DEBUG_STUB
#else
void keel_async_frame_push(keel_async_frame_hdr_t* hdr, const char* fn_name, uint32_t frame_size) {
    if (!hdr) return;
    keel_async_frame_hdr_t** slot = keel_async_frame_slot();
    hdr->parent = slot ? *slot : NULL;
    hdr->fn_name = fn_name ? fn_name : "?";
    hdr->suspend_point = 0;
    hdr->frame_size = frame_size;
    if (slot) *slot = hdr;
}

void keel_async_frame_set_point(keel_async_frame_hdr_t* hdr, uint32_t point) {
    if (!hdr) return;
    hdr->suspend_point = point;
#if !defined(__wasm__)
    if (sl_current_task) {
        uint32_t sites[4] = {0};
        keel_sl_heartbeat_flatten_sites(sl_current_task->frame_head, sites);
        keel_heartbeat_sites(point, sites);
    }
#endif
}

void keel_async_frame_pop(keel_async_frame_hdr_t* hdr) {
    keel_async_frame_hdr_t** link = keel_async_frame_slot();
    if (!hdr || !link) return;
    while (*link && *link != hdr) link = &(*link)->parent;
    if (*link == hdr) *link = hdr->parent;
}

#endif

#if !defined(__wasm__)
static void sl_lock(keel_sl_sched_t* sched) {
    keel_os_mutex_lock(&sched->lock);
}

static void sl_unlock(keel_sl_sched_t* sched) {
    keel_os_mutex_unlock(&sched->lock);
}

static void sl_signal(keel_sl_sched_t* sched) {
    keel_os_cond_broadcast(&sched->cond);
}

static void sl_wait_until(keel_sl_sched_t* sched, uint64_t deadline_ns) {
    if (deadline_ns) {
        const uint64_t now = keel_monotonic_now_ns();
        if (deadline_ns <= now) return;
        // Bound each OS wait to a signed 32-bit millisecond timeout.
        const uint64_t max_wait_ns = (uint64_t)INT32_MAX * UINT64_C(1000000);
        if (deadline_ns - now > max_wait_ns) deadline_ns = now + max_wait_ns;
    }
    keel_os_cond_wait(&sched->cond, &sched->lock, deadline_ns);
}

static void heap_swap(keel_sl_sched_t* sched, size_t a, size_t b) {
    keel_sl_task_t* left = sched->timers[a];
    keel_sl_task_t* right = sched->timers[b];
    sched->timers[a] = right;
    sched->timers[b] = left;
}

static void heap_sift_up(keel_sl_sched_t* sched, size_t index) {
    while (index > 0) {
        size_t parent = (index - 1u) / 2u;
        if (sched->timers[parent]->wake_ns <= sched->timers[index]->wake_ns) break;
        heap_swap(sched, parent, index);
        index = parent;
    }
}

static void heap_sift_down(keel_sl_sched_t* sched, size_t index) {
    for (;;) {
        size_t left = index * 2u + 1u;
        size_t right = left + 1u;
        size_t smallest = index;
        if (left < sched->timer_len &&
            sched->timers[left]->wake_ns < sched->timers[smallest]->wake_ns) {
            smallest = left;
        }
        if (right < sched->timer_len &&
            sched->timers[right]->wake_ns < sched->timers[smallest]->wake_ns) {
            smallest = right;
        }
        if (smallest == index) break;
        heap_swap(sched, index, smallest);
        index = smallest;
    }
}

static void timer_push(keel_sl_sched_t* sched, keel_sl_task_t* task) {
    if (sched->timer_len == sched->timer_cap) {
        size_t next_cap = sched->timer_cap ? sched->timer_cap * 2u : 64u;
        keel_sl_task_t** next = (keel_sl_task_t**)realloc(sched->timers, next_cap * sizeof(*next));
        if (!next) keel_rt_fatal_trap("stackless timer table allocation failed");
        sched->timers = next;
        sched->timer_cap = next_cap;
    }
    size_t index = sched->timer_len++;
    sched->timers[index] = task;
    heap_sift_up(sched, index);
}

static keel_sl_task_t* timer_pop(keel_sl_sched_t* sched) {
    if (sched->timer_len == 0) return NULL;
    keel_sl_task_t* task = sched->timers[0];
    size_t last = --sched->timer_len;
    if (last > 0) {
        sched->timers[0] = sched->timers[last];
        heap_sift_down(sched, 0);
    }
    return task;
}

static void ready_push(keel_sl_sched_t* sched, keel_sl_task_t* task) {
    task->next_ready = NULL;
    task->state = KEEL_SL_READY;
    if (sched->ready_tail) sched->ready_tail->next_ready = task;
    else sched->ready_head = task;
    sched->ready_tail = task;
}

static keel_sl_task_t* ready_pop(keel_sl_sched_t* sched) {
    keel_sl_task_t* task = sched->ready_head;
    if (!task) return NULL;
    sched->ready_head = task->next_ready;
    if (!sched->ready_head) sched->ready_tail = NULL;
    task->next_ready = NULL;
    task->state = KEEL_SL_RUNNING;
    return task;
}

static void wait_link_locked(keel_sl_sched_t* sched, keel_sl_task_t* task) {
    if (task->wait_linked) return;
    task->prev_wait = sched->wait_tail;
    task->next_wait = NULL;
    if (sched->wait_tail) sched->wait_tail->next_wait = task;
    else sched->wait_head = task;
    sched->wait_tail = task;
    task->wait_linked = 1;
}

static void wait_unlink_locked(keel_sl_sched_t* sched, keel_sl_task_t* task) {
    if (!task->wait_linked) return;
    if (task->prev_wait) task->prev_wait->next_wait = task->next_wait;
    else sched->wait_head = task->next_wait;
    if (task->next_wait) task->next_wait->prev_wait = task->prev_wait;
    else sched->wait_tail = task->prev_wait;
    task->prev_wait = NULL;
    task->next_wait = NULL;
    task->wait_linked = 0;
}

static void task_wake_locked(keel_sl_sched_t* sched, keel_sl_task_t* task) {
    wait_unlink_locked(sched, task);
    if (task->destroying) return;
    if (task->state == KEEL_SL_RUNNING) {
        task->rearm_ready = 1;
    } else if (task->state == KEEL_SL_PARKED) {
        ready_push(sched, task);
        sl_signal(sched);
    }
}

static void sl_wait_noop(keel_wake_target_t* target) { (void)target; }

static void sl_wait_wake(keel_wake_target_t* target) {
    sl_wait_target_t* wait_target = (sl_wait_target_t*)target;
    keel_sl_task_t* task = wait_target->task;
    if (!task) return;
    keel_wait_gate_lock(&task->wait_op.gate);
    keel_wait_outcome_t outcome = keel_wait_op_outcome(&task->wait_op);
    keel_wait_gate_unlock(&task->wait_op.gate);
    if (outcome != KEEL_WAIT_PENDING) task->last_status = (int64_t)outcome;

    keel_sl_sched_t* sched = task->sched;
    sl_lock(sched);
    task->wait_armed = 0;
    task_wake_locked(sched, task);
    sl_unlock(sched);
}

static const keel_wake_ops_t sl_wait_ops = {sl_wait_noop, sl_wait_noop, sl_wait_wake};

static void sl_wait_op_reset(keel_sl_task_t* task) {
    keel_wait_op_t* op = &task->wait_op;
    keel_wait_op_reset(op);
    op->waker = (keel_carrier_waker_t){(keel_wake_target_t*)&task->wait_target, &sl_wait_ops};
    task->wait_node = (keel_carrier_wait_node_t){0};
    task->wait_target.task = task;
}

static void move_due_timers(keel_sl_sched_t* sched, uint64_t now) {
    while (sched->timer_len > 0 && sched->timers[0]->wake_ns <= now) {
        keel_sl_task_t* task = timer_pop(sched);
        if (task && task->state == KEEL_SL_PARKED) ready_push(sched, task);
    }
}

static uint64_t next_timer_deadline(keel_sl_sched_t* sched) {
    return sched->timer_len ? sched->timers[0]->wake_ns : 0;
}

static void task_release(keel_sl_task_t* task) {
    keel_task_envelope_release(&task->envelope);
    keel_task_local_release(task->task_local);
    keel_task_causal_clear_admissions(&task->causal);
    keel_task_aligned_free(task);
}

static void task_complete(keel_sl_task_t* task) {
    keel_sl_sched_t* sched = task->sched;
    keel_async_slab_destroy(&task->slab);
    keel_rt_atomic_add(&g_sl_completed, 1, memory_order_acq_rel);
    keel_rt_atomic_sub(&g_sl_active, 1, memory_order_acq_rel);
    sl_lock(sched);
    wait_unlink_locked(sched, task);
    if (sched->completed < SIZE_MAX) sched->completed += 1;
    if (sched->active > 0) sched->active -= 1;
    if (sched->active == 0) sl_signal(sched);
    sl_unlock(sched);
    task_release(task);
}

static void task_run(keel_sl_task_t* task) {
    keel_sl_sched_t* sched = task->sched;
    keel_sl_task_t* previous_task = sl_current_task;
    int64_t previous_status = sl_last_status;
    task->carrier = keel_task_current_exec();
    sl_current_task = task;
    keel_task_envelope_64b_t* previous_envelope = keel_task_envelope_swap(&task->envelope);
    sl_last_status = task->last_status;
    const uint64_t started_ns = keel_monotonic_now_ns();

    uint32_t sites[4] = {0};
    keel_sl_heartbeat_flatten_sites(task->frame_head, sites);
    keel_heartbeat_snapshot_t previous = keel_heartbeat_enter(started_ns, sites[0], sites);
    keel_carrier_hb128_record_task_polled(keel_carrier_hb128_current());
    if (!task->handle) task->handle = task->entry(task->arg);
    bool done = !task->handle || keel_sl_coro_step(task->handle) == 0;
    keel_heartbeat_leave(previous);
    keel_carrier_warn_stall(started_ns);

    if (done) {
        if (task->handle) {
            keel_sl_coro_destroy(task->handle);
            task->handle = NULL;
        }
        keel_task_envelope_swap(previous_envelope);
        sl_current_task = previous_task;
        sl_last_status = previous_status;
        task_complete(task);
        return;
    }

    keel_task_envelope_swap(previous_envelope);
    sl_current_task = previous_task;
    sl_last_status = previous_status;
    sl_lock(sched);
    if (task->rearm_ready) {
        task->rearm_ready = 0;
        ready_push(sched, task);
    } else if (task->wait_armed || task->wait_linked) {
        task->state = KEEL_SL_PARKED;
    } else if (task->parked) {
        task->parked = 0;
        task->state = KEEL_SL_PARKED;
        timer_push(sched, task);
    } else {
        /* Defensive: an updated lowering that suspends without arming must
         * not strand the task forever. */
        ready_push(sched, task);
    }
    sl_signal(sched);
    sl_unlock(sched);
}

static void sl_worker_main(void* arg) {
    keel_sl_sched_t* sched = arg;
    keel_heartbeat_attach();
    for (;;) {
        sl_lock(sched);
        move_due_timers(sched, keel_monotonic_now_ns());
        while (!sched->ready_head && !sched->shutting_down) {
            sl_wait_until(sched, next_timer_deadline(sched));
            move_due_timers(sched, keel_monotonic_now_ns());
        }
        keel_sl_task_t* task = ready_pop(sched);
        sl_unlock(sched);
        if (!task) break;
        task_run(task);
    }
    keel_heartbeat_detach();
}

static keel_sl_sched_t* sched_create_common(size_t max_tasks, bool local) {
    keel_sl_sched_t* sched = (keel_sl_sched_t*)calloc(1, sizeof(*sched));
    if (!sched) return NULL;
    if (!keel_os_mutex_init(&sched->lock)) {
        free(sched);
        return NULL;
    }
    if (!keel_os_cond_init(&sched->cond)) {
        keel_os_mutex_destroy(&sched->lock);
        free(sched);
        return NULL;
    }
    sched->max_tasks = max_tasks;
    sched->local = local;
    return sched;
}

keel_sl_sched_t* keel_sl_sched_create(size_t num_workers, size_t max_tasks) {
    keel_sl_sched_t* sched = sched_create_common(max_tasks, false);
    if (!sched) return NULL;
    if (num_workers == 0) num_workers = 2;
    sched->workers = calloc(num_workers, sizeof(*sched->workers));
    if (!sched->workers) {
        keel_sl_sched_destroy(sched);
        return NULL;
    }
    while (sched->worker_count < num_workers) {
        if (!keel_os_thread_start(&sched->workers[sched->worker_count], sl_worker_main, sched)) {
            keel_sl_sched_destroy(sched);
            return NULL;
        }
        ++sched->worker_count;
    }
    return sched;
}

keel_sl_sched_t* keel_sl_sched_create_local(size_t max_tasks) {
    return sched_create_common(max_tasks, true);
}

static void task_destroy_idle(keel_sl_sched_t* sched, keel_sl_task_t* task, int wait_armed) {
    if (wait_armed) {
        /* The channel unlinks either kind of waiter through the same cancel path. */
        keel_mpmc_chan_wait_op_cancel_recv((keel_mpmc_chan_t*)(intptr_t)task->wait_channel,
                                          &task->wait_op, &task->wait_node);
    }
    keel_sl_task_t* previous = sl_current_task;
    task->carrier = keel_task_current_exec();
    sl_current_task = task;
    keel_task_envelope_64b_t* previous_envelope = keel_task_envelope_swap(&task->envelope);
    if (task->handle) {
        keel_sl_coro_destroy(task->handle);
        task->handle = NULL;
    }
    keel_task_envelope_swap(previous_envelope);
    sl_current_task = previous;
    keel_async_slab_destroy(&task->slab);
    keel_rt_atomic_sub(&g_sl_active, 1, memory_order_acq_rel);
    if (sched->active > 0) sched->active -= 1;
    task_release(task);
}

void keel_sl_sched_destroy(keel_sl_sched_t* sched) {
    if (!sched) return;
    sl_lock(sched);
    sched->shutting_down = true;
    sl_signal(sched);
    sl_unlock(sched);
    for (size_t i = 0; i < sched->worker_count; ++i) keel_os_thread_join(sched->workers[i]);
    free(sched->workers);
    for (;;) {
        sl_lock(sched);
        keel_sl_task_t* task = sched->wait_head;
        if (!task) task = ready_pop(sched);
        if (!task) task = timer_pop(sched);
        if (!task) {
            sl_unlock(sched);
            break;
        }
        task->destroying = 1;
        wait_unlink_locked(sched, task);
        int wait_armed = task->wait_armed;
        task->wait_armed = 0;
        sl_unlock(sched);
        task_destroy_idle(sched, task, wait_armed);
    }
    free(sched->timers);
    keel_os_cond_destroy(&sched->cond);
    keel_os_mutex_destroy(&sched->lock);
    free(sched);
}

int32_t keel_sl_sched_spawn(keel_sl_sched_t* sched, keel_sl_entry_fn_t entry, void* arg) {
    if (!sched || !entry) return KEEL_SPAWN_SHUTTING_DOWN;
    keel_sl_task_t* task = keel_task_aligned_alloc(sizeof(*task));
    if (!task) return KEEL_SPAWN_OVERLOADED;
    memset(task, 0, sizeof(*task));
    task->envelope = keel_task_envelope_inherit(keel_obs_task_envelope_current());
    task->task_local = keel_task_local_retain(*keel_task_local_current());
    task->sched = sched;
    task->entry = entry;
    task->arg = arg;
    task->state = KEEL_SL_READY;
    keel_async_slab_init(&task->slab, KEEL_ASYNC_FRAME_LIMIT);

    sl_lock(sched);
    if (sched->shutting_down) {
        sl_unlock(sched);
        task_release(task);
        return KEEL_SPAWN_SHUTTING_DOWN;
    }
    if (sched->max_tasks && sched->active >= sched->max_tasks) {
        sl_unlock(sched);
        task_release(task);
        return KEEL_SPAWN_OVERLOADED;
    }
    sched->active += 1;
    sched->spawned += 1;
    ready_push(sched, task);
    sl_signal(sched);
    sl_unlock(sched);
    keel_rt_atomic_add(&g_sl_spawned, 1, memory_order_acq_rel);
    keel_rt_atomic_add(&g_sl_active, 1, memory_order_acq_rel);
    return KEEL_SPAWN_OK;
}

int32_t keel_sl_sched_wait_idle(keel_sl_sched_t* sched, int64_t deadline_ns) {
    if (!sched) return 0;
    const uint64_t deadline = deadline_ns > 0 ? (uint64_t)deadline_ns : 0;
    if (sched->local) {
        keel_heartbeat_attach();
        for (;;) {
            sl_lock(sched);
            move_due_timers(sched, keel_monotonic_now_ns());
            if (sched->active == 0) {
                sl_unlock(sched);
                keel_heartbeat_detach();
                return 1;
            }
            if (sched->ready_head) {
                keel_sl_task_t* task = ready_pop(sched);
                sl_unlock(sched);
                task_run(task);
                continue;
            }
            uint64_t wake = next_timer_deadline(sched);
            if (deadline && (!wake || deadline < wake)) wake = deadline;
            sl_wait_until(sched, wake);
            sl_unlock(sched);
            if (deadline && keel_monotonic_now_ns() >= deadline) {
                sl_lock(sched);
                int32_t idle = sched->active == 0;
                sl_unlock(sched);
                keel_heartbeat_detach();
                return idle;
            }
        }
    }

    sl_lock(sched);
    while (sched->active > 0) {
        if (deadline && keel_monotonic_now_ns() >= deadline) break;
        sl_wait_until(sched, deadline);
    }
    int32_t idle = sched->active == 0;
    sl_unlock(sched);
    return idle;
}

keel_sl_stats_t keel_sl_sched_stats(keel_sl_sched_t* sched) {
    keel_sl_stats_t stats = {0};
    if (!sched) return stats;
    sl_lock(sched);
    stats.spawned = (int64_t)sched->spawned;
    stats.completed = (int64_t)sched->completed;
    stats.active = (int64_t)sched->active;
    sl_unlock(sched);
    stats.suspends = keel_rt_atomic_load(&g_sl_suspends, memory_order_relaxed);
    keel_async_slab_read_stats(&stats);
    stats.stackful_fallbacks = keel_rt_atomic_load(&g_sl_fallbacks, memory_order_relaxed);
    return stats;
}

#endif


#if !defined(KEEL_WASM_MINIMAL)
keel_sl_stats_t keel_sl_global_stats(void) {
    keel_sl_stats_t stats = {0};
#if !defined(__wasm__)
    stats.spawned = keel_rt_atomic_load(&g_sl_spawned, memory_order_relaxed);
    stats.completed = keel_rt_atomic_load(&g_sl_completed, memory_order_relaxed);
    stats.active = keel_rt_atomic_load(&g_sl_active, memory_order_relaxed);
    stats.suspends = keel_rt_atomic_load(&g_sl_suspends, memory_order_relaxed);
#endif
    keel_async_slab_read_stats(&stats);
    stats.stackful_fallbacks = keel_rt_atomic_load(&g_sl_fallbacks, memory_order_relaxed);
    return stats;
}

void keel_sl_record_stackful_fallback(void) {
    keel_rt_atomic_add(&g_sl_fallbacks, 1, memory_order_relaxed);
    keel_perf_count(KEEL_PERF_stackless_fallbacks, 1);
}

#endif

#if !defined(__wasm__)
static void sl_record_suspend(void) {
    keel_rt_atomic_add(&g_sl_suspends, 1, memory_order_relaxed);
#if !defined(KEEL_WASM_MINIMAL)
    keel_perf_count(KEEL_PERF_stackless_suspends, 1);
#endif
}

static void sl_set_status(int64_t status) {
    sl_last_status = status;
    if (sl_current_task) sl_current_task->last_status = status;
}

int32_t keel_sl_yield_arm(void) {
    keel_sl_task_t* task = sl_current_task;
    if (!task) return 0;
    task->rearm_ready = 1;
    sl_record_suspend();
    return 1;
}

int32_t keel_sl_sleep_try(int64_t ns) {
    keel_sl_task_t* task = sl_current_task;
    if (ns < 0) {
        sl_set_status(KEEL_IO_OTHER);
        return KEEL_IO_OTHER;
    }
    if (ns == 0) {
        if (task) task->sleep_deadline = 0;
        sl_set_status(KEEL_IO_OK);
        return 0;
    }
    if (!task) return 0;
    if (task->sleep_deadline != 0 && keel_monotonic_now_ns() >= task->sleep_deadline) {
        task->sleep_deadline = 0;
        sl_set_status(KEEL_IO_OK);
        return 0;
    }
    return KEEL_SL_PENDING;
}

int32_t keel_sl_sleep_arm(int64_t ns) {
    keel_sl_task_t* task = sl_current_task;
    if (ns < 0) {
        sl_set_status(KEEL_IO_OTHER);
        return KEEL_IO_OTHER;
    }
    if (!task) return 0;
    if (ns == 0) {
        task->sleep_deadline = 0;
        return 0;
    }
    if (task->sleep_deadline == 0) {
        const uint64_t now = keel_monotonic_now_ns();
        const uint64_t duration = (uint64_t)ns;
        task->sleep_deadline = duration > UINT64_MAX - now ? UINT64_MAX : now + duration;
    }
    task->wake_ns = task->sleep_deadline;
    task->parked = 1;
    sl_record_suspend();
    return 0;
}

static void sl_reactor_sleep_complete(void* ctx, keel_io_err_t status) {
    (void)status; /* The timer publishes the result for both poll paths. */
    keel_sl_task_t* task = ctx;
    if (!task) return;
    keel_sl_sched_t* sched = task->sched;
    sl_lock(sched);
    task_wake_locked(sched, task);
    sl_unlock(sched);
}

int32_t keel_sl_reactor_sleep_arm(int64_t reactor, int64_t ns, int64_t cancel,
                                   keel_reactor_timer_t** timer) {
    *timer = NULL;
    if (ns < 0) return KEEL_IO_OTHER;
    if (keel_task_is_canceled()) return KEEL_IO_CANCELED;

    keel_sl_task_t* task = sl_current_task;
    keel_sl_sched_t* sched = task ? task->sched : NULL;
    keel_reactor_t* handle = (keel_reactor_t*)(intptr_t)reactor;
    keel_cancel_state_t* token = (keel_cancel_state_t*)(intptr_t)cancel;
    if (task) {
        sl_lock(sched);
        wait_link_locked(sched, task);
        sl_unlock(sched);
    }
    keel_io_err_t status = keel_reactor_sleep_async(handle, (uint64_t)ns, token,
                                                   sl_reactor_sleep_complete, task, timer);
    if (*timer) {
        sl_record_suspend();
        return KEEL_SL_PENDING;
    }
    if (task) {
        sl_lock(sched);
        wait_unlink_locked(sched, task);
        sl_unlock(sched);
    }
    return status;
}

int32_t keel_sl_reactor_sleep_poll(keel_reactor_timer_t** timer) {
    keel_io_err_t status;
    if (!keel_reactor_timer_poll(*timer, &status)) return KEEL_SL_PENDING;
    /* Detach the subscription before user code can release the token. */
    keel_reactor_timer_release(*timer);
    *timer = NULL;
    return status;
}

static int32_t sl_try_channel(int64_t channel, int64_t argument, bool send) {
    if (!channel || (!send && !argument)) {
        sl_set_status(KEEL_SYNC_WAIT_INIT_FAILED);
        return 4;
    }
    keel_mpmc_chan_t* ch = (keel_mpmc_chan_t*)(intptr_t)channel;
    keel_wait_status_t status = KEEL_WAIT_PENDING;
    bool ready = send ? keel_mpmc_chan_try_send_status(ch, argument, &status)
                      : keel_mpmc_chan_try_recv_status(ch, (int64_t*)(intptr_t)argument, &status);
    sl_set_status(ready ? status : 0);
    return ready ? 0 : KEEL_SL_PENDING;
}

int32_t keel_sl_chan_recv_try(int64_t channel, int64_t slot) {
    return sl_try_channel(channel, slot, false);
}

static int32_t sl_wait_channel(int64_t channel, int64_t argument, bool send) {
    keel_sl_task_t* task = sl_current_task;
    if (!task) return 0;
    if (!channel || (!send && !argument)) {
        sl_set_status(KEEL_SYNC_WAIT_INIT_FAILED);
        return KEEL_SYNC_WAIT_INIT_FAILED;
    }

    keel_sl_sched_t* sched = task->sched;
    sl_wait_op_reset(task);
    sl_lock(sched);
    task->wait_channel = channel;
    task->wait_armed = 1;
    task->last_status = KEEL_WAIT_PENDING;
    wait_link_locked(sched, task);
    sl_unlock(sched);

    keel_wait_status_t status = KEEL_SYNC_WAIT_CLOSED;
    bool immediate =
        send ? keel_mpmc_chan_wait_op_arm_send((keel_mpmc_chan_t*)(intptr_t)channel, argument,
                                               &task->wait_op, &task->wait_node, &status)
             : keel_mpmc_chan_wait_op_arm_recv((keel_mpmc_chan_t*)(intptr_t)channel,
                                               &task->wait_op, &task->wait_node,
                                               (int64_t*)(intptr_t)argument, &status);
    if (immediate) {
        sl_lock(sched);
        sl_set_status(status);
        task->wait_armed = 0;
        wait_unlink_locked(sched, task);
        sl_unlock(sched);
        return 0;
    }
    keel_wait_op_begin_park(&task->wait_op);
    sl_record_suspend();
    return KEEL_SL_PENDING;
}

int32_t keel_sl_chan_recv_arm(int64_t channel, int64_t slot) {
    return sl_wait_channel(channel, slot, false);
}

int32_t keel_sl_chan_send_try(int64_t channel, int64_t value) {
    return sl_try_channel(channel, value, true);
}

int32_t keel_sl_chan_send_arm(int64_t channel, int64_t value) {
    return sl_wait_channel(channel, value, true);
}

int64_t keel_sl_last_status(void) {
    return sl_last_status ? sl_last_status : KEEL_WAIT_OK;
}

#endif

KEEL_WASM_ABI int32_t keel_sl_coro_step(void* handle) {
    if (!handle) return 0;
    void** words = (void**)handle;
    keel_sl_resume_fn_t resume = (keel_sl_resume_fn_t)words[0];
    if (!resume) return 0;
    resume(handle);
    return words[0] != NULL;
}

KEEL_WASM_ABI void keel_sl_coro_destroy(void* handle) {
    if (!handle) return;
    void** words = (void**)handle;
    keel_sl_destroy_fn_t destroy = (keel_sl_destroy_fn_t)words[1];
    if (destroy) destroy(handle);
}

#if !defined(__wasm__)
/* ============================================================================
 * KOV-1315 (S1-2): Unified Heartbeat Slot, 4-Slot Scalar Async Site Flattening
 * & Signal-Free Watchdog Classifier (zero cross-process frame_head dereference)
 * ============================================================================ */
/* R-Spin (KOV-1315-ext): 128B-isolated single-writer CarrierHeartbeatSlot operations.
 * Strictly avoids `atomic_fetch_add` (`lock xaddq`) and 64B adjacent-line false sharing. */
#define KEEL_WD_STATE_RUNNING 1
#define KEEL_WD_STATE_HIGH_EMPTY_SPIN 6
#define KEEL_WD_STATE_CARRIER_LOAD_SKEW 7

void keel_carrier_hb128_record_task_polled(keel_carrier_heartbeat_128b_t* slot) {
    uint64_t cur = atomic_load_explicit(&slot->tasks_polled_total, memory_order_relaxed);
    atomic_store_explicit(&slot->tasks_polled_total, cur + 1u, memory_order_relaxed);
}

void keel_carrier_hb128_record_io_poll(keel_carrier_heartbeat_128b_t* slot,
                                       int is_zero_timeout,
                                       int is_empty_wake) {
    if (is_zero_timeout) {
        uint64_t z = atomic_load_explicit(&slot->io_poll_zero_timeout_total, memory_order_relaxed);
        atomic_store_explicit(&slot->io_poll_zero_timeout_total, z + 1u, memory_order_relaxed);
    }
    if (is_empty_wake) {
        uint64_t e = atomic_load_explicit(&slot->io_poll_empty_wake_total, memory_order_relaxed);
        atomic_store_explicit(&slot->io_poll_empty_wake_total, e + 1u, memory_order_relaxed);
    }
}

int32_t keel_carrier_hb128_record_poll(keel_carrier_heartbeat_128b_t* slot,
                                       uint64_t tasks_delta,
                                       uint64_t zero_timeout_delta,
                                       uint64_t empty_wake_delta,
                                       uint64_t peer_median_tasks_delta,
                                       uint32_t active_carriers) {
    if (slot) {
        uint64_t t = atomic_load_explicit(&slot->tasks_polled_total, memory_order_relaxed);
        atomic_store_explicit(&slot->tasks_polled_total, t + tasks_delta, memory_order_relaxed);
        uint64_t z = atomic_load_explicit(&slot->io_poll_zero_timeout_total, memory_order_relaxed);
        atomic_store_explicit(&slot->io_poll_zero_timeout_total, z + zero_timeout_delta, memory_order_relaxed);
        uint64_t e = atomic_load_explicit(&slot->io_poll_empty_wake_total, memory_order_relaxed);
        atomic_store_explicit(&slot->io_poll_empty_wake_total, e + empty_wake_delta, memory_order_relaxed);
    }
    uint64_t empty_polls = zero_timeout_delta + empty_wake_delta;
    if (empty_polls >= 64u && (tasks_delta == 0u || empty_polls >= tasks_delta * 16u)) {
        return KEEL_WD_STATE_HIGH_EMPTY_SPIN;
    }
    if (active_carriers >= 2u && tasks_delta >= 256u) {
        uint64_t base = peer_median_tasks_delta > 0u ? peer_median_tasks_delta : 1u;
        if (tasks_delta >= base * 4u) {
            return KEEL_WD_STATE_CARRIER_LOAD_SKEW;
        }
    }
    return KEEL_WD_STATE_RUNNING;
}
#endif
