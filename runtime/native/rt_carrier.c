#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_conc.h"
#include "keel/runtime/rt_types.h"
#include "rt_causal_internal.h"
#include "rt_sched_sync_internal.h"
#include "rt_task_local_internal.h"
#include "rt_stackless_internal.h"
#include "carrier_heartbeat.h"
#include "task_envelope.h"
#include "log_export.h"
#if !defined(KEEL_WASM_MINIMAL)
#include "keel/runtime/rt_debug.h"
#endif

#if defined(__linux__)
#include "flight_recorder.h"
#pragma weak keel_obs_flight_lock_tracking
#pragma weak keel_obs_flight_lock_wait
#endif

#include <errno.h>
#include <inttypes.h>
#include <stdio.h>
#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#if !defined(_WIN32)
#include <fcntl.h>
#include <poll.h>
#include <sched.h>
#include <signal.h>
#include <unistd.h>
#endif

#if defined(__linux__)
#define KEEL_FLIGHT_TASK_CAUSAL
#include "flight_recorder.inc"
#undef KEEL_FLIGHT_TASK_CAUSAL

void keel_obs_record_process_fatal(uint32_t trap_kind, uint64_t task_id) {
    flight_record_process_fatal(trap_kind, task_id);
}

static void carrier_flight_abort(int sig) {
    keel_obs_record_process_fatal(KEEL_OBS_TRAP_SIGABRT, 0);
    /* SA_RESETHAND restores the default disposition before this runs. */
    if (raise(sig) != 0) _Exit(128 + sig);
}

__attribute__((constructor))
static void carrier_flight_init(void) {
    keel_obs_flight_start();
    if (process_flight_pid == getpid()) {
        struct sigaction action, previous;
        if (sigaction(SIGABRT, NULL, &previous) == 0 && previous.sa_handler == SIG_DFL) {
            memset(&action, 0, sizeof(action));
            action.sa_handler = carrier_flight_abort;
            action.sa_flags = SA_RESETHAND;
            sigemptyset(&action.sa_mask);
            (void)sigaction(SIGABRT, &action, NULL);
        }
    }
}
#endif

#define NS_PER_SEC UINT64_C(1000000000)
#define NS_PER_MS UINT64_C(1000000)
#define WORKER_STACK_BYTES (8u * 1024u * 1024u)

typedef struct {
    keel_os_thread_fn_t fn;
    void* arg;
} thread_start_t;

#if defined(_WIN32)
bool keel_os_mutex_init(keel_os_mutex_t* mutex) {
    return InitializeCriticalSectionEx(mutex, 0, 0) != 0;
}
void keel_os_mutex_destroy(keel_os_mutex_t* mutex) { DeleteCriticalSection(mutex); }
void keel_os_mutex_lock(keel_os_mutex_t* mutex) { EnterCriticalSection(mutex); }
void keel_os_mutex_unlock(keel_os_mutex_t* mutex) { LeaveCriticalSection(mutex); }
bool keel_os_mutex_trylock(keel_os_mutex_t* mutex) { return TryEnterCriticalSection(mutex) != 0; }

bool keel_os_cond_init(keel_os_cond_t* cond) {
    InitializeConditionVariable(cond);
    return true;
}
void keel_os_cond_destroy(keel_os_cond_t* cond) { (void)cond; }
void keel_os_cond_signal(keel_os_cond_t* cond) { WakeConditionVariable(cond); }
void keel_os_cond_broadcast(keel_os_cond_t* cond) { WakeAllConditionVariable(cond); }

uint64_t keel_monotonic_now_ns(void) {
    LARGE_INTEGER now, frequency;
    if (!QueryPerformanceCounter(&now) || !QueryPerformanceFrequency(&frequency)) abort();
    uint64_t ticks = (uint64_t)now.QuadPart;
    uint64_t hz = (uint64_t)frequency.QuadPart;
    uint64_t seconds = ticks / hz;
    /* Scale the bounded remainder without overflowing a tick multiplication. */
    uint64_t ns = (uint64_t)((long double)(ticks % hz) * NS_PER_SEC / hz);
    if (seconds > (UINT64_MAX - ns) / NS_PER_SEC) return UINT64_MAX;
    return seconds * NS_PER_SEC + ns;
}

bool keel_os_cond_wait(keel_os_cond_t* cond, keel_os_mutex_t* mutex, uint64_t deadline_ns) {
    DWORD ms = INFINITE;
    if (deadline_ns) {
        uint64_t now = keel_monotonic_now_ns();
        if (now >= deadline_ns) return false;
        uint64_t remaining = deadline_ns - now;
        uint64_t rounded = remaining / NS_PER_MS + (remaining % NS_PER_MS != 0);
        ms = rounded < INFINITE ? (DWORD)rounded : INFINITE - 1;
    }
    if (SleepConditionVariableCS(cond, mutex, ms)) return true;
    if (GetLastError() != ERROR_TIMEOUT) abort();
    return keel_monotonic_now_ns() < deadline_ns;
}

static DWORD WINAPI thread_entry(void* arg) {
#if !defined(KEEL_WASM_MINIMAL)
    keel_debug_prepare_thread_stack();
#endif
    thread_start_t start = *(thread_start_t*)arg;
    free(arg);
    start.fn(start.arg);
    return 0;
}

static bool thread_start(keel_os_thread_t* thread, keel_os_thread_fn_t fn, void* arg,
                         size_t stack_bytes) {
    thread_start_t* start = malloc(sizeof(*start));
    if (!start) return false;
    *start = (thread_start_t){fn, arg};
    DWORD flags = stack_bytes ? STACK_SIZE_PARAM_IS_A_RESERVATION : 0;
    *thread = CreateThread(NULL, stack_bytes, thread_entry, start, flags, NULL);
    if (*thread) return true;
    free(start);
    return false;
}

void keel_os_thread_detach(keel_os_thread_t thread) {
    if (!CloseHandle(thread)) abort();
}
void keel_os_thread_join(keel_os_thread_t thread) {
    if (WaitForSingleObject(thread, INFINITE) != WAIT_OBJECT_0) abort();
    keel_os_thread_detach(thread);
}
keel_os_thread_id_t keel_os_thread_id(void) { return GetCurrentThreadId(); }
bool keel_os_thread_is_current(keel_os_thread_id_t thread) { return thread == GetCurrentThreadId(); }
#else
bool keel_os_mutex_init(keel_os_mutex_t* mutex) { return pthread_mutex_init(mutex, NULL) == 0; }
void keel_os_mutex_destroy(keel_os_mutex_t* mutex) {
    if (pthread_mutex_destroy(mutex)) abort();
}
void keel_os_mutex_lock(keel_os_mutex_t* mutex) {
    if (pthread_mutex_lock(mutex)) abort();
}
void keel_os_mutex_unlock(keel_os_mutex_t* mutex) {
    if (pthread_mutex_unlock(mutex)) abort();
}
bool keel_os_mutex_trylock(keel_os_mutex_t* mutex) { return pthread_mutex_trylock(mutex) == 0; }

bool keel_os_cond_init(keel_os_cond_t* cond) {
#if defined(__APPLE__)
    return pthread_cond_init(cond, NULL) == 0;
#else
    pthread_condattr_t attr;
    if (pthread_condattr_init(&attr)) return false;
    int err = pthread_condattr_setclock(&attr, CLOCK_MONOTONIC);
    if (!err) err = pthread_cond_init(cond, &attr);
    pthread_condattr_destroy(&attr);
    return err == 0;
#endif
}
void keel_os_cond_destroy(keel_os_cond_t* cond) {
    if (pthread_cond_destroy(cond)) abort();
}
void keel_os_cond_signal(keel_os_cond_t* cond) {
    if (pthread_cond_signal(cond)) abort();
}
void keel_os_cond_broadcast(keel_os_cond_t* cond) {
    if (pthread_cond_broadcast(cond)) abort();
}

uint64_t keel_monotonic_now_ns(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts)) abort();
    return (uint64_t)ts.tv_sec * NS_PER_SEC + (uint64_t)ts.tv_nsec;
}

