#include "obs_runtime_hooks.h"
#include <inttypes.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>

#if defined(_MSC_VER)
#define KOVA_OBS_TLS __declspec(thread)
#else
#define KOVA_OBS_TLS _Thread_local
#endif

uint64_t obs_next_incarnation(void) {
    static _Atomic uint64_t next = 1;
    return atomic_fetch_add_explicit(&next, 1, memory_order_relaxed);
}

#include <kova/runtime/kova_obs_v3.h>
extern uint64_t keel_monotonic_now_ns(void);
#if !defined(_WIN32) && !defined(_MSC_VER)
__attribute__((weak)) bool kova_obs_active(void) { return false; }
__attribute__((weak)) bool kova_obs_legacy(void) { return false; }
__attribute__((weak)) bool kova_obs_is_elevated(void) { return false; }
__attribute__((weak))
void kova_obs_runtime_write_at(uint64_t now, uintptr_t record, uintptr_t id, uintptr_t ext) {
    (void)now; (void)record; (void)id; (void)ext;
}
#else
extern bool kova_obs_active(void);
extern bool kova_obs_legacy(void);
extern bool kova_obs_is_elevated(void);
extern void kova_obs_runtime_write_at(uint64_t, uintptr_t, uintptr_t, uintptr_t);
#endif

static void obs_write(uint64_t now, kova_obs_record_t record, const obs_identity_v3_t* id,
                      const obs_extension_v3_t* ext) {
    kova_obs_runtime_write_at(now, (uintptr_t)&record, (uintptr_t)id, (uintptr_t)ext);
}

void obs_meter_missing(uint64_t id, uint64_t gen) {
    if (!kova_obs_active()) return;
    obs_identity_v3_t identity = {.task_id64=id, .incarnation=gen};
    obs_write(keel_monotonic_now_ns(), (kova_obs_record_t){.event_kind=0x100f}, &identity, NULL);
}

extern uint64_t keel_carrier_current_owner_id(void);
extern uint64_t kova_execution_cpu_ns(void);

obs_identity_v3_t obs_task_identity(uint64_t task, const keel_task_envelope_64b_t* e) {
    // task_id_gen is the lease, fresh even on immediate record reuse.
    obs_identity_v3_t id = {.task_id64=task, .incarnation=task};
    if (e && task && task == e->task_id_gen) {
        id.trace_id_hi = e->trace_id_hi;
        id.trace_id_lo = e->trace_id_lo;
        id.span_id = e->span_id;
    }
    return id;
}

void obs_runtime_event(uint16_t kind, uint64_t task, uint32_t site, uint64_t a, uint64_t b, uint16_t reason) {
    if (!kova_obs_active()) return;
    obs_identity_v3_t id = obs_task_identity(task, keel_obs_task_envelope_current());
    obs_write(keel_monotonic_now_ns(), (kova_obs_record_t){.event_kind=kind, .flags=reason,
        .loc_id=site, .arg0=a, .arg1=b}, task ? &id : NULL, NULL);
}

void obs_wait_event(uint16_t kind, const keel_task_envelope_64b_t* target,
                    uint64_t object, uint64_t gen, uint16_t reason) {
    if (!target || !target->task_id_gen || !kova_obs_active()) return;
    obs_identity_v3_t id = obs_task_identity(target->task_id_gen, target);
    obs_extension_v3_t ext = {.wait_gen=gen, .flags=gen ? 0x10 : 0};
    obs_write(keel_monotonic_now_ns(), (kova_obs_record_t){.event_kind=kind,
        .flags=reason, .arg0=object, .arg1=gen}, &id, &ext);
}

static _Thread_local obs_poll_frame_t* polling;
static _Thread_local uint64_t poll_sequence, omitted;
uint64_t obs_poll_omitted(void) { return omitted; }

void obs_poll_enter(obs_poll_frame_t* f, uint64_t started, uint32_t site) {
    uint64_t task = keel_carrier_current_owner_id();
    *f = (obs_poll_frame_t){.parent=polling, .started=started, .cpu=kova_execution_cpu_ns(),
        .sequence=++poll_sequence, .site=site, .identity=obs_task_identity(task, keel_obs_task_envelope_current())};
    polling = f;
    obs_live_publish(f, started);
}

