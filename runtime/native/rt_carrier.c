#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_conc.h"
#include "kova/runtime/rt_types.h"
#include "rt_causal_internal.h"
#include "rt_sched_park.h"
#include "rt_sched_sync_internal.h"
#include "rt_task_local_internal.h"
#include "rt_stackless_internal.h"
#include "carrier_heartbeat.h"
#include "task_envelope.h"
#include "log_export.h"
#if !defined(KEEL_WASM_MINIMAL)
#include "kova/runtime/rt_debug.h"
#endif

#include <errno.h>
#include <inttypes.h>
#include <limits.h>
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
#include <linux/futex.h>
#include <sys/syscall.h>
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
#define WORKER_STACK_BYTES (32u * 1024u * 1024u)

typedef struct {
    keel_os_thread_fn_t fn;
    void* arg;
    bool worker;
} thread_start_t;

/* A native CPU batch borrows the caller's worker if it already owns one.
 * Ordinary threads and unrelated top-level batches keep independent budgets. */
static KEEL_THREAD_LOCAL bool on_worker;

#if defined(_WIN32)
bool keel_os_mutex_init(keel_os_mutex_t* mutex) { return InitializeCriticalSectionEx(mutex, 0, 0) != 0; }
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
    on_worker = start.worker;
    start.fn(start.arg);
    return 0;
}

static bool thread_start(keel_os_thread_t* thread, keel_os_thread_fn_t fn, void* arg,
                         bool worker) {
    size_t stack_bytes = worker ? WORKER_STACK_BYTES : 0;
    thread_start_t* start = malloc(sizeof(*start));
    if (!start) return false;
    *start = (thread_start_t){fn, arg, worker};
    DWORD flags = stack_bytes ? STACK_SIZE_PARAM_IS_A_RESERVATION : 0;
    *thread = CreateThread(NULL, stack_bytes, thread_entry, start, flags, NULL);
    if (*thread) return true;
    free(start);
    return false;
}

void keel_os_thread_detach(keel_os_thread_t thread) { if (!CloseHandle(thread)) abort(); }
void keel_os_thread_join(keel_os_thread_t thread) {
    if (WaitForSingleObject(thread, INFINITE) != WAIT_OBJECT_0) abort();
    keel_os_thread_detach(thread);
}
static keel_os_thread_id_t raw_os_thread_id(void) { return GetCurrentThreadId(); }
static bool raw_os_thread_equal(keel_os_thread_id_t a, keel_os_thread_id_t b) { return a == b; }
#else
bool keel_os_mutex_init(keel_os_mutex_t* mutex) { return pthread_mutex_init(keel_os_mutex_native(mutex), NULL) == 0; }
void keel_os_mutex_destroy(keel_os_mutex_t* mutex) { if (pthread_mutex_destroy(keel_os_mutex_native(mutex))) abort(); }
void keel_os_mutex_lock(keel_os_mutex_t* mutex) { if (pthread_mutex_lock(keel_os_mutex_native(mutex))) abort(); }
void keel_os_mutex_unlock(keel_os_mutex_t* mutex) { if (pthread_mutex_unlock(keel_os_mutex_native(mutex))) abort(); }
bool keel_os_mutex_trylock(keel_os_mutex_t* mutex) { return pthread_mutex_trylock(keel_os_mutex_native(mutex)) == 0; }

bool keel_os_cond_init(keel_os_cond_t* cond) {
#if defined(__APPLE__)
    return pthread_cond_init(keel_os_cond_native(cond), NULL) == 0;
#else
    /* Pad pthread_condattr_t on Linux: musl uses 4 bytes vs glibc aarch64 8 bytes. */
    union {
        pthread_condattr_t native;
        uint64_t _abi_pad[2];
    } attr_storage;
#if defined(__linux__)
    _Static_assert(sizeof(attr_storage) >= 8,
                   "pthread_condattr_t storage must fit both musl and glibc on Linux");
#endif
    pthread_condattr_t* attr = &attr_storage.native;
    if (pthread_condattr_init(attr)) return false;
    int err = pthread_condattr_setclock(attr, CLOCK_MONOTONIC);
    if (!err) err = pthread_cond_init(keel_os_cond_native(cond), attr);
    pthread_condattr_destroy(attr);
    return err == 0;
#endif
}
void keel_os_cond_destroy(keel_os_cond_t* cond) { if (pthread_cond_destroy(keel_os_cond_native(cond))) abort(); }
void keel_os_cond_signal(keel_os_cond_t* cond) { if (pthread_cond_signal(keel_os_cond_native(cond))) abort(); }
void keel_os_cond_broadcast(keel_os_cond_t* cond) { if (pthread_cond_broadcast(keel_os_cond_native(cond))) abort(); }

