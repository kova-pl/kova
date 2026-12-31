#if !defined(_WIN32) && !defined(__APPLE__) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif
#include "rt_execution_facts.h"
#include "rt_stackless_internal.h"
#include "task_envelope.h"
#include "rt_resource_internal.h"
#include <stdlib.h>
#include <time.h>
#if defined(_WIN32)
#include <windows.h>
#endif

_Static_assert(sizeof(keel_task_envelope_64b_t) == 64, "Envelope ABI");
_Static_assert(sizeof(KovaExecutionFactsViewV1) == 64, "bounded facts ABI");

/* bytes is an offset marker, not part of the allocation prefix. */
_Static_assert(offsetof(keel_sl_task_layout_t, bytes) == 256, "StacklessTask ABI");

_Static_assert(_Alignof(keel_sl_task_layout_t) == 8, "StacklessTask alignment");

void kova_meter_init(KovaExecutionMeter* m, uint64_t id, uint64_t quantum, uint64_t limit) {
    *m = (KovaExecutionMeter){
        .view = {.task_id = id, .fuel = quantum}, .quantum = quantum, .epoch_limit = limit
    };
}

static void charge(KovaExecutionMeter* m, uint32_t bit, uint64_t* total, uint64_t end) {
    if (end == UINT64_MAX || end < m->start || end - m->start > UINT64_MAX - *total)
        m->view.unknown_flags |= bit;
    else
        *total += end - m->start;
}

static bool waiting(KovaExecutionPhase phase) {
    return phase == KOVA_READY || phase == KOVA_PARKED;
}

void kova_meter_transition(KovaExecutionMeter* m, KovaExecutionPhase next,
                           uint64_t wall, uint64_t cpu) {
    KovaExecutionFactsViewV1* v = &m->view;
    if (m->phase == KOVA_READY) charge(m, KOVA_FACT_READY, &v->ready_ns, wall);
    else if (m->phase == KOVA_PARKED) charge(m, KOVA_FACT_PARKED, &v->parked_ns, wall);
    else if (m->phase != KOVA_FINISHED && m->phase != KOVA_PAUSED) {
        charge(m, KOVA_FACT_CPU, &v->cpu_ns, cpu);
        if (m->phase == KOVA_CLEANUP || m->phase == KOVA_DROP)
            charge(m, KOVA_FACT_CLEANUP, &v->cleanup_ns, cpu);
        if (m->phase == KOVA_DROP) charge(m, KOVA_FACT_DROP, &v->cascade_drop_ns, cpu);
    }
    if (next == KOVA_RUNNING && waiting(m->phase)) v->fuel = m->quantum;
    if (!waiting(next) && next != KOVA_PAUSED && m->phase != KOVA_PAUSED) v->capabilities = 0;
    m->phase = next;
    m->start = waiting(next) ? wall : cpu;
}

/* A request is valid only at the current cooperative point. No forced
 * suspension, no inference of Yield from Poll, no interrupt during Drop. */
bool kova_meter_checkpoint(KovaExecutionMeter* m, uint64_t cost, uint64_t epoch,
                           uint32_t caps) {
    if (m->phase != KOVA_RUNNING) return false;
    m->view.capabilities = caps & (KOVA_CAP_POLL | KOVA_CAP_YIELD |
                                   KOVA_CAP_MIGRATE | KOVA_CAP_CANCEL);
    m->view.fuel = cost < m->view.fuel ? m->view.fuel - cost : 0;
    return (caps & KOVA_CAP_YIELD) &&
           ((m->quantum && !m->view.fuel) || (m->epoch_limit && epoch >= m->epoch_limit));
}

/* The PAL owns the live frame head in TaskLocalCtx. Its zeroed legacy
 * mirror at +120 is vacant for the lifetime of a scheduled task. Use that
 * word as the cold metadata link without expanding the sealed prefix.
 * Only the exclusive task owner may detach, after all queue transfers. */
static uint64_t* metadata_link(uintptr_t task) {
    return &((keel_sl_task_layout_t*)task)->frame_head;
}

static kova_task_slot_meta_t* metadata(uintptr_t task) {
    if (!task) return NULL;
    return (void*)(uintptr_t)__atomic_load_n(metadata_link(task), __ATOMIC_ACQUIRE);
}

enum { DEFERRED_CLEANUP = 1 };
static KEEL_THREAD_LOCAL uintptr_t bound_task;
static KEEL_THREAD_LOCAL KovaExecutionMeter* bound_meter;