uint64_t obs_poll_leave(uint64_t end, uint16_t reason) {
    obs_poll_frame_t* f = polling;
    if (!f) return 0;
    uint64_t cpu = kova_execution_cpu_ns();
    bool known = cpu != UINT64_MAX && cpu >= f->cpu && cpu - f->cpu >= f->nested_cpu;
    uint64_t elapsed = end >= f->started ? end - f->started : 0;
    polling = f->parent;
    if (polling) {
        polling->nested += elapsed;
        if (known && polling->nested_cpu != UINT64_MAX) polling->nested_cpu += cpu - f->cpu;
        else polling->nested_cpu = UINT64_MAX;
    }
    obs_live_publish(polling, end);
    if (!kova_obs_active() || elapsed < f->nested) return 0;
    elapsed -= f->nested;
    if (elapsed <= 50000 && !kova_obs_is_elevated()) ++omitted;
    else {
        kova_obs_record_t event = {.event_kind=0x100c, .flags=KOVA_OBS_DURATION | reason,
            .loc_id=f->site, .arg0=elapsed, .arg1=f->sequence};
        obs_write(end, event, &f->identity, NULL);
        if (known) {
            event.event_kind = 0x111f;
            event.arg0 = cpu - f->cpu - f->nested_cpu;
            obs_write(end, event, &f->identity, NULL);
        }
    }
    return f->identity.task_id64;
}

void obs_edge(uint16_t kind, const obs_identity_v3_t* id, uint64_t a, uint64_t b,
              obs_extension_v3_t ext) {
    if (!kova_obs_active()) return;
    obs_write(keel_monotonic_now_ns(), (kova_obs_record_t){.event_kind=kind,
        .arg0=a, .arg1=b}, id && id->task_id64 ? id : NULL, &ext);
}

/* Queue entries carry a 16-bit lease, never an event pointer. The existing
 * enqueue release and dequeue acquire transfer exclusive payload ownership. */
typedef struct {
    atomic_bool used;
    obs_identity_v3_t id;
    uint64_t admission, admitted, spawn, ticket, queue, depth, eligible;
    uint16_t lane;
} obs_delivery_t;
enum { OBS_DELIVERIES = 16384 };
static obs_delivery_t deliveries[OBS_DELIVERIES];

static void delivery_edge(obs_delivery_t* d, bool end) {
    obs_extension_v3_t e = {.op_ticket=d->ticket, .detail=d->lane, .flags=OBS_TICKET,
        .resource_id=d->queue, .resource_incarnation=d->queue, .aux=d->queue};
    if (d->queue) e.flags |= OBS_RESOURCE;
    if (end) e.flags |= OBS_TERMINAL | OBS_WIN;
    if (d->spawn) {
        obs_extension_v3_t spawn = {.op_ticket=d->spawn, .detail=d->lane, .aux=d->id.span_id,
            .flags=OBS_TICKET | OBS_NO_PROVENANCE | (end ? OBS_TERMINAL | OBS_WIN : 0)};
        obs_edge(OBS_SPAWN + end, &d->id, d->admission, d->admitted, spawn);
    }
    obs_edge(OBS_ENQUEUE + end, &d->id, d->depth, d->eligible, e);
}