uint64_t keel_monotonic_now_ns(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts)) abort();
    return (uint64_t)ts.tv_sec * NS_PER_SEC + (uint64_t)ts.tv_nsec;
}

bool keel_os_cond_wait(keel_os_cond_t* cond, keel_os_mutex_t* mutex, uint64_t deadline_ns) {
    int err;
    if (!deadline_ns) {
        err = pthread_cond_wait(keel_os_cond_native(cond), keel_os_mutex_native(mutex));
    } else {
        uint64_t ns = deadline_ns;
#if defined(__APPLE__)
        uint64_t now = keel_monotonic_now_ns();
        if (now >= deadline_ns) return false;
        ns -= now;
#endif
        struct timespec ts = {(time_t)(ns / NS_PER_SEC), (long)(ns % NS_PER_SEC)};
#if defined(__APPLE__)
        err = pthread_cond_timedwait_relative_np(keel_os_cond_native(cond),
                                                 keel_os_mutex_native(mutex), &ts);
#else
        err = pthread_cond_timedwait(keel_os_cond_native(cond),
                                     keel_os_mutex_native(mutex), &ts);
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
    on_worker = start.worker;
    start.fn(start.arg);
    return NULL;
}

static bool thread_start(keel_os_thread_t* thread, keel_os_thread_fn_t fn, void* arg,
                         bool worker) {
    size_t stack_bytes = worker ? WORKER_STACK_BYTES : 0;
    /* Pad pthread_attr_t on Linux: musl uses 56 bytes vs glibc aarch64 64 bytes. */
    union {
        pthread_attr_t native;
        uint64_t _abi_pad[10];
    } attrs_storage;
#if defined(__linux__)
    _Static_assert(sizeof(attrs_storage) >= 64,
                   "pthread_attr_t storage must fit both musl and glibc on Linux");
#endif
    pthread_attr_t* attrs = &attrs_storage.native;
    if (stack_bytes) {
        if (pthread_attr_init(attrs)) return false;
        if (pthread_attr_setstacksize(attrs, stack_bytes)) {
            pthread_attr_destroy(attrs);
            return false;
        }
    }
    thread_start_t* start = malloc(sizeof(*start));
    bool started = false;
    if (start) {
        *start = (thread_start_t){fn, arg, worker};
        started = pthread_create(thread, stack_bytes ? attrs : NULL, thread_entry, start) == 0;
        if (!started) free(start);
    }
    if (stack_bytes) pthread_attr_destroy(attrs);
    return started;
}
void keel_os_thread_join(keel_os_thread_t thread) { if (pthread_join(thread, NULL)) abort(); }
void keel_os_thread_detach(keel_os_thread_t thread) { if (pthread_detach(thread)) abort(); }
static keel_os_thread_id_t raw_os_thread_id(void) { return pthread_self(); }
static bool raw_os_thread_equal(keel_os_thread_id_t a, keel_os_thread_id_t b) { return pthread_equal(a, b) != 0; }
#endif

bool keel_os_thread_start(keel_os_thread_t* thread, keel_os_thread_fn_t fn, void* arg) {
    return thread_start(thread, fn, arg, false);
}

bool keel_os_worker_start(keel_os_thread_t* thread, keel_os_thread_fn_t fn, void* arg) {
    return thread_start(thread, fn, arg, true);
}

bool keel_os_bounded_worker_start(keel_os_thread_t* thread, keel_os_thread_fn_t fn, void* arg) {
    return !on_worker && keel_os_worker_start(thread, fn, arg);
}

void keel_os_worker_inline(keel_os_thread_fn_t fn, void* arg) {
    bool saved = on_worker;
    on_worker = true;
    fn(arg);
    on_worker = saved;
}

void keel_coro_yield(void) { keel_carrier_yield(); }
void kova_carrier_yield_once(void) {
    if (keel_carrier_is_coroutine()) keel_carrier_yield();
    else keel_wait_spin_yield();
}

#if defined(__APPLE__)
extern int __ulock_wait(uint32_t op, const void* addr, uint64_t value, uint32_t timeout_us);
extern int __ulock_wake(uint32_t op, void* addr, uint64_t value);
enum { UL_COMPARE_AND_WAIT = 1, ULF_WAKE_ALL = 0x100 };
#endif

void kova_sched_os_wait(const void* word, uint32_t current, uint64_t deadline_ns) {
    uint64_t remaining = 0;
    if (deadline_ns) {
        uint64_t now = keel_monotonic_now_ns();
        if (now >= deadline_ns) return;
        remaining = deadline_ns - now;
    }
#if defined(_WIN32)
    uint64_t ms = remaining / NS_PER_MS + (remaining % NS_PER_MS != 0);
    DWORD timeout = !deadline_ns ? INFINITE : ms < INFINITE ? (DWORD)ms : INFINITE - 1;
    (void)WaitOnAddress((volatile void*)word, &current, sizeof(current), timeout);
#elif defined(__APPLE__)
    uint64_t us = remaining / 1000 + (remaining % 1000 != 0);
    (void)__ulock_wait(UL_COMPARE_AND_WAIT, word, current, us > UINT32_MAX ? UINT32_MAX : (uint32_t)us);
#elif defined(__linux__)
    struct timespec time = {(time_t)(remaining / NS_PER_SEC), (long)(remaining % NS_PER_SEC)};
    (void)syscall(SYS_futex, word, FUTEX_WAIT_PRIVATE, current, deadline_ns ? &time : NULL, NULL, 0);
#else
    (void)word;
    (void)current;
    sched_yield();
#endif
}

void kova_sched_os_wake(void* word, uint32_t count) {
#if defined(_WIN32)
    if (count == 1) WakeByAddressSingle(word);
    else WakeByAddressAll(word);
#elif defined(__APPLE__)
    (void)__ulock_wake(UL_COMPARE_AND_WAIT | (count == 1 ? 0 : ULF_WAKE_ALL), word, 0);
#elif defined(__linux__)
    (void)syscall(SYS_futex, word, FUTEX_WAKE_PRIVATE, count > INT_MAX ? INT_MAX : (int)count, NULL, NULL, 0);
#else
    (void)word;
    (void)count;
#endif
}

struct keel_wake_target {
    /* Protected by the owning scheduler's gate while queued. */
    keel_timer_node_t timer;
    _Atomic size_t refs;
    keel_exec_rec_t* carrier;
    uint64_t episode_id;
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
    /* Engine-resident wait state for coroutines. */
    keel_wait_op_t inline_wait_op;
    keel_carrier_wait_node_t inline_wait_node;
    bool inline_wait_op_used;
    keel_exec_rec_t* cache_next;
    unsigned cache_depth;
    /* Portable OS-thread cooperative stepper for legacy C99 carrier tests. */
    keel_os_thread_t os_thread;
    bool os_thread_started;
    keel_os_thread_id_t dispatch_thread_id;
    bool dispatch_thread_active;
    void* dispatch_worker;
    void* dispatch_obs_task;
    void* dispatch_obs_running;
    int32_t step_turn; /* 0 = scheduler, 1 = task */
    keel_os_mutex_t step_gate;
    keel_os_cond_t step_cond;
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
    if (active_envelope) return active_envelope;
    keel_task_ctx_t* sl_ctx = keel_sl_current_ctx();
    if (sl_ctx) return &sl_ctx->envelope;
    return &thread_envelope;
}

const keel_task_envelope_64b_t* keel_obs_task_envelope_current(void) { return current_task_envelope(); }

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

static KEEL_THREAD_LOCAL keel_exec_rec_t* systemstack_running;

keel_exec_rec_t* keel_carrier_bound(void) { return bound_rec; }
bool keel_carrier_on_coro_stack(void) { return bound_rec && bound_rec->coroutine && bound_rec != systemstack_running; }

keel_os_thread_id_t keel_os_thread_id(void) {
    return (bound_rec && bound_rec->dispatch_thread_active) ? bound_rec->dispatch_thread_id : raw_os_thread_id();
}

bool keel_os_thread_is_current(keel_os_thread_id_t thread) {
    return raw_os_thread_equal(thread, keel_os_thread_id());
}

void keel_carrier_set_dispatch_context(keel_exec_rec_t* rec, void* worker, void* obs_task, void* obs_running) {
    if (!rec) return;
    rec->dispatch_worker = worker;
    rec->dispatch_obs_task = obs_task;
    rec->dispatch_obs_running = obs_running;
}

void* keel_carrier_dispatch_worker(void) {
    return bound_rec ? bound_rec->dispatch_worker : NULL;
}

void* keel_carrier_dispatch_obs_task(void) {
    return bound_rec ? bound_rec->dispatch_obs_task : NULL;
}

void* keel_carrier_dispatch_obs_running(void) {
    return bound_rec ? bound_rec->dispatch_obs_running : NULL;
}

static void* carrier_systemstack_invoke(void* (*fn)(void*), void* arg) {
    uint32_t previous = keel_heartbeat_systemstack(1);
    void* result = fn(arg);
    (void)keel_heartbeat_systemstack(previous);
    return result;
}

void* keel_carrier_call_on_native_stack(void* (*fn)(void*), void* arg) {
    keel_exec_rec_t* previous = systemstack_running;
    systemstack_running = bound_rec;
    void* result = carrier_systemstack_invoke(fn, arg);
    systemstack_running = previous;
    return result;
}

void* keel_systemstack_call(void* (*fn)(void*), void* arg) {
    return keel_carrier_call_on_native_stack(fn, arg);
}

uintptr_t keel_coro_current_stack_limit(void) { return 0; }
void keel_coro_stack_check(size_t bytes) { (void)bytes; }

static void exec_yield_thread(keel_exec_rec_t* rec) {
    keel_os_mutex_lock(&rec->step_gate);
    rec->step_turn = 0;
    keel_os_cond_signal(&rec->step_cond);
    while (rec->step_turn == 0) {
        keel_os_cond_wait(&rec->step_cond, &rec->step_gate, 0);
    }
    keel_os_mutex_unlock(&rec->step_gate);
}

static void exec_thread_main(void* arg) {
    keel_exec_rec_t* rec = arg;
    keel_os_mutex_lock(&rec->step_gate);
    while (rec->step_turn == 0) {
        keel_os_cond_wait(&rec->step_cond, &rec->step_gate, 0);
    }
    int32_t turn = rec->step_turn;
    keel_os_mutex_unlock(&rec->step_gate);
    if (turn == 1) {
        bound_rec = rec;
        keel_task_envelope_64b_t* previous_envelope = keel_task_envelope_swap(&rec->envelope);
        if (rec->machine.coro.fn) rec->machine.coro.fn(rec->machine.coro.arg);
        keel_task_envelope_swap(previous_envelope);
        bound_rec = NULL;
        rec->machine.coro.finished = true;
    }
    keel_os_mutex_lock(&rec->step_gate);
    rec->step_turn = 0;
    keel_os_cond_signal(&rec->step_cond);
    keel_os_mutex_unlock(&rec->step_gate);
}

static void exec_resume_thread(keel_exec_rec_t* rec) {
    if (!rec->os_thread_started) {
        if (!keel_os_thread_start(&rec->os_thread, exec_thread_main, rec)) abort();
        kova_record_task_thread();
        rec->os_thread_started = true;
    }
    keel_os_mutex_lock(&rec->step_gate);
    rec->dispatch_thread_id = raw_os_thread_id();
    rec->dispatch_thread_active = true;
    rec->step_turn = 1;
    keel_os_cond_signal(&rec->step_cond);
    while (rec->step_turn == 1) {
        keel_os_cond_wait(&rec->step_cond, &rec->step_gate, 0);
    }
    rec->dispatch_thread_active = false;
    keel_os_mutex_unlock(&rec->step_gate);
    if (rec->machine.coro.finished) {
        keel_os_thread_join(rec->os_thread);
        rec->os_thread_started = false;
    }
}

keel_cleanup_node_t** keel_carrier_cleanup_slot(keel_exec_rec_t* rec) { return &rec->cleanup_top; }

static keel_exec_rec_t* exec_alloc(bool coroutine, keel_exec_rec_t* rec) {
    if (rec) {
        keel_scope_stacks_t* scopes = rec->scopes;
        keel_trap_info_clear(&rec->isolation);
        memset(rec, 0, offsetof(keel_exec_rec_t, step_gate));
        rec->scopes = scopes;
        if (scopes) memset(scopes, 0, offsetof(keel_scope_stacks_t, legacy_mem));
    } else {
        rec = keel_task_aligned_alloc(sizeof(*rec));
        if (!rec) return NULL;
        memset(rec, 0, sizeof(*rec));
        if (!keel_os_mutex_init(&rec->step_gate)) {
            keel_task_aligned_free(rec);
            return NULL;
        }
        if (!keel_os_cond_init(&rec->step_cond)) {
            keel_os_mutex_destroy(&rec->step_gate);
            keel_task_aligned_free(rec);
            return NULL;
        }
        if (!keel_os_mutex_init(&rec->gate)) {
            keel_os_cond_destroy(&rec->step_cond);
            keel_os_mutex_destroy(&rec->step_gate);
            keel_task_aligned_free(rec);
            return NULL;
        }
        if (!coroutine && !keel_os_cond_init(&rec->thread_cond)) {
            keel_os_mutex_destroy(&rec->gate);
            keel_os_cond_destroy(&rec->step_cond);
            keel_os_mutex_destroy(&rec->step_gate);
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

void keel_exec_retain(keel_exec_rec_t* rec) { atomic_fetch_add_explicit(&rec->refs, 1, memory_order_relaxed); }

void keel_exec_release(keel_exec_rec_t* rec) {
    if (atomic_fetch_sub_explicit(&rec->refs, 1, memory_order_acq_rel) != 1) return;
    if (rec->os_thread_started) {
        keel_os_mutex_lock(&rec->step_gate);
        rec->step_turn = -1;
        keel_os_cond_signal(&rec->step_cond);
        keel_os_mutex_unlock(&rec->step_gate);
        keel_os_thread_join(rec->os_thread);
        rec->os_thread_started = false;
    }
    if (!rec->coroutine) keel_os_cond_destroy(&rec->thread_cond);
    keel_os_mutex_destroy(&rec->gate);
    keel_os_cond_destroy(&rec->step_cond);
    keel_os_mutex_destroy(&rec->step_gate);
    free(rec->scopes);
    keel_cancel_owner_release(rec->inherited_cancel);
    keel_task_local_release(rec->task_local);
    keel_task_causal_clear_admissions(&rec->causal);
    keel_task_envelope_release(&rec->envelope);
    keel_trap_info_clear(&rec->isolation);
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

uint64_t keel_exec_owner_id(keel_exec_rec_t* rec) {
    static _Atomic uint64_t next_id = 1;
    uint64_t* id = rec ? &rec->envelope.task_id_gen : &current_task_envelope()->task_id_gen;
    /* Each task lease receives a fresh identity even when its record is reused. */
    if (*id == 0) *id = atomic_fetch_add_explicit(&next_id, 1, memory_order_relaxed);
    return *id;
}

uint64_t keel_carrier_current_owner_id(void) { return keel_exec_owner_id(NULL); }

keel_exec_rec_t* keel_task_interruptible_exec(void) {
    /* A stackless frame can shield a wait on an already canceled carrier. */
    keel_task_ctx_t* ctx = keel_sl_current_ctx();
    if (ctx && (ctx->cancel_shield_depth || ctx->cleanup_depth)) return NULL;
    keel_exec_rec_t* rec = bound_rec;
    return rec && !rec->cancel_shield_depth ? rec : NULL;
}

bool keel_task_exec_canceled(const keel_exec_rec_t* rec) {
    return rec && atomic_load_explicit(&rec->canceled, memory_order_acquire) != 0;
}

bool keel_task_is_canceled(void) {
    keel_task_ctx_t* sl_ctx = keel_sl_current_ctx();
    if (sl_ctx) {
        return !sl_ctx->cancel_shield_depth && !sl_ctx->cleanup_depth &&
               atomic_load_explicit(&sl_ctx->canceled, memory_order_acquire) != 0;
    }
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

void keel_task_cancel_current(void) {
    keel_task_ctx_t* sl_ctx = keel_sl_current_ctx();
    if (sl_ctx) {
        if (!atomic_exchange_explicit(&sl_ctx->canceled, 1, memory_order_acq_rel)) {
            keel_cancel_notify_task(NULL, &sl_ctx->task_cancel);
        }
        return;
    }
    keel_task_cancel_exec(bound_rec);
}

keel_cancel_shield_state_t keel_task_shield_state(void) {
    keel_task_ctx_t* sl_ctx = keel_sl_current_ctx();
    if (sl_ctx) {
        return (keel_cancel_shield_state_t){sl_ctx->cancel_shield_deadline, sl_ctx->cancel_shield_depth};
    }
    keel_exec_rec_t* rec = bound_rec;
    return rec ? (keel_cancel_shield_state_t){rec->cancel_shield_deadline, rec->cancel_shield_depth}
               : (keel_cancel_shield_state_t){0};
}

void keel_task_restore_shield(keel_cancel_shield_state_t state) {
    keel_task_ctx_t* sl_ctx = keel_sl_current_ctx();
    if (sl_ctx) {
        sl_ctx->cancel_shield_depth = state.depth;
        sl_ctx->cancel_shield_deadline = state.deadline_ns;
        sl_ctx->shield_cancel.deadline_ns = state.deadline_ns > INT64_MAX ? INT64_MAX : (int64_t)state.deadline_ns;
        return;
    }
    keel_exec_rec_t* rec = bound_rec;
    if (!rec) return;
    rec->cancel_shield_depth = state.depth;
    rec->cancel_shield_deadline = state.deadline_ns;
    rec->shield_cancel.deadline_ns = state.deadline_ns > INT64_MAX ? INT64_MAX : (int64_t)state.deadline_ns;
}

uint64_t keel_cancel_shield_enter(uint64_t timeout_ns) {
    keel_task_ctx_t* sl_ctx = keel_sl_current_ctx();
    if (!sl_ctx && !bound_rec) return 0;
    keel_cancel_shield_state_t state = keel_task_shield_state();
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
    keel_task_ctx_t* sl_ctx = keel_sl_current_ctx();
    if (!sl_ctx && !bound_rec) return;
    keel_cancel_shield_state_t state = keel_task_shield_state();
    if (!state.depth) keel_rt_fatal_trap("cancel shield leave without enter");
    keel_task_restore_shield((keel_cancel_shield_state_t){prev_deadline_ns, state.depth - 1});
}

keel_cancel_state_t* keel_task_ambient_cancel(void) {
    keel_task_ctx_t* sl_ctx = keel_sl_current_ctx();
    if (sl_ctx) {
        return (sl_ctx->cancel_shield_depth || sl_ctx->cleanup_depth)
                   ? NULL
                   : keel_current_frame()->cancel_state;
    }
    return bound_rec && bound_rec->cancel_shield_depth ? NULL : keel_current_frame()->cancel_state;
}

uint64_t keel_task_deadline_ns(void) {
    const keel_cancel_state_t* cancel = keel_task_io_cancel();
    return cancel && cancel->deadline_ns > 0 ? (uint64_t)cancel->deadline_ns : 0;
}

keel_cancel_state_t* keel_task_io_cancel(void) {
    static keel_cancel_state_t cleanup_cancel = {.shielded = true, .deadline_ns = 0};
    keel_task_ctx_t* sl_ctx = keel_sl_current_ctx();
    if (sl_ctx) {
        if (sl_ctx->cancel_shield_depth) return &sl_ctx->shield_cancel;
        if (sl_ctx->cleanup_depth) return &cleanup_cancel;
        keel_cancel_state_t* inherited = keel_current_frame()->cancel_state;
        return inherited ? inherited : &sl_ctx->task_cancel;
    }
    keel_exec_rec_t* rec = bound_rec;
    if (rec && rec->cancel_shield_depth) return &rec->shield_cancel;
    keel_cancel_state_t* inherited = keel_current_frame()->cancel_state;
    return inherited ? inherited : rec ? &rec->task_cancel : NULL;
}

static void target_wake(keel_wake_target_t* target) { notify_target(target, false); }

static const keel_wake_ops_t episode_ops = {target_retain, target_release, target_wake};

void keel_waker_retain(keel_carrier_waker_t waker) { if (waker.target) waker.ops->retain(waker.target); }
void keel_waker_release(keel_carrier_waker_t waker) { if (waker.target) waker.ops->release(waker.target); }
void keel_waker_wake(keel_carrier_waker_t waker) { if (waker.target) waker.ops->wake(waker.target); }

void keel_deadline_insert(keel_deadline_queue_t* queue, keel_wake_target_t* target, uint64_t deadline_ns) {
    target_retain(target);
    kova_timer_insert(queue, &target->timer, deadline_ns);
}

bool keel_deadline_remove(keel_deadline_queue_t* queue, keel_wake_target_t* target) {
    if (!kova_timer_remove(queue, &target->timer)) return false;
    target_release(target);
    return true;
}

uint64_t keel_deadline_next(keel_deadline_queue_t* queue) { return kova_timer_next(queue); }

keel_wake_target_t* keel_deadline_pop(keel_deadline_queue_t* queue, uint64_t now_ns) {
    return (keel_wake_target_t*)kova_timer_pop(queue, now_ns);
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
    target->timer = (keel_timer_node_t){0};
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
            if (rec->coroutine) exec_yield_thread(rec);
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

static void root_init(void) { if (pthread_key_create(&root_key, root_dispose)) abort(); }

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
    keel_task_ctx_t* sl_ctx = keel_sl_current_ctx();
    if (sl_ctx) {
        if (!sl_ctx->ctx_frame_ptr) sl_ctx->ctx_frame_ptr = &sl_ctx->ctx_frame;
        return &sl_ctx->ctx_frame_ptr;
    }
    return carrier_frame_slot(bound_rec);
}
keel_context_frame_t* keel_current_frame(void) { return *keel_current_frame_slot(); }

int64_t kova_sched_select_cancel_deadline(const keel_cancel_state_t* cancel) {
    return cancel ? cancel->deadline_ns : 0;
}

uint64_t kova_sched_select_seed(void) {
    const keel_domain_t* domain = keel_current_frame()->domain;
    return keel_test_seed_from_environment(domain ? domain->rng_seed : 0);
}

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

_Atomic size_t* keel_os_sync_storage(void) { static _Atomic size_t slot; return &slot; }
size_t keel_os_mutex_size(void) { return sizeof(keel_os_mutex_t); }
size_t keel_os_cond_size(void) { return sizeof(keel_os_cond_t); }
void keel_carrier_spin_yield(void) { keel_wait_spin_yield(); }

static KEEL_THREAD_LOCAL keel_wait_obs_sink_t wait_obs_sink;
static KEEL_THREAD_LOCAL void* wait_obs_context;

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

_Static_assert(offsetof(keel_wait_op_t, gate) == 0 &&
               offsetof(keel_wait_op_t, core) == 8 &&
               offsetof(keel_wait_op_t, token) == 48 &&
               offsetof(keel_wait_op_t, completed_outcome) == 56 &&
               offsetof(keel_wait_op_t, winning_arm) == 64 &&
               offsetof(keel_wait_op_t, result) == 72 &&
               offsetof(keel_wait_op_t, waker) == 80 &&
               offsetof(keel_wait_op_t, user) == 96, "Kova carrier wait operation layout");

void kova_wait_op_lock(keel_wait_op_t* op) { keel_wait_gate_lock(&op->gate); }
void kova_wait_op_unlock(keel_wait_op_t* op) { keel_wait_gate_unlock(&op->gate); }

void kova_wait_op_trap(bool initializing) {
    keel_rt_fatal_trap(initializing ? "failed to initialize a wait operation"
                                   : "invalid carrier wait identity");
}

void kova_wait_obs_park(uint64_t token) {
    keel_wait_obs_emit(KEEL_WAIT_OBS_PARK, (keel_wait_identity_t){.wait_token = token});
}

extern struct keel_cancel_owner* kova_task_inherit_cancel(const struct keel_cancel_state* state);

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
    rec->inherited_cancel = coroutine ? kova_task_inherit_cancel(parent->cancel_state)
                                      : keel_cancel_owner_retain(parent->cancel_state);
    // A virtual thread can start after the parent's scoped arena or ledger is disposed.
    if (coroutine) {
        rec->root_frame.deadline_ns = 0;
        rec->root_frame.cancel_state = (struct keel_cancel_state*)rec->inherited_cancel;
        rec->root_frame.mem_mgr = NULL;
        rec->root_frame.mem_ledger = 0;
    }
    rec->root_frame.shared_write_lock_depth = 0;
    return rec;
}

bool keel_exec_cache_init(keel_exec_cache_t* cache) {
    cache->head = NULL;
    return keel_os_mutex_init(&cache->gate);
}

void keel_exec_cache_destroy(keel_exec_cache_t* cache) { keel_os_mutex_destroy(&cache->gate); }

keel_exec_rec_t* keel_exec_create(keel_coro_fn_t fn, void* arg, keel_stack_pool_t* pool,
                                    keel_exec_cache_t* cache) {
    (void)pool;
    (void)cache;
    return exec_create(true, fn, arg, NULL);
}

keel_exec_rec_t* keel_exec_create_deferred(keel_coro_fn_t fn, void* arg, keel_stack_pool_t* pool) {
    (void)pool;
    return exec_create(true, fn, arg, NULL);
}

void keel_exec_bind_shared(keel_exec_rec_t* rec, keel_stack_t* stack, void* home, bool worker_home) {
    (void)rec; (void)stack; (void)home; (void)worker_home;
}

bool keel_exec_is_frozen(const keel_exec_rec_t* rec) { (void)rec; return false; }
bool keel_exec_on_shared_stack(const keel_exec_rec_t* rec) { (void)rec; return false; }
int32_t keel_exec_freeze_pin_depth(const keel_exec_rec_t* rec) { (void)rec; return 0; }
void* keel_exec_home(const keel_exec_rec_t* rec) { (void)rec; return NULL; }
bool keel_exec_home_is_worker(const keel_exec_rec_t* rec) { (void)rec; return false; }
bool keel_exec_freezable(const keel_exec_rec_t* rec) { (void)rec; return false; }
keel_stack_t* keel_exec_stack(const keel_exec_rec_t* rec) { (void)rec; return NULL; }
void keel_exec_promote(keel_exec_rec_t* rec) { (void)rec; }
bool keel_exec_thaw(keel_exec_rec_t* rec, keel_stack_t* stack) { (void)rec; (void)stack; return false; }
bool keel_coro_set_slab_stack_size(size_t bytes) { return bytes == 0; }

void keel_exec_attach(keel_exec_rec_t* rec, void* owner, const keel_exec_scheduler_ops_t* ops) {
    rec->owner = owner;
    rec->scheduler_ops = ops;
}

keel_coro_t* keel_exec_legacy_coro(keel_exec_rec_t* rec) { return &rec->machine.coro; }
keel_exec_rec_t* keel_exec_from_legacy_coro(keel_coro_t* coro) { return (keel_exec_rec_t*)coro; }
keel_exec_rec_t* keel_exec_create_thread(keel_coro_fn_t fn, void* arg) { return exec_create(false, fn, arg, NULL); }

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
    keel_exec_release(rec);
}

void keel_exec_recycle(keel_exec_rec_t* rec, keel_exec_cache_t* cache) {
    (void)cache;
    keel_exec_dispose(rec);
}

size_t keel_exec_cache_clear(keel_exec_cache_t* cache) {
    (void)cache;
    return 0;
}

void keel_exec_entry(void) {}

void keel_carrier_copy_stack_bounds(keel_machine_ctx_t* ctx) {
    (void)ctx;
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

    exec_resume_thread(rec);
    if (rec->observer) rec->observer(rec->observer_arg, KEEL_SWITCH_AFTER_RETURN);
    /* Clear per-dispatch context while this dispatch still exclusively owns rec,
     * before finished/PARKED/READY publication can hand rec to another worker. */
    keel_carrier_set_dispatch_context(rec, NULL, NULL, NULL);

    if (rec->machine.coro.finished) {
        mark_done(rec);
        return true;
    }

    keel_os_mutex_lock(&rec->gate);
    bool park = rec->phase == KEEL_CARRIER_PARKING && !rec->pending_wake &&
                (!rec->deadline_ns || keel_monotonic_now_ns() < rec->deadline_ns);
    rec->phase = park ? KEEL_CARRIER_PARKED : KEEL_CARRIER_READY;
    if (park) {
        if (rec->scheduler_ops->parked) rec->scheduler_ops->parked(rec->owner);
        if (rec->deadline_ns) rec->scheduler_ops->deadline_add(rec->owner, rec->episode, rec->deadline_ns);
    }
    keel_os_mutex_unlock(&rec->gate);
    if (!park) rec->scheduler_ops->ready(rec->owner, rec);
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
    if (running) exec_yield_thread(rec);
}

void keel_carrier_set_switch_observer(keel_switch_observer_t observer, void* arg) {
    keel_exec_rec_t* rec = keel_current_carrier().carrier;
    rec->observer = observer;
    rec->observer_arg = arg;
}

bool keel_carrier_is_coroutine(void) {
    keel_task_ctx_t* sl_ctx = keel_sl_current_ctx();
    if (sl_ctx && !sl_ctx->is_sync_block_on) return true;
    return bound_rec && bound_rec->coroutine;
}

bool keel_carrier_may_freeze(void) { return false; }
void keel_coro_pin_freeze(void) {}
void keel_coro_unpin_freeze(void) {}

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