bool keel_os_cond_wait(keel_os_cond_t* cond, keel_os_mutex_t* mutex, uint64_t deadline_ns) {
    int err;
    if (!deadline_ns) {
        err = pthread_cond_wait(cond, mutex);
    } else {
        uint64_t ns = deadline_ns;
#if defined(__APPLE__)
        uint64_t now = keel_monotonic_now_ns();
        if (now >= deadline_ns) return false;
        ns -= now;
#endif
        struct timespec ts = {(time_t)(ns / NS_PER_SEC), (long)(ns % NS_PER_SEC)};
#if defined(__APPLE__)
        err = pthread_cond_timedwait_relative_np(cond, mutex, &ts);
#else
        err = pthread_cond_timedwait(cond, mutex, &ts);
#endif
    }
    if (err && err != ETIMEDOUT) abort();
    return err != ETIMEDOUT;
}

static void* thread_entry(void* arg) {
#if !defined(KEEL_WASM_MINIMAL)
    keel_debug_prepare_thread_stack();
#endif
    thread_start_t start = *(thread_start_t*)arg;
    free(arg);
    start.fn(start.arg);
    return NULL;
}

static bool thread_start(keel_os_thread_t* thread, keel_os_thread_fn_t fn, void* arg,
                         size_t stack_bytes) {
    pthread_attr_t attrs;
    if (stack_bytes) {
        if (pthread_attr_init(&attrs)) return false;
        if (pthread_attr_setstacksize(&attrs, stack_bytes)) {
            pthread_attr_destroy(&attrs);
            return false;
        }
    }
    thread_start_t* start = malloc(sizeof(*start));
    bool started = false;
    if (start) {
        *start = (thread_start_t){fn, arg};
        started = pthread_create(thread, stack_bytes ? &attrs : NULL, thread_entry, start) == 0;
        if (!started) free(start);
    }
    if (stack_bytes) pthread_attr_destroy(&attrs);
    return started;
}
void keel_os_thread_join(keel_os_thread_t thread) {
    if (pthread_join(thread, NULL)) abort();
}
void keel_os_thread_detach(keel_os_thread_t thread) {
    if (pthread_detach(thread)) abort();
}
keel_os_thread_id_t keel_os_thread_id(void) { return pthread_self(); }
bool keel_os_thread_is_current(keel_os_thread_id_t thread) { return pthread_equal(thread, pthread_self()); }
#endif

bool keel_os_thread_start(keel_os_thread_t* thread, keel_os_thread_fn_t fn, void* arg) {
    return thread_start(thread, fn, arg, 0);
}

bool keel_os_worker_start(keel_os_thread_t* thread, keel_os_thread_fn_t fn, void* arg) {
    return thread_start(thread, fn, arg, WORKER_STACK_BYTES);
}

struct keel_wake_target {
    _Atomic size_t refs;
    keel_exec_rec_t* carrier;
    uint64_t episode_id;
    /* Protected by the owning scheduler's timer lock while queued. */
    keel_deadline_queue_t* timer_queue;
    keel_wake_target_t* timer_prev;
    keel_wake_target_t* timer_next;
    uint64_t deadline_ns;
    bool heap_allocated;
    _Atomic bool available;
};

struct keel_exec_rec {
    keel_machine_ctx_t machine;
    _Atomic size_t refs;
    keel_carrier_phase_t phase;
    bool coroutine;
    bool pending_wake;
    bool interruptible_park;
    _Atomic uint32_t canceled;
    uint32_t cancel_shield_depth;
    uint64_t cancel_shield_deadline;
    keel_cancel_state_t task_cancel;
    keel_cancel_state_t shield_cancel;
    uint64_t episode_id;
    uint64_t deadline_ns;
    keel_task_envelope_64b_t envelope;
    keel_task_causal_slot_t causal;
    keel_wake_target_t* episode;
    keel_context_frame_t root_frame;
    struct keel_cancel_owner* inherited_cancel;
    keel_context_frame_t* frame;
    keel_stack_pool_t* pool;
    keel_stack_t* stack;
    keel_machine_ctx_t* scheduler;
    void* owner;
    const keel_exec_scheduler_ops_t* scheduler_ops;
    keel_switch_observer_t observer;
    void* observer_arg;
    keel_cleanup_node_t* cleanup_top;
    keel_scope_stacks_t* scopes;
    keel_task_local_t* task_local;
    keel_isolation_state_t isolation;
    keel_wake_target_t park_target;
    /* Tier 3 home-worker fixed-VA freeze state. */
    bool freeze_eligible;
    bool on_shared_stack;
    bool frozen;
    bool home_is_worker;
    int32_t freeze_pin_depth;
    void* home;
    keel_stack_t* frozen_stack;
    void* frozen_base;
    void* frozen_buf;
    size_t frozen_bytes;
    /* Engine-resident wait state for coroutines. External wakers may hold
     * these addresses while the coroutine's own stack is not mapped to it. */
    keel_wait_op_t inline_wait_op;
    keel_carrier_wait_node_t inline_wait_node;
    bool inline_wait_op_used;
    keel_exec_rec_t* cache_next;
    unsigned cache_depth;
    /* A cached record keeps its initialized gate across leases. */
    keel_os_mutex_t gate;
    keel_os_cond_t thread_cond; /* Initialized only for thread-backed records. */
};

_Static_assert(sizeof(keel_carrier_waker_t) == 2 * sizeof(void*), "two-word waker");
_Static_assert(offsetof(keel_exec_rec_t, machine) == 0, "legacy coroutine view");
_Static_assert(offsetof(keel_machine_ctx_t, coro) == 0, "legacy coroutine view");

static KEEL_THREAD_LOCAL keel_exec_rec_t* bound_rec;
static KEEL_THREAD_LOCAL keel_task_envelope_64b_t thread_envelope;
static KEEL_THREAD_LOCAL keel_task_envelope_64b_t* active_envelope;
static keel_exec_rec_t* thread_root(void);

/* Fixed storage for the Kova occurrence allocator. */
static _Alignas(8) uint64_t kova_causal_next_occurrence = 1;

uint64_t* kova_causal_counter_address(void) { return &kova_causal_next_occurrence; }
#if !defined(__linux__)
void kova_obs_publish_causal_site(uint32_t site_id, const keel_task_causal_slot_t* slot) {
    (void)site_id;
    (void)slot;
}
#endif

#if defined(__linux__)
/* Standalone flight recorder clients can link the carrier without stackless tasks. */
#pragma weak keel_stackless_causal_slot
#endif

keel_task_causal_slot_t* keel_carrier_causal_slot(void) {
#if defined(__linux__)
    if (keel_stackless_causal_slot)
#endif
    {
        keel_task_causal_slot_t* stackless = keel_stackless_causal_slot();
        if (stackless) return stackless;
    }
    return bound_rec ? &bound_rec->causal : NULL;
}

keel_task_local_t** keel_task_local_current(void) {
    keel_task_local_t** stackless = keel_stackless_task_local_slot();
    if (stackless) return stackless;
    return &(bound_rec ? bound_rec : thread_root())->task_local;
}

typedef struct {
    _Atomic uint64_t remaining;
    _Atomic size_t refs;
} keel_retry_budget_t;

keel_task_envelope_64b_t keel_task_envelope_inherit(const keel_task_envelope_64b_t* parent) {
    keel_task_envelope_64b_t child = *parent;
    child.task_id_gen = 0;
    keel_retry_budget_t* budget = (keel_retry_budget_t*)child.retry_budget_ptr.counter;
    if (budget) atomic_fetch_add_explicit(&budget->refs, 1, memory_order_relaxed);
    return child;
}

void keel_task_envelope_release(keel_task_envelope_64b_t* envelope) {
    keel_retry_budget_t* budget = (keel_retry_budget_t*)envelope->retry_budget_ptr.counter;
    envelope->retry_budget_ptr.address = 0;
    if (budget && atomic_fetch_sub_explicit(&budget->refs, 1, memory_order_acq_rel) == 1)
        free(budget);
}

keel_task_envelope_64b_t* keel_task_envelope_swap(keel_task_envelope_64b_t* next) {
    keel_task_envelope_64b_t* previous = active_envelope;
    active_envelope = next;
    return previous;
}

static keel_task_envelope_64b_t* current_task_envelope(void) {
    return active_envelope ? active_envelope : &thread_envelope;
}

const keel_task_envelope_64b_t* keel_obs_task_envelope_current(void) {
    return current_task_envelope();
}

bool keel_obs_task_trace_set(uint64_t trace_hi, uint64_t trace_lo, uint64_t span_id) {
    keel_task_envelope_64b_t* env = current_task_envelope();
    env->trace_id_hi = trace_hi;
    env->trace_id_lo = trace_lo;
    env->span_id = span_id;
    return true;
}