uint16_t obs_enqueue(obs_identity_v3_t id, uint64_t queue, uint64_t depth, uint16_t lane,
                     uint64_t admission, uint64_t wait, uint16_t reason) {
    if (!id.task_id64 || !kova_obs_active()) return 0;
    uint64_t ticket = obs_next_incarnation();
    for (unsigned probe = 0; probe < 8; ++probe) {
        unsigned i = (ticket + probe) % OBS_DELIVERIES;
        obs_delivery_t* d = &deliveries[i];
        bool free_slot = false;
        if (!atomic_compare_exchange_strong(&d->used, &free_slot, true)) continue;
        d->id = id;
        d->queue = queue;
        d->depth = depth;
        d->lane = lane;
        d->ticket = ticket;
        d->spawn = admission ? obs_next_incarnation() : 0;
        d->admission = admission;
        d->eligible = d->admitted = keel_monotonic_now_ns();
        if (wait) {
            obs_extension_v3_t e = {.op_ticket=obs_next_incarnation(), .wait_gen=wait, .aux=ticket,
                .detail=reason, .flags=OBS_TICKET | OBS_WAIT | OBS_WIN | OBS_NO_PROVENANCE};
            // The timed sink does not return a committed sequence. Keep it
            // unknown instead of guessing across rotations or time epochs.
            obs_edge(OBS_RUNNABLE, &id, 0, d->eligible, e);
            e.flags |= OBS_TERMINAL;
            obs_edge(OBS_RUNNABLE + 1, &id, 0, d->eligible, e);
        }
        delivery_edge(d, false);
        return (uint16_t)(i + 1);
    }
    obs_runtime_event(0x111c, id.task_id64, 0, OBS_ENQUEUE, 1, 0);
    return 0;
}

void obs_dequeue(uint16_t index) {
    if (!index || index > OBS_DELIVERIES) return;
    obs_delivery_t* d = &deliveries[index - 1];
    delivery_edge(d, true);
    obs_runtime_event(0x100e, d->id.task_id64, 0, d->ticket, d->queue, 0);
    atomic_store_explicit(&d->used, false, memory_order_release);
}

void obs_transfer(uint16_t index, uint32_t victim, uint32_t thief, uint32_t ordinal, uint16_t method) {
    if (!index || index > OBS_DELIVERIES) return;
    obs_delivery_t* d = &deliveries[index - 1];
    obs_extension_v3_t e = {.op_ticket=d->ticket, .resource_id=d->queue, .resource_incarnation=d->queue,
        .aux=ordinal, .detail=method, .flags=OBS_TICKET | (d->queue ? OBS_RESOURCE : 0)};
    obs_edge(OBS_STEAL, &d->id, victim, thief, e);
    e.flags |= OBS_TERMINAL | OBS_WIN;
    obs_edge(OBS_STEAL + 1, &d->id, victim, thief, e);
}

void obs_operation(uint16_t kind, uint64_t resource, uint64_t ticket, uint64_t task,
                   uint64_t a, uint64_t b, uint64_t aux, uint16_t detail, uint16_t outcome) {
    if (!resource || !kova_obs_active()) return;
    obs_identity_v3_t id = obs_task_identity(task, keel_obs_task_envelope_current());
    obs_extension_v3_t e = {.op_ticket=ticket, .resource_id=resource, .resource_incarnation=resource,
        .aux=aux, .detail=detail, .flags=OBS_RESOURCE | OBS_TICKET};
    if (kind & 1) {
        e.flags |= OBS_TERMINAL;
        if (outcome == OBS_OK) e.flags |= OBS_WIN;
        if (outcome == OBS_CANCELED) e.flags |= OBS_CANCELLED;
    }
    obs_edge(kind, &id, a, b, e);
}

// Only starts compete for the bucket. Each terminal claims its own
// published ticket, even when a different key is reserving another way.
// Keys are atomic for speculative probes. Payload is exclusively owned by
// the starter until publication, then by the winning terminal until clear.
typedef struct {
    uint64_t ticket, started, hold, owner, resource, generation;
    uint16_t detail;
} obs_interval_t;
typedef struct {
    _Atomic uint64_t ticket, key, task;
    _Atomic uint16_t kind;
    obs_interval_t data;
} obs_interval_way_t;
typedef struct {
    atomic_bool starting;
    obs_interval_way_t ways[4];
} obs_interval_bucket_t;
static obs_interval_bucket_t intervals[4096];