KovaExecutionMeter* kova_execution_meter(keel_task_ctx_t* ctx) {
    if (!ctx || !ctx->sched_task_view) return NULL;
    uintptr_t task = (uintptr_t)ctx->sched_task_view;
    if (task == bound_task) return bound_meter;
    kova_task_slot_meta_t* slot = metadata(task);
    return slot ? slot->meter : NULL;
}

static void deferred_cleanup(uintptr_t task, bool entering);

bool kova_execution_attach(uintptr_t task, KovaExecutionMeter* meter) {
    if (!task || !meter || !meter->view.task_id || meter->phase != KOVA_FINISHED) return false;
    kova_task_slot_meta_t* slot = calloc(1, sizeof(*slot));
    if (!slot) return false;
    slot->meter = meter;
    atomic_init(&slot->flags, 0);
    kova_sl_install_cleanup_hook(deferred_cleanup);
    uint64_t empty = 0;
    if (!__atomic_compare_exchange_n(metadata_link(task), &empty, (uintptr_t)slot,
                                     false, __ATOMIC_RELEASE, __ATOMIC_RELAXED)) {
        free(slot);
        return false;
    }
    return true;
}

uint64_t kova_execution_clock(bool thread) {
#if defined(__APPLE__)
    /* Darwin returns zero on failure. A zero sample at thread startup
     * is ambiguous, so conservatively invalidate that interval too. */
    uint64_t ns = clock_gettime_nsec_np(thread ? CLOCK_THREAD_CPUTIME_ID : CLOCK_MONOTONIC_RAW);
    return ns ? ns : UINT64_MAX;
#elif defined(_WIN32)
    if (thread) {
        FILETIME created, exited, kernel, user;
        if (!GetThreadTimes(GetCurrentThread(), &created, &exited, &kernel, &user))
            return UINT64_MAX;
        uint64_t k = ((uint64_t)kernel.dwHighDateTime << 32) | kernel.dwLowDateTime;
        uint64_t u = ((uint64_t)user.dwHighDateTime << 32) | user.dwLowDateTime;
        return (k + u) * UINT64_C(100);  // FILETIME units are 100 ns.
    }
    LARGE_INTEGER now, frequency;
    if (!QueryPerformanceCounter(&now) || !QueryPerformanceFrequency(&frequency))
        return UINT64_MAX;
    uint64_t ticks = (uint64_t)now.QuadPart;
    uint64_t hz = (uint64_t)frequency.QuadPart;
    uint64_t seconds = ticks / hz;
    const uint64_t scale = UINT64_C(1000000000);
    uint64_t ns = (uint64_t)((long double)(ticks % hz) * scale / hz);
    if (seconds > (UINT64_MAX - ns) / scale) return UINT64_MAX;
    return seconds * scale + ns;
#elif defined(CLOCK_MONOTONIC)
    struct timespec now;
    clockid_t clock = CLOCK_MONOTONIC;
#if defined(CLOCK_THREAD_CPUTIME_ID)
    if (thread) clock = CLOCK_THREAD_CPUTIME_ID;
#else
    if (thread) return UINT64_MAX;
#endif
    if (!clock_gettime(clock, &now))
        return (uint64_t)now.tv_sec * UINT64_C(1000000000) + (uint64_t)now.tv_nsec;
#else
    (void)thread;
#endif
    return UINT64_MAX;
}

void kova_execution_phase(uintptr_t task, KovaExecutionPhase next) {
    kova_task_slot_meta_t* slot = metadata(task);
    if (!slot) return;
    KovaExecutionMeter* m = slot->meter;
    if (next == KOVA_RUNNING && atomic_load_explicit(&slot->flags, memory_order_relaxed))
        next = KOVA_CLEANUP;
    if (next == KOVA_RUNNING || next == KOVA_CLEANUP || next == KOVA_DROP) {
        bound_task = task;
        bound_meter = m;
    } else if (bound_task == task) {
        bound_task = 0;
        bound_meter = NULL;
    }
    bool wall = waiting(m->phase) || waiting(next);
    bool thread = (m->phase && !waiting(m->phase)) || (next && !waiting(next));
    uint64_t cpu = thread ? kova_execution_clock(true) : UINT64_MAX;
    kova_meter_transition(m, next, wall ? kova_execution_clock(false) : UINT64_MAX, cpu);
    if (next == KOVA_FINISHED) {
        __atomic_store_n(metadata_link(task), 0, __ATOMIC_RELEASE);
        free(slot);
    }
}