bool keel_task_bind_retry_budget(uint64_t retries) {
    keel_retry_budget_t* budget = malloc(sizeof(*budget));
    if (!budget) return false;
    atomic_init(&budget->remaining, retries);
    atomic_init(&budget->refs, 1);
    /* Borrow the root record's ownership from TLS so a host thread that
     * exits without clearing the binding still releases its reference. */
    keel_task_envelope_64b_t* owner = active_envelope;
    if (!owner) owner = &thread_root()->envelope;
    keel_task_envelope_release(owner);
    owner->retry_budget_ptr.counter = &budget->remaining;
    if (!active_envelope) thread_envelope.retry_budget_ptr = owner->retry_budget_ptr;
    return true;
}

void keel_task_clear_retry_budget(void) {
    if (active_envelope) {
        keel_task_envelope_release(active_envelope);
    } else if (thread_envelope.retry_budget_ptr.counter) {
        thread_envelope.retry_budget_ptr.address = 0;
        keel_task_envelope_release(&thread_root()->envelope);
    }
}

bool keel_task_debit_retry_budget(void) {
    _Atomic uint64_t* counter = current_task_envelope()->retry_budget_ptr.counter;
    if (!counter) return false;
    uint64_t remaining = atomic_load_explicit(counter, memory_order_relaxed);
    while (remaining) {
        if (atomic_compare_exchange_weak_explicit(counter, &remaining, remaining - 1,
                                                  memory_order_relaxed, memory_order_relaxed))
            return true;
    }
    return false;
}

static KEEL_THREAD_LOCAL keel_context_frame_t thread_frame;
static KEEL_THREAD_LOCAL keel_context_frame_t* thread_frame_current;

typedef struct {
    keel_exec_rec_t* caller;
    void* (*fn)(void*);
    void* arg;
    void* result;
} systemstack_request_t;

static KEEL_THREAD_LOCAL keel_machine_ctx_t* native_scheduler;
static KEEL_THREAD_LOCAL systemstack_request_t* systemstack_pending;
static KEEL_THREAD_LOCAL keel_exec_rec_t* systemstack_running;

keel_exec_rec_t* keel_carrier_bound(void) { return bound_rec; }

bool keel_carrier_on_coro_stack(void) {
    return bound_rec && bound_rec->coroutine && bound_rec != systemstack_running;
}

static void* carrier_systemstack_invoke(void* (*fn)(void*), void* arg) {
    uint32_t previous = keel_heartbeat_systemstack(1);
    void* result = fn(arg);
    (void)keel_heartbeat_systemstack(previous);
    return result;
}

void* keel_carrier_call_on_native_stack(void* (*fn)(void*), void* arg) {
    if (!keel_carrier_on_coro_stack()) return carrier_systemstack_invoke(fn, arg);
    if (!native_scheduler || systemstack_pending) abort();
    keel_exec_rec_t* rec = bound_rec;
    systemstack_request_t request = {rec, fn, arg, NULL};
    systemstack_pending = &request;
    keel_stack_switch(&rec->machine, native_scheduler, false);
    return request.result;
}

keel_cleanup_node_t** keel_carrier_cleanup_slot(keel_exec_rec_t* rec) {
    return &rec->cleanup_top;
}

static keel_exec_rec_t* exec_alloc(bool coroutine, keel_exec_rec_t* rec) {
    if (rec) {
        keel_scope_stacks_t* scopes = rec->scopes;
        memset(rec, 0, offsetof(keel_exec_rec_t, gate));
        rec->scopes = scopes;
        if (scopes) memset(scopes, 0, offsetof(keel_scope_stacks_t, legacy_mem));
    } else {
        rec = keel_task_aligned_alloc(sizeof(*rec));
        if (!rec) return NULL;
        memset(rec, 0, sizeof(*rec));
        if (!keel_os_mutex_init(&rec->gate)) {
            keel_task_aligned_free(rec);
            return NULL;
        }
        if (!coroutine && !keel_os_cond_init(&rec->thread_cond)) {
            keel_os_mutex_destroy(&rec->gate);
            keel_task_aligned_free(rec);
            return NULL;
        }
    }
    atomic_init(&rec->refs, 1);
    atomic_init(&rec->canceled, 0);
    rec->shield_cancel.shielded = true;
    atomic_init(&rec->park_target.available, true);
    rec->coroutine = coroutine;
    rec->phase = coroutine ? KEEL_CARRIER_READY : KEEL_CARRIER_RUNNING;
    rec->frame = &rec->root_frame;
    return rec;
}

void keel_exec_retain(keel_exec_rec_t* rec) {
    atomic_fetch_add_explicit(&rec->refs, 1, memory_order_relaxed);
}

void keel_exec_release(keel_exec_rec_t* rec) {
    if (atomic_fetch_sub_explicit(&rec->refs, 1, memory_order_acq_rel) != 1) return;
    if (!rec->coroutine) keel_os_cond_destroy(&rec->thread_cond);
    keel_os_mutex_destroy(&rec->gate);
    free(rec->scopes);
    keel_cancel_owner_release(rec->inherited_cancel);
    keel_task_local_release(rec->task_local);
    keel_task_causal_clear_admissions(&rec->causal);
    keel_task_envelope_release(&rec->envelope);
    keel_task_aligned_free(rec);
}

keel_scope_stacks_t* keel_carrier_scopes(keel_exec_rec_t* rec) {
    if (!rec->scopes) {
        keel_scope_stacks_t* scopes = malloc(sizeof(*scopes));
        if (!scopes) keel_rt_fatal_trap("out of memory allocating task evidence stacks");
        /* Scope lookups only need the heads and depths. Legacy pushes
         * initialize their own entries, so leave unused pages untouched. */
        memset(scopes, 0, offsetof(keel_scope_stacks_t, legacy_mem));
        rec->scopes = scopes;
    }
    return rec->scopes;
}
keel_isolation_state_t* keel_carrier_isolation(keel_exec_rec_t* rec) { return &rec->isolation; }

static void target_retain(keel_wake_target_t* target) {
    atomic_fetch_add_explicit(&target->refs, 1, memory_order_relaxed);
}

static void target_release(keel_wake_target_t* target) {
    if (atomic_fetch_sub_explicit(&target->refs, 1, memory_order_acq_rel) != 1) return;
    keel_exec_rec_t* carrier = target->carrier;
    if (target->heap_allocated) {
        free(target);
    } else {
        atomic_store_explicit(&target->available, true, memory_order_release);
    }
    keel_exec_release(carrier);
}

static bool episode_matches(const keel_exec_rec_t* rec, const keel_wake_target_t* target) {
    return rec->episode == target && rec->episode_id == target->episode_id;
}

static void notify_target(keel_wake_target_t* target, bool timeout) {
    keel_exec_rec_t* rec = target->carrier;
    bool enqueue = false;
    keel_os_mutex_lock(&rec->gate);
    if (episode_matches(rec, target)) {
        if (!timeout && rec->phase == KEEL_CARRIER_PARKING) {
            rec->pending_wake = true;
        } else if (rec->phase == KEEL_CARRIER_PARKED) {
            rec->phase = KEEL_CARRIER_READY;
            rec->pending_wake = !timeout;
            if (rec->coroutine) {
                if (rec->deadline_ns) rec->scheduler_ops->deadline_remove(rec->owner, target);
                enqueue = true;
            } else {
                keel_os_cond_signal(&rec->thread_cond);
            }
        }
    }
    keel_os_mutex_unlock(&rec->gate);
    if (enqueue) rec->scheduler_ops->ready(rec->owner, rec);
}

keel_exec_rec_t* keel_task_current_exec(void) { return bound_rec; }

uint64_t keel_carrier_current_owner_id(void) {
    static _Atomic uint64_t next_id = 1;
    uint64_t* id = &current_task_envelope()->task_id_gen;
    /* Each task lease receives a fresh identity even when its record is reused. */
    if (*id == 0) *id = atomic_fetch_add_explicit(&next_id, 1, memory_order_relaxed);
    return *id;
}

keel_exec_rec_t* keel_task_interruptible_exec(void) {
    keel_exec_rec_t* rec = bound_rec;
    return rec && !rec->cancel_shield_depth ? rec : NULL;
}