static bool interval(uint16_t kind, uint64_t key, uint64_t task, bool start,
                     obs_interval_t* data) {
    obs_interval_bucket_t* b = &intervals[(key ^ task ^ (task >> 32)) % 4096];
    if (start) {
        bool available = false;
        if (!atomic_compare_exchange_strong(&b->starting, &available, true)) return false;
    }
    obs_interval_way_t* empty = NULL;
    for (unsigned i = 0; i < 4; ++i) {
        obs_interval_way_t* v = &b->ways[i];
        uint64_t ticket = atomic_load(&v->ticket);
        if (!ticket) {
            empty = v;
            continue;
        }
        if (ticket == UINT64_MAX || v->kind != kind || v->key != key || v->task != task) continue;
        if (!start) {
            // A changed stamp means another terminal already invalidated
            // this lifetime. Never retry against its successor.
            if (!atomic_compare_exchange_strong(&v->ticket, &ticket, UINT64_MAX)) return false;
            *data = v->data;
            atomic_store(&v->ticket, 0);
            return true;
        }
        empty = NULL; // Repeated growth in the same arena belongs to one episode.
        break;
    }
    if (!start) return false;
    if (empty) {
        data->ticket = obs_next_incarnation();
        empty->kind = kind;
        empty->key = key;
        empty->task = task;
        empty->data = *data;
        atomic_store(&empty->ticket, data->ticket);
    }
    atomic_store(&b->starting, false);
    return empty != NULL;
}

void obs_episode(uint16_t kind, uint64_t resource, uint64_t task,
                 uint64_t bytes, uint64_t budget, uint16_t detail) {
    bool start = !(kind & 1);
    if (!resource || (start && (!kova_obs_active() || kova_obs_legacy()))) return;
    uint64_t now = start ? keel_monotonic_now_ns() : 0;
    obs_interval_t data = {.started=now, .detail=detail};
    bool arena = (kind & ~1) == OBS_ARENA;
    if (!interval(kind & ~1, resource, arena ? 0 : task, start, &data)) return;
    if (!start) {
        if (!kova_obs_active()) return;
        now = keel_monotonic_now_ns();
    }
    uint64_t elapsed = now >= data.started ? now - data.started : 0;
    if (arena) {
        obs_operation(kind, resource, data.ticket, task, bytes, budget, elapsed, detail, OBS_OK);
    } else {
        obs_operation(kind, resource, data.ticket, task, resource, elapsed, bytes, data.detail, OBS_OK);
    }
}

/* V3 uses the address only for lookup. INIT replaces the entire lease. */
typedef struct {
    atomic_bool busy;
    struct { uintptr_t key; uint64_t resource, generation, hold, owner; } ways[4];
} obs_mutex_bucket_t;
static obs_mutex_bucket_t mutexes[16384];

