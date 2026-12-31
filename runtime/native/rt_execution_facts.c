#if !defined(_WIN32) && !defined(__APPLE__) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif
#include "rt_execution_facts.h"
#include "rt_stackless_internal.h"
#include "task_envelope.h"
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

/* The task allocation is stable until retirement. The scheduler gate and
 * release/claim handoff serialize access to its borrowed meter. Unrelated
 * owners inspect only atomic keys. Never evict an active task on collision. */
enum { SLOTS = 4096, PROBES = 8 };
typedef struct {
    _Atomic uintptr_t task;
    KovaExecutionMeter* meter;
    bool deferred;
} Slot;
static Slot slots[SLOTS];

static Slot* lookup(uintptr_t task, bool insert) {
    if (!task) return NULL;
    size_t home = ((task >> 6) * UINT64_C(11400714819323198485)) >> 52;
    for (unsigned i = 0; i < PROBES; ++i) {
        Slot* slot = &slots[(home + i) % SLOTS];
        if (insert) {
            uintptr_t empty = 0;
            if (atomic_compare_exchange_strong(&slot->task, &empty, task)) return slot;
        } else if (atomic_load_explicit(&slot->task, memory_order_relaxed) == task) {
            return slot;
        }
    }
    return NULL;
}

static void deferred_cleanup(uintptr_t task, bool entering);

bool kova_execution_attach(uintptr_t task, KovaExecutionMeter* meter) {
    if (!task || !meter || !meter->view.task_id || meter->phase != KOVA_FINISHED) return false;
    Slot* slot = lookup(task, true);
    if (!slot) return false;
    slot->meter = meter;
    slot->deferred = false;
    kova_sl_install_cleanup_hook(deferred_cleanup);
    return true;
}

static uint64_t sample(bool thread) {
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
    Slot* slot = lookup(task, false);
    if (!slot) return;
    KovaExecutionMeter* m = slot->meter;
    if (next == KOVA_RUNNING && slot->deferred) next = KOVA_CLEANUP;
    bool wall = waiting(m->phase) || waiting(next);
    bool thread = (m->phase && !waiting(m->phase)) || (next && !waiting(next));
    uint64_t cpu = thread ? sample(true) : UINT64_MAX;
    kova_meter_transition(m, next, wall ? sample(false) : UINT64_MAX, cpu);
    if (next == KOVA_FINISHED) {
        slot->meter = NULL;
        atomic_store_explicit(&slot->task, 0, memory_order_release);
    }
}

// The synchronous caller owns the saved phase on its stack. A nested
// driver may itself nest, or run an entirely unmetered continuation.
uint32_t kova_execution_pause(uintptr_t task) {
    Slot* slot = lookup(task, false);
    if (!slot) return 0;
    KovaExecutionMeter* m = slot->meter;
    KovaExecutionPhase saved = m->phase;
    if (saved != KOVA_RUNNING && saved != KOVA_CLEANUP && saved != KOVA_DROP) return 0;
    kova_meter_transition(m, KOVA_PAUSED, 0, sample(true));
    return saved;
}

void kova_execution_free(struct sl_task_view* task) {
    kova_execution_phase((uintptr_t)task, KOVA_CLEANUP);
    kova_sl_task_release(task);
    kova_execution_phase((uintptr_t)task, KOVA_FINISHED);
    kova_sl_task_recycle(task);
}

static void deferred_cleanup(uintptr_t task, bool entering) {
    Slot* slot = lookup(task, false);
    if (!slot) return;
    slot->deferred = entering;
    KovaExecutionMeter* m = slot->meter;
    // Drop already includes cleanup. Keep its narrower interval intact.
    if (m->phase == (entering ? KOVA_RUNNING : KOVA_CLEANUP))
        kova_meter_transition(m, entering ? KOVA_CLEANUP : KOVA_RUNNING, 0, sample(true));
}

static Slot* current(keel_task_ctx_t* ctx) {
    return ctx && ctx->sched_task_view ? lookup((uintptr_t)ctx->sched_task_view, false) : NULL;
}