bool keel_task_exec_canceled(const keel_exec_rec_t* rec) {
    return rec && atomic_load_explicit(&rec->canceled, memory_order_acquire) != 0;
}

bool keel_task_is_canceled(void) {
    return keel_task_exec_canceled(keel_task_interruptible_exec());
}

void keel_task_cancel_exec(keel_exec_rec_t* rec) {
    if (!rec) return;
    /* Retain the record across the wake and subscriber scan: once canceled or
     * woken, the task may finish and release the scheduler's reference before
     * keel_cancel_notify_task inspects rec->task_cancel. */
    keel_exec_retain(rec);
    if (atomic_exchange_explicit(&rec->canceled, 1, memory_order_acq_rel)) {
        keel_exec_release(rec);
        return;
    }

    keel_os_mutex_lock(&rec->gate);
    keel_wake_target_t* target = rec->interruptible_park ? rec->episode : NULL;
    if (target) target_retain(target);
    keel_os_mutex_unlock(&rec->gate);
    if (target) {
        notify_target(target, false);
        target_release(target);
    }
    /* Raw I/O park resumes only after the resource-specific callback retires
     * its registration. Notify subscribers even when the task token is set. */
    keel_cancel_notify_task(rec, &rec->task_cancel);
    keel_exec_release(rec);
}

void keel_task_cancel_current(void) { keel_task_cancel_exec(bound_rec); }

keel_cancel_shield_state_t keel_task_shield_state(void) {
    keel_exec_rec_t* rec = bound_rec;
    return rec ? (keel_cancel_shield_state_t){rec->cancel_shield_deadline, rec->cancel_shield_depth}
               : (keel_cancel_shield_state_t){0};
}

void keel_task_restore_shield(keel_cancel_shield_state_t state) {
    keel_exec_rec_t* rec = bound_rec;
    if (!rec) return;
    rec->cancel_shield_depth = state.depth;
    rec->cancel_shield_deadline = state.deadline_ns;
    rec->shield_cancel.deadline_ns = state.deadline_ns > INT64_MAX ? INT64_MAX : (int64_t)state.deadline_ns;
}

uint64_t keel_cancel_shield_enter(uint64_t timeout_ns) {
    keel_cancel_shield_state_t state = keel_task_shield_state();
    if (!bound_rec) return 0;
    if (state.depth == UINT32_MAX) keel_rt_fatal_trap("cancel shield nesting overflow");
    uint64_t previous = state.deadline_ns;
    uint64_t now = keel_monotonic_now_ns();
    uint64_t deadline = timeout_ns > UINT64_MAX - now ? UINT64_MAX : now + timeout_ns;
    if (!previous || deadline < previous) state.deadline_ns = deadline ? deadline : 1;
    ++state.depth;
    keel_task_restore_shield(state);
    return previous;
}

void keel_cancel_shield_leave(uint64_t prev_deadline_ns) {
    keel_cancel_shield_state_t state = keel_task_shield_state();
    if (!bound_rec) return;
    if (!state.depth) keel_rt_fatal_trap("cancel shield leave without enter");
    keel_task_restore_shield((keel_cancel_shield_state_t){prev_deadline_ns, state.depth - 1});
}

keel_cancel_state_t* keel_task_ambient_cancel(void) {
    return bound_rec && bound_rec->cancel_shield_depth ? NULL : keel_current_frame()->cancel_state;
}

uint64_t keel_task_deadline_ns(void) {
    const keel_cancel_state_t* cancel = keel_task_io_cancel();
    return cancel && cancel->deadline_ns > 0 ? (uint64_t)cancel->deadline_ns : 0;
}

keel_cancel_state_t* keel_task_io_cancel(void) {
    keel_exec_rec_t* rec = bound_rec;
    if (rec && rec->cancel_shield_depth) return &rec->shield_cancel;
    keel_cancel_state_t* inherited = keel_current_frame()->cancel_state;
    return inherited ? inherited : rec ? &rec->task_cancel : NULL;
}

static void target_wake(keel_wake_target_t* target) { notify_target(target, false); }

static const keel_wake_ops_t episode_ops = {target_retain, target_release, target_wake};

void keel_waker_retain(keel_carrier_waker_t waker) {
    if (waker.target) waker.ops->retain(waker.target);
}
void keel_waker_release(keel_carrier_waker_t waker) {
    if (waker.target) waker.ops->release(waker.target);
}
void keel_waker_wake(keel_carrier_waker_t waker) {
    if (waker.target) waker.ops->wake(waker.target);
}

void keel_deadline_insert(keel_deadline_queue_t* queue, keel_wake_target_t* target, uint64_t deadline_ns) {
    keel_wake_target_t** link = &queue->head;
    keel_wake_target_t* prev = NULL;
    while (*link && (*link)->deadline_ns <= deadline_ns) {
        prev = *link;
        link = &prev->timer_next;
    }
    target_retain(target);
    target->deadline_ns = deadline_ns;
    target->timer_queue = queue;
    target->timer_prev = prev;
    target->timer_next = *link;
    if (*link) (*link)->timer_prev = target;
    *link = target;
}

static void deadline_unlink(keel_deadline_queue_t* queue, keel_wake_target_t* target) {
    if (target->timer_prev) target->timer_prev->timer_next = target->timer_next;
    else queue->head = target->timer_next;
    if (target->timer_next) target->timer_next->timer_prev = target->timer_prev;
    target->timer_prev = target->timer_next = NULL;
    target->timer_queue = NULL;
}

bool keel_deadline_remove(keel_deadline_queue_t* queue, keel_wake_target_t* target) {
    if (target->timer_queue != queue) return false;
    deadline_unlink(queue, target);
    target_release(target);
    return true;
}

uint64_t keel_deadline_next(const keel_deadline_queue_t* queue) {
    return queue->head ? queue->head->deadline_ns : 0;
}

keel_wake_target_t* keel_deadline_pop(keel_deadline_queue_t* queue, uint64_t now_ns) {
    keel_wake_target_t* target = queue->head;
    if (!target || target->deadline_ns > now_ns) return NULL;
    deadline_unlink(queue, target);
    return target;
}

void keel_deadline_deliver(keel_wake_target_t* target) {
    notify_target(target, true);
    target_release(target);
}

static keel_carrier_waker_t carrier_arm(keel_exec_rec_t* rec) {
    keel_os_mutex_lock(&rec->gate);
    if (rec->phase != KEEL_CARRIER_RUNNING || rec->episode) {
        keel_os_mutex_unlock(&rec->gate);
        return (keel_carrier_waker_t){0};
    }
    keel_wake_target_t* target;
    if (atomic_exchange_explicit(&rec->park_target.available, false,
                                 memory_order_acquire)) {
        target = &rec->park_target;
        target->heap_allocated = false;
    } else {
        target = calloc(1, sizeof(*target));
        if (!target) {
            keel_os_mutex_unlock(&rec->gate);
            return (keel_carrier_waker_t){0};
        }
        target->heap_allocated = true;
        atomic_init(&target->available, false);
    }
    atomic_init(&target->refs, 2); /* Waiter and armed carrier. */
    target->timer_queue = NULL;
    target->timer_prev = NULL;
    target->timer_next = NULL;
    target->deadline_ns = 0;
    keel_exec_retain(rec);
    target->carrier = rec;
    target->episode_id = ++rec->episode_id;
    rec->episode = target;
    rec->phase = KEEL_CARRIER_PARKING;
    rec->pending_wake = false;
    rec->deadline_ns = 0;
    keel_os_mutex_unlock(&rec->gate);
    return (keel_carrier_waker_t){target, &episode_ops};
}