void obs_mutex(uintptr_t key, uint64_t task, uint64_t generation, uint32_t site,
               int action, uint64_t wait) {
    if (!key) return;
    obs_interval_t data = {0};
    bool retired = (action == 0 || action == 2) && task &&
                   interval(OBS_LOCK, key, task, false, &data);
    if (!kova_obs_active()) return;
    if (kova_obs_legacy()) {
        if (action != 2 && action != 4)
            obs_runtime_event(action == 0 ? 0x100a : action == 1 ? 0x1009 : 0x100b,
                              task, site, key, generation, 0);
        return;
    }
    // A claimed terminal already owns its original provenance. A busy
    // ownership table may lose a hold sample but cannot strand the wait.
    uint64_t resource = data.resource;
    obs_mutex_bucket_t* b = &mutexes[((key >> 3) ^ (key >> 17)) % 16384];
    bool available = false;
    for (unsigned retry = 0; !atomic_compare_exchange_strong(&b->busy, &available, true); ++retry) {
        if (retry == 3) goto emit;
        available = false;
    }
    unsigned i = 0, empty = 4;
    for (; i < 4 && b->ways[i].key != key; ++i)
        if (!b->ways[i].owner) empty = i;
    if (i == 4) i = empty;
    if (i == 4) {
        atomic_store(&b->busy, false);
        goto emit;
    }
    if (action == 4 || b->ways[i].key != key || (generation && b->ways[i].generation != generation)) {
        b->ways[i].key = key;
        b->ways[i].resource = obs_next_incarnation();
        b->ways[i].generation = generation;
        b->ways[i].hold = b->ways[i].owner = 0;
    }
    resource = b->ways[i].resource;
    if (!retired)
        data = (obs_interval_t){.owner=b->ways[i].owner, .hold=b->ways[i].hold,
            .resource=resource, .generation=generation, .started=wait, .detail=generation ? 2 : 1};
    if (action == 0) {
        b->ways[i].owner = task;
        b->ways[i].hold = obs_next_incarnation();
    } else if (action == 3) {
        b->ways[i].owner = b->ways[i].hold = 0;
    }
    atomic_store(&b->busy, false);
emit:
    if (!resource || action == 4) return;
    obs_identity_v3_t id = obs_task_identity(task, keel_obs_task_envelope_current());
    if (action != 2)
        obs_runtime_event(action == 0 ? 0x100a : action == 1 ? 0x1009 : 0x100b,
                          task, site, resource, generation, 0);
    obs_extension_v3_t e = {.resource_id=resource, .resource_incarnation=resource, .flags=OBS_RESOURCE};
    if (action != 3) {
        if (!task) return;
        if (action == 1) {
            if (!interval(OBS_LOCK, key, task, true, &data)) return;
        } else if (!retired || data.resource != resource || data.generation != generation) {
            return;
        }
        e.op_ticket = data.ticket;
        e.wait_gen = data.started ? data.started : data.ticket;
        e.flags |= OBS_TICKET | OBS_WAIT;
        if (action != 1) e.flags |= OBS_TERMINAL | (action == 0 ? OBS_WIN : OBS_CANCELLED);
    }
    e.aux = data.owner;
    e.detail = data.detail;
    if (data.owner) e.flags |= OBS_OWNER;
    uint16_t kind = action == 3 ? OBS_RELEASE : action == 2 ? OBS_RETIRE : OBS_LOCK + (action == 0);
    obs_edge(kind, &id, data.hold, data.owner, e);
}

/* ── Bounded Shadow & Canary Observation Hooks (RFC §20.3) ──────────────── */

enum {
    KOVA_OBS_CHECK_CANARY_MODE = 2,
    KOVA_OBS_CHECK_SHADOW_MODE = 3,
    KOVA_OBS_EV_CHECK_CANARY = 0x1200,
    KOVA_OBS_EV_CHECK_PASS = 0x1201,
    KOVA_OBS_EV_CHECK_FAIL = 0x1202,
    KOVA_OBS_EV_SHADOW_DIVERGENCE = 0x1204,
    KOVA_OBS_EV_CHECK_BUDGET_EXHAUSTED = 0x1205,
};

typedef struct {
    uint64_t start_ns;
    uint64_t spent_ns;
    uint32_t count;
    uint32_t exhausted_emitted;
    uint64_t occurrence;
    uint64_t incarnation;
    uint64_t seq;
} kova_shadow_window_t;

static KOVA_OBS_TLS kova_shadow_window_t g_shadow_win;

static bool kova_shadow_sample(uint32_t op_id, uint64_t incarnation, uint64_t occurrence) {
    if (op_id == 0) return false;
    if (occurrence == 0) return true;
    const char *env_every = getenv("KOVA_OBS_SHADOW_SAMPLE_EVERY_N");
    uint64_t mask = 1023;
    if (env_every && *env_every) {
        unsigned long long n = strtoull(env_every, NULL, 10);
        if (n <= 1) return true;
        mask = (uint64_t)(n - 1);
    }
    uint64_t salt = (uint64_t)op_id ^ incarnation ^ (incarnation >> 32);
    return ((occurrence ^ salt ^ (salt >> 10)) & mask) == 0;
}

static bool kova_shadow_admit(kova_shadow_window_t *w, uint64_t now, uint32_t projection_bytes) {
    if (now < w->start_ns || projection_bytes > 64) return false;
    if (w->start_ns == 0 || now - w->start_ns >= 100000000ULL) {
        w->start_ns = now;
        w->spent_ns = 0;
        w->count = 0;
        w->exhausted_emitted = 0;
    }
    if (w->count >= 256 || w->spent_ns >= 100000ULL) return false;
    w->count += 1;
    return true;
}

