#if !defined(_WIN32) && !defined(__APPLE__) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif
#include "rt_execution_facts.h"
// Build with the runtime system objects, including shared-library builds.
#include "obs_runtime_hooks.c"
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

/* Task ownership serializes the payload, including retirement. A probe of
 * another owner's slot only reads atomic fields. Capacity limits admission,
 * never lookup, so shrinking the diagnostic budget can't strand a task. */
enum { SLOTS = 4096, EMPTY = 0, INITIALIZING, ACTIVE, RETIRING };
typedef struct Slot {
    _Atomic uintptr_t task;
    _Atomic uint64_t generation;
    _Atomic uint32_t state;
    uint32_t mode;
    KovaExecutionMeter* meter;
    struct Slot* diagnostic;
    bool deferred;
} Slot;
static Slot policies[SLOTS], diagnostics[SLOTS];
static KovaExecutionMeter samples[SLOTS];
static _Atomic uint32_t diagnostic_capacity = SLOTS, diagnostic_used;
static _Atomic uint64_t diagnostic_meter_missing;
static void deferred_cleanup(uintptr_t task, bool entering);

void kova_execution_set_diagnostic_capacity(uint32_t capacity) {
    diagnostic_capacity = capacity > SLOTS ? SLOTS : capacity;
}

uint64_t kova_execution_missing_count(void) { return diagnostic_meter_missing; }

static Slot* probe(Slot* table, uintptr_t task, uint64_t generation, bool insert) {
    if (!task) return NULL;
    size_t home = ((task >> 6) * UINT64_C(11400714819323198485)) >> 52;
    unsigned probes = table == policies ? 16 : 8;
    for (unsigned i = 0; i < probes; ++i) {
        Slot* s = &table[(home + i) % SLOTS];
        if (insert) {
            uint32_t empty = EMPTY;
            if (!atomic_compare_exchange_strong(&s->state, &empty, INITIALIZING)) continue;
            s->task = task;
            s->generation = generation;
            s->deferred = false;
            s->diagnostic = NULL;
            return s;
        }
        if (atomic_load_explicit(&s->state, memory_order_acquire) == ACTIVE &&
            s->task == task && (!generation || generation == s->generation)) return s;
    }
    return NULL;
}

static Slot* lookup(uintptr_t task, uint64_t generation) {
    Slot* s = probe(policies, task, generation, false);
    return s ? s : probe(diagnostics, task, generation, false);
}

bool kova_execution_attached(uintptr_t task, uint64_t incarnation) {
    return incarnation && lookup(task, incarnation);
}

kova_meter_attach_result_t kova_execution_attach_v2(uintptr_t task, KovaExecutionMeter* policy,
        uint64_t id, uint64_t gen, uint32_t mode) {
    if (!mode) return KOVA_METER_ATTACHED;
    if (mode > KOVA_METER_BOTH || !task || !gen || !id || lookup(task, 0)) return KOVA_METER_INVALID;
    Slot *p = NULL, *d = NULL;
    if (mode & KOVA_METER_POLICY) {
        if (!policy || !policy->view.task_id || policy->phase != KOVA_FINISHED) return KOVA_METER_INVALID;
        p = probe(policies, task, gen, true);
        if (!p) return KOVA_METER_POLICY_UNAVAILABLE;
        p->meter = policy;
        p->mode = mode;
    }
    if (mode & KOVA_METER_DIAGNOSTIC) {
        if (atomic_fetch_add(&diagnostic_used, 1) < diagnostic_capacity)
            d = probe(diagnostics, task, gen, true);
        if (d) {
            d->mode = KOVA_METER_DIAGNOSTIC;
            // BOTH shares the owner's clock samples and borrowed V1 view.
            d->meter = p ? policy : &samples[d - diagnostics];
            if (!p) kova_meter_init(d->meter, id, 0, 0);
            atomic_store_explicit(&d->state, ACTIVE, memory_order_release);
        } else {
            atomic_fetch_sub(&diagnostic_used, 1);
            atomic_fetch_add(&diagnostic_meter_missing, 1);
            obs_meter_missing(id, gen);
        }
    }
    if (p) {
        p->diagnostic = d;
        atomic_store_explicit(&p->state, ACTIVE, memory_order_release);
    }
    if (p || d) kova_sl_install_cleanup_hook(deferred_cleanup);
    return !d && (mode & KOVA_METER_DIAGNOSTIC) ? KOVA_METER_MISSING : KOVA_METER_ATTACHED;
}

bool kova_execution_attach(uintptr_t task, KovaExecutionMeter* meter) {
    return meter && kova_execution_attach_v2(task, meter, meter->view.task_id,
        obs_next_incarnation(), KOVA_METER_POLICY) == KOVA_METER_ATTACHED;
}

static void retire_slot(Slot* s) {
    s->state = RETIRING;
    if (s->mode == KOVA_METER_DIAGNOSTIC) atomic_fetch_sub(&diagnostic_used, 1);
    s->meter = NULL;
    s->task = 0;
    atomic_store_explicit(&s->state, EMPTY, memory_order_release);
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

void kova_execution_phase_v2(uintptr_t task, uint64_t incarnation, KovaExecutionPhase next) {
    Slot* slot = lookup(task, incarnation);
    if (!slot) return;
    KovaExecutionMeter* m = slot->meter;
    if (next == KOVA_RUNNING && slot->deferred) next = KOVA_CLEANUP;
    if (next == KOVA_CLEANUP && m->phase != KOVA_CLEANUP && m->phase != KOVA_DROP)
        obs_runtime_event(OBS_CLEANUP, slot->generation, 0, 0, 0, 0);
    bool wall = waiting(m->phase) || waiting(next);
    bool thread = (m->phase && !waiting(m->phase)) || (next && !waiting(next));
    uint64_t cpu = thread ? sample(true) : UINT64_MAX;
    kova_meter_transition(m, next, wall ? sample(false) : UINT64_MAX, cpu);
    if (next == KOVA_FINISHED) {
        if (slot->diagnostic) retire_slot(slot->diagnostic);
        retire_slot(slot);
    }
}

void kova_execution_phase(uintptr_t task, KovaExecutionPhase next) {
    kova_execution_phase_v2(task, 0, next);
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
    if (entering && !slot->deferred)
        obs_runtime_event(OBS_CLEANUP, slot->generation, 0, 0, 0, 0);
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
    if (!slot || !(slot->mode & KOVA_METER_POLICY) || slot->meter->phase != KOVA_READY) return false;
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
    if (!slot || !(slot->mode & KOVA_METER_POLICY)) return false;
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

uint64_t kova_execution_cpu_ns(void) { return sample(true); }