static bool carrier_park_mode(keel_exec_rec_t* rec, keel_carrier_waker_t waker,
                               uint64_t deadline_ns, bool interruptible) {
    if (waker.ops != &episode_ops || waker.target->carrier != rec) return false;
    if (keel_trap_policy_active()) keel_rt_fatal_trap("ErrorManager.decide cannot suspend");
    keel_os_mutex_lock(&rec->gate);
    if (!episode_matches(rec, waker.target) || rec->phase != KEEL_CARRIER_PARKING) {
        keel_os_mutex_unlock(&rec->gate);
        return false;
    }
    if (interruptible) {
        if (!rec->cancel_shield_depth && keel_task_exec_canceled(rec)) {
            rec->phase = KEEL_CARRIER_RUNNING;
            keel_os_mutex_unlock(&rec->gate);
            return false;
        }
        uint64_t shield_deadline = rec->cancel_shield_deadline;
        if (shield_deadline && (!deadline_ns || shield_deadline < deadline_ns)) {
            deadline_ns = shield_deadline;
        }
        rec->interruptible_park = !rec->cancel_shield_depth;
    }
    if (!rec->pending_wake && (!deadline_ns || keel_monotonic_now_ns() < deadline_ns)) {
        if (rec == systemstack_running) {
            keel_os_mutex_unlock(&rec->gate);
            keel_rt_fatal_trap("systemstack callback cannot suspend");
        }
        rec->deadline_ns = deadline_ns;
        if (rec->observer || rec->coroutine) {
            keel_os_mutex_unlock(&rec->gate);
            if (rec->observer) rec->observer(rec->observer_arg, KEEL_SWITCH_BEFORE_PARK);
            if (rec->coroutine) keel_stack_switch(&rec->machine, rec->scheduler, false);
            keel_os_mutex_lock(&rec->gate);
        }
        if (!rec->coroutine && !rec->pending_wake) {
            rec->phase = KEEL_CARRIER_PARKED;
            while (rec->phase == KEEL_CARRIER_PARKED &&
                   keel_os_cond_wait(&rec->thread_cond, &rec->gate, deadline_ns)) {
                /* Spurious wakes only recheck the phase. */
            }
        }
    }
    bool notified = rec->pending_wake;
    rec->interruptible_park = false;
    rec->phase = KEEL_CARRIER_RUNNING;
    keel_os_mutex_unlock(&rec->gate);
    return notified;
}

static bool carrier_park(keel_exec_rec_t* rec, keel_carrier_waker_t waker, uint64_t deadline_ns) {
    return carrier_park_mode(rec, waker, deadline_ns, false);
}

static void carrier_disarm(keel_exec_rec_t* rec, keel_carrier_waker_t waker) {
    if (waker.ops != &episode_ops || waker.target->carrier != rec) return;
    keel_os_mutex_lock(&rec->gate);
    bool armed = episode_matches(rec, waker.target);
    if (armed) {
        rec->episode = NULL;
        rec->phase = KEEL_CARRIER_RUNNING;
    }
    keel_os_mutex_unlock(&rec->gate);
    if (armed) target_release(waker.target);
}

static keel_context_frame_t** carrier_frame_slot(keel_exec_rec_t* rec) {
    if (bound_rec) return &rec->frame;
    if (!thread_frame_current) thread_frame_current = &thread_frame;
    return &thread_frame_current;
}

static const keel_carrier_hooks_t thread_hooks = {
    carrier_arm, carrier_park, carrier_disarm, carrier_frame_slot, false,
};
static const keel_carrier_hooks_t coro_hooks = {
    carrier_arm, carrier_park, carrier_disarm, carrier_frame_slot, true,
};

static void mark_done(keel_exec_rec_t* rec) {
    keel_os_mutex_lock(&rec->gate);
    keel_wake_target_t* armed = rec->episode;
    rec->episode = NULL;
    rec->phase = KEEL_CARRIER_DONE;
    keel_os_mutex_unlock(&rec->gate);
    if (armed) target_release(armed);
}

static void root_dispose(void* arg) {
    keel_exec_rec_t* rec = arg;
    if (thread_envelope.retry_budget_ptr.counter == rec->envelope.retry_budget_ptr.counter)
        thread_envelope.retry_budget_ptr.address = 0;
    mark_done(rec);
    keel_exec_release(rec);
}

#if defined(_WIN32)
static INIT_ONCE root_once = INIT_ONCE_STATIC_INIT;
static DWORD root_key;

static void CALLBACK root_destructor(void* arg) { root_dispose(arg); }
static BOOL CALLBACK root_init(PINIT_ONCE once, PVOID param, PVOID* ctx) {
    (void)once;
    (void)param;
    (void)ctx;
    root_key = FlsAlloc(root_destructor);
    return root_key != FLS_OUT_OF_INDEXES;
}

static keel_exec_rec_t* thread_root_get(bool create) {
    if (!InitOnceExecuteOnce(&root_once, root_init, NULL, NULL)) abort();
    keel_exec_rec_t* rec = FlsGetValue(root_key);
    if (!rec && create) {
        rec = exec_alloc(false, NULL);
        if (!rec || !FlsSetValue(root_key, rec)) abort();
    }
    return rec;
}
#else
static pthread_once_t root_once = PTHREAD_ONCE_INIT;
static pthread_key_t root_key;

static void root_init(void) {
    if (pthread_key_create(&root_key, root_dispose)) abort();
}

static keel_exec_rec_t* thread_root_get(bool create) {
    if (pthread_once(&root_once, root_init)) abort();
    keel_exec_rec_t* rec = pthread_getspecific(root_key);
    if (!rec && create) {
        rec = exec_alloc(false, NULL);
        if (!rec || pthread_setspecific(root_key, rec)) abort();
    }
    return rec;
}
#endif

static keel_exec_rec_t* thread_root(void) { return thread_root_get(true); }

keel_task_causal_slot_t* keel_carrier_thread_causal_slot(bool create) {
    /* The thread root owns admissions made outside a managed task. */
    keel_exec_rec_t* root = thread_root_get(create);
    return root ? &root->causal : NULL;
}

keel_current_carrier_t keel_current_carrier(void) {
    keel_exec_rec_t* rec = bound_rec;
    if (!rec) rec = thread_root();
    return (keel_current_carrier_t){rec, rec->coroutine ? &coro_hooks : &thread_hooks};
}

keel_context_frame_t** keel_current_frame_slot(void) {
    return carrier_frame_slot(bound_rec);
}

keel_context_frame_t* keel_current_frame(void) { return *keel_current_frame_slot(); }

keel_carrier_waker_t keel_coro_arm_waker(void) {
    keel_current_carrier_t current = keel_current_carrier();
    return current.hooks->arm(current.carrier);
}

bool keel_coro_park_with_waker(keel_carrier_waker_t waker, uint64_t deadline_ns) {
    if (!waker.target) return false;
    keel_current_carrier_t current = keel_current_carrier();
    return current.hooks->park(current.carrier, waker, deadline_ns);
}

bool keel_coro_park_interruptible(keel_carrier_waker_t waker, uint64_t deadline_ns) {
    if (!waker.target) return false;
    keel_current_carrier_t current = keel_current_carrier();
    /* A parked coroutine can resume on another worker. Keep its task record
     * across the switch so cancellation does not depend on worker TLS. */
    keel_exec_rec_t* task = keel_task_interruptible_exec();
    bool notified = carrier_park_mode(current.carrier, waker, deadline_ns, true);
    return notified && !keel_task_exec_canceled(task);
}

void keel_coro_disarm_waker(keel_carrier_waker_t waker) {
    if (!waker.target) return;
    keel_current_carrier_t current = keel_current_carrier();
    current.hooks->disarm(current.carrier, waker);
}

/* The native ABI owns synchronization object sizes and the process slot.
 * The language runtime publishes and owns the slot's contents. */
_Atomic size_t* keel_os_sync_storage(void) {
    static _Atomic size_t slot;
    return &slot;
}

keel_os_mutex_t* keel_os_mutex_create(void) {
    keel_os_mutex_t* mutex = malloc(sizeof(*mutex));
    if (mutex && !keel_os_mutex_init(mutex)) { free(mutex); return NULL; }
    return mutex;
}

void keel_os_mutex_delete(keel_os_mutex_t* mutex) {
    keel_os_mutex_destroy(mutex);
    free(mutex);
}

keel_os_cond_t* keel_os_cond_create(void) {
    keel_os_cond_t* cond = malloc(sizeof(*cond));
    if (cond && !keel_os_cond_init(cond)) { free(cond); return NULL; }
    return cond;
}

void keel_carrier_spin_yield(void) { keel_wait_spin_yield(); }

int32_t keel_obs_holder_snapshot(const void* lock, uint64_t waiter, uint32_t site, uint64_t owner) {
#if defined(__linux__)
    if (keel_obs_flight_lock_wait && keel_obs_flight_lock_tracking && keel_obs_flight_lock_tracking())
        if (!keel_obs_flight_lock_wait(lock, waiter, site, &owner)) return -1;
#else
    (void)lock; (void)site;
#endif
    return owner != 0 && owner == waiter;
}