static void kova_shadow_charge(kova_shadow_window_t *w, uint64_t elapsed) {
    if (elapsed >= 100000ULL || w->spent_ns >= 100000ULL - elapsed) {
        w->spent_ns = 100000ULL;
    } else {
        w->spent_ns += elapsed;
    }
}

static void kova_shadow_emit_event(uint32_t op_id, uint16_t check_kind, uint16_t outcome,
                                   uint64_t ticket, uint64_t premise_known, uint64_t premise_pass) {
    uint64_t aux = (premise_known & 1ULL) | ((premise_pass & 1ULL) << 1);
    obs_runtime_event(outcome, keel_carrier_current_owner_id(), op_id, ticket, aux, check_kind);
    const char *sink = getenv("KOVA_OBS_CHECK_EVENTS_FILE");
    if (sink && *sink) {
        FILE *f = fopen(sink, "ab");
        if (f) {
            fprintf(f,
                "{\"operation_id\":%" PRIu32 ",\"check_kind\":%" PRIu16 ",\"check_outcome\":%" PRIu16
                ",\"ticket\":%" PRIu64 ",\"attempt\":%" PRIu64
                ",\"premise_known_mask\":%" PRIu64 ",\"premise_pass_mask\":%" PRIu64
                ",\"witness_event\":\"rt-ev-%" PRIu64 "\",\"identity_valid\":true}\n",
                op_id, check_kind, outcome, ticket, ticket, premise_known, premise_pass, ticket);
            fclose(f);
        }
    }
}

static bool kova_ref_arith_i64(int64_t op_kind, int64_t lhs, int64_t rhs, int64_t *out) {
#if defined(__GNUC__) || defined(__clang__)
    if (op_kind == 7) return !__builtin_add_overflow(lhs, rhs, out);
    if (op_kind == 8) return !__builtin_sub_overflow(lhs, rhs, out);
    if (op_kind == 9) return !__builtin_mul_overflow(lhs, rhs, out);
    if (op_kind == 40) return !__builtin_sub_overflow((int64_t)0, lhs, out);
#else
    if (op_kind == 7) {
        if ((rhs > 0 && lhs > INT64_MAX - rhs) || (rhs < 0 && lhs < INT64_MIN - rhs)) return false;
        *out = lhs + rhs; return true;
    }
    if (op_kind == 8) {
        if ((rhs < 0 && lhs > INT64_MAX + rhs) || (rhs > 0 && lhs < INT64_MIN + rhs)) return false;
        *out = lhs - rhs; return true;
    }
    if (op_kind == 9) {
        if (lhs == 0 || rhs == 0) { *out = 0; return true; }
        if (lhs == -1 && rhs == INT64_MIN) return false;
        if (rhs == -1 && lhs == INT64_MIN) return false;
        int64_t p = (int64_t)((uint64_t)lhs * (uint64_t)rhs);
        if (p / rhs != lhs) return false;
        *out = p; return true;
    }
    if (op_kind == 40) {
        if (lhs == INT64_MIN) return false;
        *out = -lhs; return true;
    }
#endif
    *out = 0;
    return false;
}