/* Called synchronously by the publishing owner before queue transfer. */
bool kova_execution_ready_snapshot(uintptr_t task, KovaExecutionFactsViewV1* out) {
    Slot* slot = lookup(task, false);
    if (!slot || slot->meter->phase != KOVA_READY) return false;
    *out = slot->meter->view;
    return true;
}

bool kova_execution_read(KovaExecutionFactsViewV1* out) {
    Slot* slot = current(keel_sl_current_ctx());
    if (!slot || !out) return false;
    *out = slot->meter->view;
    return true;
}

bool kova_execution_due(uint64_t cost, uint64_t epoch, uint32_t caps) {
    keel_task_ctx_t* ctx = keel_sl_current_ctx();
    Slot* slot = current(ctx);
    if (!slot) return false;
    if (ctx->cleanup_depth || ctx->park_kind || ctx->ctx_frame.shared_write_lock_depth)
        caps = 0;
    return kova_meter_checkpoint(slot->meter, cost, epoch, caps);
}

/* M23 calls destroy_fn inside the trampoline, before returning to sl_run.
 * Specialize only that loop for attached tasks. Like keel_sl_trampoline_run,
 * capture the parent before Drop, respect tail calls and pending destroys,
 * and retain the independent hard poll budget. */
extern int32_t kova_sl_task_step_m23(struct sl_task_view* task);

int32_t kova_execution_step(struct sl_task_view* task) {
    Slot* slot = lookup((uintptr_t)task, false);
    if (!slot) return kova_sl_task_step_m23(task);
    KovaExecutionMeter* m = slot->meter;
    keel_task_ctx_t* ctx = keel_sl_current_ctx();
    if (!ctx->m23_started) {
        keel_sl_init_fn_t init_fn = ctx->init_fn;
        void* init_arg = ctx->init_arg;
        void* init_out = ctx->init_out;
        ctx->park_cancel_fn = NULL;
        ctx->park_cancel_arg = NULL;
        ctx->park_deadline_ns = 0ULL;
        ctx->m23_started = 1;
        if (init_fn) {
            keel_coro_frame_hdr_t* root = init_fn(ctx, init_arg, init_out);
            if (root) {
                ctx->active_frame = root;
                ctx->frame_head = &root->async_hdr;
            }
        }
    }
    while (ctx->active_frame) {
        keel_coro_frame_hdr_t* f = ctx->active_frame;
        bool cancelling = (f->flags & KEEL_CORO_HDR_CANCELLING) != 0;
        bool safe = !cancelling && !ctx->cleanup_depth && !ctx->ctx_frame.shared_write_lock_depth;
        if (kova_sl_poll_due(ctx) || (safe && m->quantum && !m->view.fuel)) {
            ctx->park_kind = KEEL_SL_PARK_YIELD;
            ctx->park_deadline_ns = 0;
            return KEEL_POLL_PENDING;
        }
        ctx->frame_head = &f->async_hdr;
        if (!cancelling && f->resume_fn) {
            kova_meter_checkpoint(m, 1, 0, safe ? KOVA_CAP_POLL | KOVA_CAP_YIELD : 0);
            int32_t status = f->resume_fn(f, ctx);
            if (status == KEEL_POLL_PENDING) return status;
            if (status == KEEL_POLL_TAILCALL) continue;
        }
        keel_async_frame_hdr_t* parent = f->async_hdr.parent;
        if (f->destroy_fn) {
            kova_meter_transition(m, KOVA_DROP, 0, sample(true));
            int32_t status = f->destroy_fn(f, ctx);
            kova_meter_transition(m, slot->deferred ? KOVA_CLEANUP : KOVA_RUNNING, 0, sample(true));
            if (status == KEEL_POLL_PENDING) return status;
            if (status == KEEL_POLL_TAILCALL) continue;
        }
        ctx->frame_head = parent;
        ctx->active_frame = parent ? (keel_coro_frame_hdr_t*)((char*)parent -
            offsetof(keel_coro_frame_hdr_t, async_hdr)) : NULL;
    }
    return KEEL_POLL_READY;
}