// The synchronous caller owns the saved phase on its stack. A nested
// driver may itself nest, or run an entirely unmetered continuation.
uint32_t kova_execution_pause(uintptr_t task) {
    kova_task_slot_meta_t* slot = metadata(task);
    if (!slot) return 0;
    KovaExecutionMeter* m = slot->meter;
    KovaExecutionPhase saved = m->phase;
    if (saved != KOVA_RUNNING && saved != KOVA_CLEANUP && saved != KOVA_DROP) return 0;
    kova_meter_transition(m, KOVA_PAUSED, 0, kova_execution_clock(true));
    if (bound_task == task) {
        bound_task = 0;
        bound_meter = NULL;
    }
    return saved;
}

void kova_execution_free(struct sl_task_view* task) {
    kova_execution_phase((uintptr_t)task, KOVA_CLEANUP);
    kova_sl_task_release(task);
    kova_execution_phase((uintptr_t)task, KOVA_FINISHED);
    kova_sl_task_recycle(task);
}

static void deferred_cleanup(uintptr_t task, bool entering) {
    kova_task_slot_meta_t* slot = metadata(task);
    if (!slot) return;
    atomic_store_explicit(&slot->flags, entering ? DEFERRED_CLEANUP : 0, memory_order_relaxed);
    KovaExecutionMeter* m = slot->meter;
    // Drop already includes cleanup. Keep its narrower interval intact.
    if (m->phase == (entering ? KOVA_RUNNING : KOVA_CLEANUP))
        kova_meter_transition(m, entering ? KOVA_CLEANUP : KOVA_RUNNING, 0, kova_execution_clock(true));
}

void kova_execution_park_begin(void* task) {
    kova_execution_phase((uintptr_t)task, KOVA_PARKED);
}

void kova_execution_ready_begin(void* task) {
    kova_execution_phase((uintptr_t)task, KOVA_READY);
}

bool kova_execution_ready_snapshot(uintptr_t task, KovaExecutionFactsViewV1* out) {
    kova_task_slot_meta_t* slot = metadata(task);
    KovaExecutionMeter* m = slot ? slot->meter : NULL;
    if (!out || !m || m->phase != KOVA_READY) return false;
    *out = m->view;
    return true;
}

bool kova_execution_read(KovaExecutionFactsViewV1* out) {
    KovaExecutionMeter* m = kova_execution_meter(keel_sl_current_ctx());
    if (!m || !out) return false;
    *out = m->view;
    return true;
}

bool kova_execution_due(uint64_t cost, uint64_t epoch, uint32_t caps) {
    keel_task_ctx_t* ctx = keel_sl_current_ctx();
    KovaExecutionMeter* m = kova_execution_meter(ctx);
    if (!m) return false;
    if (ctx->cleanup_depth || ctx->draining_frames || ctx->park_kind ||
        keel_task_ctx_has_park_cancel(ctx) || ctx->ctx_frame.shared_write_lock_depth)
        caps = 0;
    return kova_meter_checkpoint(m, cost, epoch, caps);
}

static bool before_resume(void* raw, bool safe) {
    KovaDriveMeter* drive = raw;
    KovaExecutionMeter* m = drive->meter;
    if (safe && m->phase == KOVA_RUNNING && m->quantum && !m->view.fuel) return true;
    if (!drive->ctx->active_frame->resume_fn) return false;
    kova_meter_checkpoint(m, 1, 0, safe ? KOVA_CAP_POLL | KOVA_CAP_YIELD : 0);
    return false;
}

static void drop_enter(void* raw) {
    KovaDriveMeter* drive = raw;
    drive->saved = drive->meter->phase;
    kova_meter_transition(drive->meter, KOVA_DROP, 0, kova_execution_clock(true));
}

static void drop_leave(void* raw) {
    KovaDriveMeter* drive = raw;
    kova_meter_transition(drive->meter, drive->saved, 0, kova_execution_clock(true));
}

void kova_execution_hooks(KovaDriveMeter* drive, kova_m23_hooks_t* hooks) {
    *hooks = (kova_m23_hooks_t){drive, before_resume, drop_enter, drop_leave};
}

int32_t kova_execution_step(struct sl_task_view* task) {
    /* PAL owns the scheduled initializer and passes its actual ctx to run. */
    return kova_sl_task_step_m23(task);
}