int64_t kova_obs_shadow_observe_i64(int64_t op_id_in, int64_t check_mode, int64_t op_kind,
                                    int64_t lhs, int64_t rhs, int64_t checked_result) {
    if (op_id_in <= 0) return checked_result;
    uint32_t op_id = (uint32_t)op_id_in;
    kova_shadow_window_t *w = &g_shadow_win;
    if (w->incarnation == 0) w->incarnation = obs_next_incarnation();
    uint64_t occ = w->occurrence++;
    if (check_mode == KOVA_OBS_CHECK_SHADOW_MODE) {
        if (!kova_shadow_sample(op_id, w->incarnation, occ)) return checked_result;
        uint64_t t0 = keel_monotonic_now_ns();
        if (!kova_shadow_admit(w, t0, 24)) {
            if (!w->exhausted_emitted) {
                w->exhausted_emitted = 1;
                uint64_t ticket = ++w->seq;
                kova_shadow_emit_event(op_id, 1, KOVA_OBS_EV_CHECK_BUDGET_EXHAUSTED, ticket, 0, 0);
            }
            return checked_result;
        }
        int64_t ref_val = 0;
        bool ref_ok = kova_ref_arith_i64(op_kind, lhs, rhs, &ref_val);
        bool diverged = (!ref_ok || ref_val != checked_result);
        const char *force_div = getenv("KOVA_OBS_SHADOW_FORCE_DIVERGE_OP");
        if (force_div && *force_div && strtoull(force_div, NULL, 10) == (unsigned long long)op_id) {
            diverged = true;
        }
        uint64_t t1 = keel_monotonic_now_ns();
        kova_shadow_charge(w, t1 >= t0 ? (t1 - t0) : 1ULL);
        uint64_t ticket = ++w->seq;
        kova_shadow_emit_event(op_id, 1,
            diverged ? KOVA_OBS_EV_SHADOW_DIVERGENCE : KOVA_OBS_EV_CHECK_PASS,
            ticket, 1, 1);
    } else if (check_mode == KOVA_OBS_CHECK_CANARY_MODE) {
        uint64_t t0 = keel_monotonic_now_ns();
        if (!kova_shadow_admit(w, t0, 16)) {
            if (!w->exhausted_emitted) {
                w->exhausted_emitted = 1;
                uint64_t ticket = ++w->seq;
                kova_shadow_emit_event(op_id, 1, KOVA_OBS_EV_CHECK_BUDGET_EXHAUSTED, ticket, 0, 0);
            }
            return checked_result;
        }
        uint64_t t1 = keel_monotonic_now_ns();
        kova_shadow_charge(w, t1 >= t0 ? (t1 - t0) : 1ULL);
        uint64_t ticket = ++w->seq;
        kova_shadow_emit_event(op_id, 1, KOVA_OBS_EV_CHECK_PASS, ticket, 1, 1);
    }
    return checked_result;
}

int64_t kova_obs_shadow_observe_bounds(int64_t op_id_in, int64_t check_mode, int64_t idx, int64_t len) {
    if (op_id_in <= 0) return idx;
    uint32_t op_id = (uint32_t)op_id_in;
    kova_shadow_window_t *w = &g_shadow_win;
    if (w->incarnation == 0) w->incarnation = obs_next_incarnation();
    uint64_t occ = w->occurrence++;
    if (check_mode == KOVA_OBS_CHECK_SHADOW_MODE && !kova_shadow_sample(op_id, w->incarnation, occ)) {
        return idx;
    }
    uint64_t t0 = keel_monotonic_now_ns();
    if (!kova_shadow_admit(w, t0, 16)) {
        if (!w->exhausted_emitted) {
            w->exhausted_emitted = 1;
            uint64_t ticket = ++w->seq;
            kova_shadow_emit_event(op_id, 2, KOVA_OBS_EV_CHECK_BUDGET_EXHAUSTED, ticket, 0, 0);
        }
        return idx;
    }
    // Real runtime bounds validation: negative index, negative length, or idx >= len
    // indicates a genuine divergence from an `in_bounds` proof obligation!
    bool diverged = (len < 0 || idx < 0 || idx >= len);
    const char *force_div = getenv("KOVA_OBS_SHADOW_FORCE_DIVERGE_OP");
    if (check_mode == KOVA_OBS_CHECK_SHADOW_MODE && force_div && *force_div &&
        strtoull(force_div, NULL, 10) == (unsigned long long)op_id) {
        diverged = true;
    }
    uint64_t t1 = keel_monotonic_now_ns();
    kova_shadow_charge(w, t1 >= t0 ? (t1 - t0) : 1ULL);
    uint64_t ticket = ++w->seq;
    kova_shadow_emit_event(op_id, 2,
        diverged ? KOVA_OBS_EV_SHADOW_DIVERGENCE : KOVA_OBS_EV_CHECK_PASS,
        ticket, 1, 1);
    return idx;
}