void keel_obs_holder_release(const void* lock) {
#if defined(__linux__)
    (void)keel_obs_holder_snapshot(lock, 0, 0, 0);
#else
    (void)lock;
#endif
}

static _Thread_local keel_wait_obs_sink_t wait_obs_sink;
static _Thread_local void* wait_obs_context;

void keel_wait_obs_set_thread_sink(keel_wait_obs_sink_t sink, void* context) {
    wait_obs_context = context;
    wait_obs_sink = sink;
}

void keel_wait_obs_emit(uint16_t kind, keel_wait_identity_t identity) {
    if (wait_obs_sink) {
        wait_obs_sink(wait_obs_context, kind, identity);
        return;
    }
#if defined(__linux__)
    flight_publish_wait(kind, identity);
#endif
}

uint64_t keel_wait_next_token(void) {
    static _Atomic uint64_t next = 1;
    uint64_t token = atomic_fetch_add_explicit(&next, 1, memory_order_relaxed);
    if (!token) keel_rt_fatal_trap("wait token exhausted");
    return token;
}

bool keel_wait_op_init(keel_wait_op_t* op) {
    keel_wait_op_reset(op);
    op->waker = keel_coro_arm_waker();
    if (op->waker.target) return true;
    keel_wait_gate_destroy(&op->gate);
    return false;
}

void keel_wait_op_destroy(keel_wait_op_t* op) {
    keel_coro_disarm_waker(op->waker);
    keel_waker_release(op->waker);
    keel_wait_gate_destroy(&op->gate);
}

bool keel_sched_obs_begin_resource_wait(uint16_t wait_kind, const void* resource);
void keel_sched_obs_end_resource_wait(void);

bool keel_wait_op_begin_park(keel_wait_op_t* op) {
    if (keel_wait_core_park(&op->core, 0, op->token, 0) != KEEL_WAIT_CORE_PARKED) return false;
    keel_wait_obs_emit(KEEL_WAIT_OBS_PARK, (keel_wait_identity_t){.wait_token = op->token});
    return true;
}

/* Read under the carrier gate or after retirement publishes the result. */
keel_wait_outcome_t keel_wait_op_outcome(keel_wait_op_t* op) {
    switch (keel_wait_core_state(&op->core, 0, op->token, 0)) {
    case KEEL_WAIT_CORE_IDLE:
    case KEEL_WAIT_CORE_PARKED: return KEEL_WAIT_PENDING;
    case KEEL_WAIT_CORE_COMPLETED: return op->completed_outcome;
    case KEEL_WAIT_CORE_TIMED_OUT: return KEEL_WAIT_TIMED_OUT;
    case KEEL_WAIT_CORE_CANCELED: return KEEL_WAIT_CANCELED;
    default: keel_rt_fatal_trap("invalid carrier wait identity");
    }
    return KEEL_WAIT_CLOSED;
}

keel_wait_outcome_t keel_wait_op_park_resource(keel_wait_op_t* op, uint64_t deadline_ns,
                                                 bool interruptible, uint16_t kind,
                                                 const void* resource) {
    bool parking = keel_wait_op_begin_park(op);
    bool observed = parking && kind && keel_sched_obs_begin_resource_wait(kind, resource);
    keel_exec_rec_t* task = parking && interruptible ? keel_task_interruptible_exec() : NULL;
    bool notified = parking && (interruptible
        ? keel_coro_park_interruptible(op->waker, deadline_ns)
        : keel_coro_park_with_waker(op->waker, deadline_ns));
    /* A wake can arrive before the carrier switches out. It still resolves
     * the arm, even when the scheduler's READY callback never runs. */
    if (observed) keel_sched_obs_end_resource_wait();

    keel_wait_gate_lock(&op->gate);
    if (parking && !notified) {
        int32_t terminal = keel_task_exec_canceled(task)
            ? KEEL_WAIT_CORE_CANCELED : KEEL_WAIT_CORE_TIMED_OUT;
        keel_wait_core_settle(&op->core, 0, op->token, 0, terminal);
    }
    keel_wait_outcome_t outcome = keel_wait_op_outcome(op);
    keel_wait_gate_unlock(&op->gate);
    return outcome;
}

keel_wait_outcome_t keel_wait_op_park(keel_wait_op_t* op, uint64_t deadline_ns) {
    return keel_wait_op_park_resource(op, deadline_ns, true, 0, NULL);
}

keel_carrier_waker_t keel_wait_op_claim_locked(keel_wait_op_t* op, keel_wait_outcome_t outcome,
                                               size_t arm_index, uintptr_t result) {
    int32_t terminal;
    switch (outcome) {
    case KEEL_WAIT_PENDING: return (keel_carrier_waker_t){0};
    case KEEL_WAIT_CANCELED: terminal = KEEL_WAIT_CORE_CANCELED; break;
    case KEEL_WAIT_TIMED_OUT: terminal = KEEL_WAIT_CORE_TIMED_OUT; break;
    default: terminal = KEEL_WAIT_CORE_COMPLETED; break;
    }
    if (!keel_wait_core_settle(&op->core, 0, op->token, 0, terminal))
        return (keel_carrier_waker_t){0};
    op->winning_arm = arm_index;
    op->result = result;
    if (terminal == KEEL_WAIT_CORE_COMPLETED) op->completed_outcome = outcome;
    keel_waker_retain(op->waker);
    return op->waker;
}

bool keel_wait_op_try_complete(keel_wait_op_t* op, keel_wait_outcome_t outcome,
                               size_t arm_index, uintptr_t result) {
    keel_wait_gate_lock(&op->gate);
    keel_carrier_waker_t notification = keel_wait_op_claim_locked(op, outcome, arm_index, result);
    keel_wait_gate_unlock(&op->gate);
    bool won = notification.target != NULL;
    keel_waker_wake(notification);
    keel_waker_release(notification);
    return won;
}

void keel_carrier_wait_queue_init(keel_carrier_wait_queue_t* queue) {
    *queue = (keel_carrier_wait_queue_t){0};
}

void keel_carrier_wait_queue_push(keel_carrier_wait_queue_t* queue, keel_carrier_wait_node_t* node) {
    if (node->queue) abort();
    atomic_store_explicit(&node->done, 0, memory_order_relaxed);
    node->queue = queue;
    node->prev = queue->tail;
    node->next = NULL;
    if (queue->tail) queue->tail->next = node;
    else queue->head = node;
    queue->tail = node;
    ++queue->count;
}

bool keel_carrier_wait_queue_remove(keel_carrier_wait_queue_t* queue, keel_carrier_wait_node_t* node) {
    if (node->queue != queue) return false;
    if (node->prev) node->prev->next = node->next;
    else queue->head = node->next;
    if (node->next) node->next->prev = node->prev;
    else queue->tail = node->prev;
    node->prev = node->next = NULL;
    node->queue = NULL;
    --queue->count;
    return true;
}

static keel_exec_rec_t* exec_create(bool coroutine, keel_coro_fn_t fn, void* arg,
                                   keel_exec_rec_t* recycled) {
    keel_exec_rec_t* rec = exec_alloc(coroutine, recycled);
    if (!rec) return NULL;
    rec->envelope = keel_task_envelope_inherit(current_task_envelope());
    rec->task_local = keel_task_local_retain(*keel_task_local_current());
    rec->machine.coro.fn = fn;
    rec->machine.coro.arg = arg;
    const keel_context_frame_t* parent = keel_current_frame();
    rec->root_frame = *parent;
    rec->inherited_cancel = keel_cancel_owner_retain(parent->cancel_state);
    // A virtual thread can start after the parent's scoped arena is disposed.
    if (coroutine) rec->root_frame.mem_mgr = NULL;
    rec->root_frame.shared_write_lock_depth = 0;
    return rec;
}

bool keel_exec_cache_init(keel_exec_cache_t* cache) {
    cache->head = NULL;
    return keel_os_mutex_init(&cache->gate);
}

void keel_exec_cache_destroy(keel_exec_cache_t* cache) {
    keel_os_mutex_destroy(&cache->gate);
}

keel_exec_rec_t* keel_exec_create(keel_coro_fn_t fn, void* arg, keel_stack_pool_t* pool,
                                        keel_exec_cache_t* cache) {
    keel_exec_rec_t* recycled = NULL;
    if (cache && keel_stack_can_cache_locally(pool)) {
        keel_os_mutex_lock(&cache->gate);
        recycled = cache->head;
        if (recycled) {
            cache->head = recycled->cache_next;
            if (pool) {
                atomic_fetch_sub_explicit(&pool->carrier_cached, 1, memory_order_relaxed);
                atomic_fetch_add_explicit(&pool->carrier_reused, 1, memory_order_relaxed);
            }
        }
        keel_os_mutex_unlock(&cache->gate);
        if (recycled) recycled->cache_next = NULL;
    }
    keel_stack_t* stack = recycled ? recycled->stack : keel_stack_acquire(pool);
    if (!stack) return NULL;
    keel_exec_rec_t* rec = exec_create(true, fn, arg, recycled);
    if (!rec) {
        keel_stack_release(pool, stack);
        return NULL;
    }
    rec->pool = pool;
    rec->stack = stack;
    keel_stack_prepare(stack, &rec->machine);
    return rec;
}

keel_exec_rec_t* keel_exec_create_deferred(keel_coro_fn_t fn, void* arg, keel_stack_pool_t* pool) {
    keel_exec_rec_t* rec = exec_create(true, fn, arg, NULL);
    if (!rec) return NULL;
    rec->pool = pool;
    rec->freeze_eligible = true;
    rec->stack = NULL;
    return rec;
}

void keel_exec_bind_shared(keel_exec_rec_t* rec, keel_stack_t* stack, void* home, bool worker_home) {
    rec->home = home;
    rec->home_is_worker = worker_home;
    rec->stack = stack;
    rec->on_shared_stack = true;
    keel_stack_prepare(stack, &rec->machine);
}

bool keel_exec_is_frozen(const keel_exec_rec_t* rec) { return rec && rec->frozen; }
bool keel_exec_on_shared_stack(const keel_exec_rec_t* rec) { return rec && rec->on_shared_stack; }
int32_t keel_exec_freeze_pin_depth(const keel_exec_rec_t* rec) { return rec ? rec->freeze_pin_depth : 0; }
void* keel_exec_home(const keel_exec_rec_t* rec) { return rec ? rec->home : NULL; }
bool keel_exec_home_is_worker(const keel_exec_rec_t* rec) { return rec && rec->home_is_worker; }
bool keel_exec_freezable(const keel_exec_rec_t* rec) { return rec && rec->freeze_eligible; }
keel_stack_t* keel_exec_stack(const keel_exec_rec_t* rec) { return rec ? rec->stack : NULL; }

void keel_exec_promote(keel_exec_rec_t* rec) {
    if (!rec || !rec->on_shared_stack) return;
    /* The running frames stay at the same virtual addresses; only ownership
     * changes, so no copy or pointer fixup is needed. */
    rec->on_shared_stack = false;
}

bool keel_exec_thaw(keel_exec_rec_t* rec, keel_stack_t* stack) {
    if (!rec || !rec->frozen || !stack || rec->frozen_stack != stack) return false;
    memcpy(rec->frozen_base, rec->frozen_buf, rec->frozen_bytes);
    free(rec->frozen_buf);
    size_t bytes = rec->frozen_bytes;
    rec->frozen_buf = NULL;
    rec->frozen_bytes = 0;
    rec->frozen = false;
    rec->stack = stack;
    rec->on_shared_stack = true;
    keel_stack_attach(stack, &rec->machine);
    keel_stack_pool_note_thaw(rec->pool, bytes);
    return true;
}

void keel_exec_attach(keel_exec_rec_t* rec, void* owner, const keel_exec_scheduler_ops_t* ops) {
    rec->owner = owner;
    rec->scheduler_ops = ops;
}

keel_coro_t* keel_exec_legacy_coro(keel_exec_rec_t* rec) { return &rec->machine.coro; }
keel_exec_rec_t* keel_exec_from_legacy_coro(keel_coro_t* coro) { return (keel_exec_rec_t*)coro; }

keel_exec_rec_t* keel_exec_create_thread(keel_coro_fn_t fn, void* arg) {
    return exec_create(false, fn, arg, NULL);
}

void keel_exec_run_thread(keel_exec_rec_t* rec) {
    keel_exec_rec_t* root = bound_rec;
    bound_rec = rec;
    keel_task_envelope_64b_t* previous_envelope = keel_task_envelope_swap(&rec->envelope);
    if (rec->machine.coro.fn) rec->machine.coro.fn(rec->machine.coro.arg);
    keel_task_envelope_swap(previous_envelope);
    bound_rec = root;
    mark_done(rec);
}

void keel_exec_dispose(keel_exec_rec_t* rec) {
    if (rec->coroutine) {
        if (rec->frozen_buf) {
            free(rec->frozen_buf);
            rec->frozen_buf = NULL;
            rec->frozen = false;
        }
        /* A shared fixed-VA stack stays owned by its home worker until the
         * scheduler is destroyed. */
        if (!rec->on_shared_stack && rec->stack) keel_stack_release(rec->pool, rec->stack);
        rec->stack = NULL;
    }
    keel_exec_release(rec);
}

void keel_exec_recycle(keel_exec_rec_t* rec, keel_exec_cache_t* cache) {
    if (!cache || !rec->stack || rec->freeze_eligible || !keel_stack_can_cache_locally(rec->pool) ||
        atomic_load_explicit(&rec->refs, memory_order_acquire) != 1) {
        /* A stale waker may still retain the record after its stack is idle. */
        keel_exec_dispose(rec);
        return;
    }
    keel_task_envelope_release(&rec->envelope);
    keel_task_local_release(rec->task_local);
    keel_task_causal_clear_admissions(&rec->causal);
    rec->task_local = NULL;
    keel_cancel_owner_release(rec->inherited_cancel);
    rec->inherited_cancel = NULL;
    bool full;
    keel_os_mutex_lock(&cache->gate);
    keel_exec_rec_t* head = cache->head;
    full = head && head->cache_depth == KEEL_EXEC_CACHE_CAPACITY;
    if (!full) {
        rec->cache_next = head;
        rec->cache_depth = head ? head->cache_depth + 1 : 1;
        if (rec->pool) atomic_fetch_add_explicit(&rec->pool->carrier_cached, 1, memory_order_relaxed);
        cache->head = rec;
    }
    keel_os_mutex_unlock(&cache->gate);
    if (full) keel_exec_dispose(rec);
}

size_t keel_exec_cache_clear(keel_exec_cache_t* cache) {
    keel_os_mutex_lock(&cache->gate);
    keel_exec_rec_t* rec = cache->head;
    cache->head = NULL;
    keel_os_mutex_unlock(&cache->gate);
    size_t count = 0;
    while (rec) {
        keel_exec_rec_t* next = rec->cache_next;
        rec->cache_next = NULL;
        if (rec->pool) atomic_fetch_sub_explicit(&rec->pool->carrier_cached, 1, memory_order_relaxed);
        keel_stack_release_uncached(rec->pool, rec->stack);
        keel_exec_release(rec);
        rec = next;
        ++count;
    }
    return count;
}

void keel_exec_entry(void) {
    keel_exec_rec_t* rec = bound_rec;
    keel_stack_first_entry(&rec->machine);
    if (rec->machine.coro.fn) rec->machine.coro.fn(rec->machine.coro.arg);
    rec->machine.coro.finished = true;
    keel_stack_switch(&rec->machine, rec->scheduler, true);
    /* Only a pooled Win32 Fiber returns here, on its next lease. */
}

void keel_carrier_copy_stack_bounds(keel_machine_ctx_t* ctx) {
    const keel_machine_ctx_t* active = NULL;
    if (keel_carrier_on_coro_stack()) active = &bound_rec->machine;
    else if (systemstack_running) active = native_scheduler;
    if (active) {
        ctx->stack_bottom = active->stack_bottom;
        ctx->stack_bytes = active->stack_bytes;
        ctx->stack_limit = active->stack_limit;
    }
}

/* Copy the live slice of a parked fixed-VA execution stack into the heap. The
 * caller holds the carrier gate, so no foreign waker can publish the task
 * READY while the copy is in flight. */
static bool freeze_record(keel_exec_rec_t* rec) {
#if KEEL_CORO_FREEZE_SUPPORTED
    if (!rec->stack) return false;
    void* sp = keel_stack_sp(&rec->machine);
    if (!sp) return false;
    uintptr_t low = (uintptr_t)keel_stack_usable_low(rec->stack);
    uintptr_t top = (uintptr_t)keel_stack_usable_top(rec->stack);
    uintptr_t start = (uintptr_t)sp;
#if defined(__x86_64__)
    /* The SysV red zone may hold live locals below the saved stack pointer. */
    const size_t redzone = 128;
#else
    const size_t redzone = 64;
#endif
    start = start > low + redzone ? start - redzone : low;
    start &= ~(uintptr_t)15;
    if (start > top) return false;
    size_t used = (size_t)(top - start);
    if (!used) return false;
    void* copy = malloc(used);
    if (!copy) return false;
    memcpy(copy, (void*)start, used);
    rec->frozen_stack = rec->stack;
    rec->frozen_base = (void*)start;
    rec->frozen_buf = copy;
    rec->frozen_bytes = used;
    rec->frozen = true;
    rec->stack = NULL;
    rec->on_shared_stack = false;
    keel_stack_pool_note_freeze(rec->pool, used);
    return true;
#else
    (void)rec;
    return false;
#endif
}

void keel_carrier_warn_stall(uint64_t started_ns) {
    uint64_t elapsed_ns = keel_monotonic_now_ns() - started_ns;
    if (elapsed_ns > UINT64_C(5000000)) {
        fprintf(stderr, "keel: carrier stalled for %" PRIu64 " ns; consider TaskMgr.offload_cpu\n",
                elapsed_ns);
    }
}

bool keel_exec_dispatch(keel_exec_rec_t* rec, keel_machine_ctx_t* scheduler) {
    keel_os_mutex_lock(&rec->gate);
    if (rec->phase != KEEL_CARRIER_READY) abort();
    rec->phase = KEEL_CARRIER_RUNNING;
    rec->scheduler = scheduler;
    keel_os_mutex_unlock(&rec->gate);

    keel_exec_rec_t* root = bound_rec;
    keel_machine_ctx_t* previous_native = native_scheduler;
    if (scheduler->native_stack) native_scheduler = scheduler;
    bound_rec = rec;
    keel_task_envelope_64b_t* previous_envelope = keel_task_envelope_swap(&rec->envelope);
    keel_stack_switch(scheduler, &rec->machine, false);
    /* The native dispatcher services requests directly, including those
     * from a coroutine nested inside another local scheduler. Keep the
     * task bound and resume it without a READY transition or migration. */
    while (systemstack_pending) {
        systemstack_request_t* request = systemstack_pending;
        systemstack_pending = NULL;
        keel_exec_rec_t* caller = request->caller;
        keel_exec_rec_t* previous_running = systemstack_running;
        systemstack_running = caller;
        /* An unhandled callback trap must stay on the native stack until it
         * terminates. A callback may create its own isolation boundary. */
        struct keel_isolation_frame* boundary = caller->isolation.isolation_top;
        caller->isolation.isolation_top = NULL;
        request->result = carrier_systemstack_invoke(request->fn, request->arg);
        caller->isolation.isolation_top = boundary;
        systemstack_running = previous_running;
        keel_stack_switch(scheduler, &caller->machine, false);
    }
    native_scheduler = previous_native;
    keel_task_envelope_swap(previous_envelope);
    bound_rec = root;
    if (rec->observer) rec->observer(rec->observer_arg, KEEL_SWITCH_AFTER_RETURN);

    if (rec->machine.coro.finished) {
        mark_done(rec);
        return true;
    }

    keel_os_mutex_lock(&rec->gate);
    bool ready = true;
    if (rec->phase == KEEL_CARRIER_PARKING && !rec->pending_wake) {
        if (!rec->deadline_ns || keel_monotonic_now_ns() < rec->deadline_ns) {
            if (rec->freeze_eligible && rec->on_shared_stack && rec->freeze_pin_depth == 0) {
                (void)freeze_record(rec);
            } else if (rec->stack && !rec->on_shared_stack && rec->pool &&
                       rec->pool->reclaim_watermark != KEEL_STACK_RECLAIM_DISABLED) {
                void* sp = keel_stack_sp(&rec->machine);
                size_t pages = keel_stack_reclaim_below_sp(rec->stack, sp);
                if (pages) keel_stack_pool_note_reclaim(rec->pool, pages);
            }
            rec->phase = KEEL_CARRIER_PARKED;
            ready = false;
            if (rec->deadline_ns) {
                rec->scheduler_ops->deadline_add(rec->owner, rec->episode, rec->deadline_ns);
            }
        }
    }
    if (ready) {
        /* A freeze-eligible task may return RUNNING (yield), with a concurrent
         * pending wake, or after its deadline expired. It must not remain on
         * the shared fixed-VA stack while another task can be dispatched over
         * it. Freeze inline before publishing READY; if the copy is impossible
         * the scheduler promotes it off *shared instead. */
        if (rec->freeze_eligible && rec->on_shared_stack && rec->freeze_pin_depth == 0) {
            (void)freeze_record(rec);
        }
        rec->phase = KEEL_CARRIER_READY;
    }
    keel_os_mutex_unlock(&rec->gate);
    if (ready) rec->scheduler_ops->ready(rec->owner, rec);
    return false;
}

void keel_carrier_yield(void) {
    keel_exec_rec_t* rec = bound_rec;
    if (!rec || !rec->coroutine) return;
    if (rec == systemstack_running) keel_rt_fatal_trap("systemstack callback cannot suspend");
    if (keel_trap_policy_active()) keel_rt_fatal_trap("ErrorManager.decide cannot suspend");
    keel_os_mutex_lock(&rec->gate);
    bool running = rec->phase == KEEL_CARRIER_RUNNING;
    keel_os_mutex_unlock(&rec->gate);
    if (running) keel_stack_switch(&rec->machine, rec->scheduler, false);
}

void keel_carrier_set_switch_observer(keel_switch_observer_t observer, void* arg) {
    keel_exec_rec_t* rec = keel_current_carrier().carrier;
    rec->observer = observer;
    rec->observer_arg = arg;
}

bool keel_carrier_is_coroutine(void) {
    return bound_rec && bound_rec->coroutine;
}

bool keel_carrier_may_freeze(void) {
    keel_exec_rec_t* rec = bound_rec;
    return rec && rec->coroutine && rec->freeze_eligible;
}

void keel_coro_pin_freeze(void) {
    keel_exec_rec_t* rec = bound_rec;
    if (!rec || !rec->coroutine) return;
    ++rec->freeze_pin_depth;
}

void keel_coro_unpin_freeze(void) {
    keel_exec_rec_t* rec = bound_rec;
    if (!rec || !rec->coroutine || rec->freeze_pin_depth <= 0) return;
    --rec->freeze_pin_depth;
}

keel_wait_op_t* keel_carrier_acquire_wait_op(bool* is_inline) {
    *is_inline = false;
    keel_exec_rec_t* rec = bound_rec;
    keel_wait_op_t* op;
    if (rec && rec->coroutine && !rec->inline_wait_op_used) {
        rec->inline_wait_op_used = true;
        op = &rec->inline_wait_op;
        *is_inline = true;
    } else {
        op = calloc(1, sizeof(*op));
        if (!op) return NULL;
    }
    if (!keel_wait_op_init(op)) {
        if (*is_inline) rec->inline_wait_op_used = false;
        else free(op);
        return NULL;
    }
    return op;
}

void keel_carrier_release_wait_op(keel_wait_op_t* op, bool is_inline) {
    if (!op) return;
    keel_wait_op_destroy(op);
    if (is_inline) {
        keel_exec_rec_t* rec = bound_rec;
        if (rec && op == &rec->inline_wait_op) rec->inline_wait_op_used = false;
    } else {
        free(op);
    }
}

keel_carrier_wait_node_t* keel_carrier_inline_wait_node(void) {
    keel_exec_rec_t* rec = bound_rec;
    if (!rec || !rec->coroutine) return NULL;
    keel_carrier_wait_node_t* node = &rec->inline_wait_node;
    *node = (keel_carrier_wait_node_t){0};
    return node;
}

keel_carrier_phase_t keel_carrier_waker_phase(keel_carrier_waker_t waker) {
    if (waker.ops != &episode_ops) return KEEL_CARRIER_DONE;
    keel_exec_rec_t* rec = waker.target->carrier;
    keel_os_mutex_lock(&rec->gate);
    keel_carrier_phase_t phase = episode_matches(rec, waker.target) ? rec->phase : KEEL_CARRIER_DONE;
    keel_os_mutex_unlock(&rec->gate);
    return phase;
}

#include "log_export.inc"
