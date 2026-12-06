#if defined(__linux__)
#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#elif defined(__APPLE__)
#ifndef _DARWIN_C_SOURCE
#define _DARWIN_C_SOURCE
#endif
#endif

#include "keel/runtime/rt_obs_stub.h"
#include "rt_atomic.h"

#include <stdlib.h>
#include <string.h>
#include <time.h>

#if defined(_WIN32)
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <windows.h>
#endif

#if defined(_WIN32) || defined(KEEL_OBS_TEST_WINDOWS_TRANSPORT)
struct obs_windows_transport;
static int obs_windows_serve(keel_obs_stub_t *stub);
void keel_obs_windows_stop(keel_obs_stub_t *stub);
#endif

#if !defined(_WIN32)
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <sys/file.h>
#include <sys/mman.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <sys/un.h>
#if !defined(__linux__)
#include <sys/wait.h>
#endif
#if defined(__linux__)
#include <stdio.h>
#endif
#include <unistd.h>
#endif

#if defined(__BYTE_ORDER__) && __BYTE_ORDER__ != __ORDER_LITTLE_ENDIAN__
#error "KeelObsWire requires a little-endian target"
#endif

#if defined(__GNUC__) || defined(__clang__)
#define OBS_LIKELY(condition) __builtin_expect(!!(condition), 1)
#else
#define OBS_LIKELY(condition) (condition)
#endif

#if !defined(_WIN32)
#if defined(__APPLE__)
#define OBS_MAP_ANON MAP_ANON
#define OBS_RING_RELEASE MADV_FREE_REUSABLE
#define OBS_RING_REUSE MADV_FREE_REUSE
#else
#define OBS_MAP_ANON MAP_ANONYMOUS
#define OBS_RING_RELEASE MADV_DONTNEED
#endif
#endif

_Static_assert(sizeof(keel_obs_wire_hdr_t) == 32, "wire header layout");
_Static_assert(offsetof(keel_obs_wire_hdr_t, crc32) == 28, "wire CRC offset");
_Static_assert(sizeof(keel_obs_pred_insn_t) == 16, "predicate layout");
_Static_assert(sizeof(keel_obs_event_rec_t) == 64, "event record layout");
_Static_assert(offsetof(keel_obs_entity_snap_t, async_sites) == 52,
               "entity snapshot field offsets");
_Static_assert(offsetof(keel_obs_entity_snap_t, async_sites) + sizeof(((keel_obs_entity_snap_t*)0)->async_sites)
               == KEEL_OBS_ENTITY_WIRE_BYTES, "entity snapshot wire size");

static uint32_t crc_bytes(uint32_t crc, const unsigned char *bytes, size_t len) {
    for (size_t i = 0; i < len; ++i) {
        crc ^= bytes[i];
        for (unsigned bit = 0; bit < 8; ++bit)
            crc = (crc >> 1) ^ (0xedb88320u & (0u - (crc & 1u)));
    }
    return crc;
}

uint32_t keel_obs_wire_crc32(const keel_obs_wire_hdr_t *header, const void *payload) {
    const uint32_t zero = 0;
    uint32_t crc = crc_bytes(UINT32_MAX, (const unsigned char *)header,
                             offsetof(keel_obs_wire_hdr_t, crc32));
    crc = crc_bytes(crc, (const unsigned char *)&zero, sizeof(zero));
    return ~crc_bytes(crc, payload, header->payload_len);
}

bool keel_obs_pred_verify(const keel_obs_pred_insn_t *plan, uint32_t count,
                          uint64_t allowed_field_mask, uint64_t sensitive_mask) {
    if (!plan || !count || count > KEEL_OBS_PRED_MAX)
        return false;

    const uint64_t readable = allowed_field_mask & ~sensitive_mask;
    unsigned initialized = 0;
    for (uint32_t i = 0; i < count; ++i) {
        const keel_obs_pred_insn_t p = plan[i];
        if ((p.dst | p.src0 | p.src1) >= 16 || p.op > KEEL_OBS_PRED_RET)
            return false;
        if (p.op == KEEL_OBS_PRED_NOP)
            continue;
        if (p.op == KEEL_OBS_PRED_LOAD_FIELD &&
            (p.field_idx >= KEEL_OBS_FIELD_COUNT || !(readable & (UINT64_C(1) << p.field_idx))))
            return false;
        if (p.op >= KEEL_OBS_PRED_EQ && !(initialized & (1u << p.src0)))
            return false;
        if (p.op >= KEEL_OBS_PRED_EQ && p.op <= KEEL_OBS_PRED_BITAND &&
            p.op != KEEL_OBS_PRED_NOT && !(initialized & (1u << p.src1)))
            return false;
        if (p.op == KEEL_OBS_PRED_RET)
            return i + 1 == count;
        initialized |= 1u << p.dst;
    }
    return false;
}

bool keel_obs_pred_eval(const keel_obs_pred_insn_t *plan, uint32_t count,
                        keel_obs_scalars_t scalars) {
    int64_t regs[16] = {0};
    for (uint32_t i = 0; i < count; ++i) {
        const keel_obs_pred_insn_t p = plan[i];
        const int64_t a = regs[p.src0], b = regs[p.src1];
        int64_t value;
        switch (p.op) {
        case KEEL_OBS_PRED_NOP: continue;
        case KEEL_OBS_PRED_LOAD_FIELD: value = scalars.values[p.field_idx]; break;
        case KEEL_OBS_PRED_CONST_I64: value = p.imm; break;
        case KEEL_OBS_PRED_EQ: value = a == b; break;
        case KEEL_OBS_PRED_NE: value = a != b; break;
        case KEEL_OBS_PRED_LT: value = a < b; break;
        case KEEL_OBS_PRED_LE: value = a <= b; break;
        case KEEL_OBS_PRED_GT: value = a > b; break;
        case KEEL_OBS_PRED_GE: value = a >= b; break;
        case KEEL_OBS_PRED_AND: value = a && b; break;
        case KEEL_OBS_PRED_OR: value = a || b; break;
        case KEEL_OBS_PRED_NOT: value = !a; break;
        case KEEL_OBS_PRED_BITAND: value = a & b; break;
        case KEEL_OBS_PRED_RET: return a != 0;
        default: return false;
        }
        regs[p.dst] = value;
    }
    return false;
}

/* Slot 2 is reserved for sensitive data. Isolate sites also mask slot 1.
 * All other allowed inputs are numeric runtime metadata. */
#define SITE(id, sensitive) {id, id, 7, sensitive}
const keel_obs_tier0_site_t keel_obs_tier0_sites[KEEL_OBS_TIER0_COUNT] = {
    SITE(KEEL_OBS_ISLAND_CREATE, 4), SITE(KEEL_OBS_ISLAND_FREEZE, 4),
    SITE(KEEL_OBS_ISLAND_ADOPT, 4), SITE(KEEL_OBS_ISLAND_EVACUATE, 4),
    SITE(KEEL_OBS_ISLAND_CHUNK_SLOW, 4), SITE(KEEL_OBS_ISLAND_RELEASE, 4),
    SITE(KEEL_OBS_GC_SWEEP_BEGIN, 4), SITE(KEEL_OBS_GC_SWEEP_END, 4),
    SITE(KEEL_OBS_GC_PIN_DELAY, 4), SITE(KEEL_OBS_TASK_SPAWN, 4),
    SITE(KEEL_OBS_TASK_PARK, 4), SITE(KEEL_OBS_TASK_YIELD, 4),
    SITE(KEEL_OBS_TASK_SUSPEND, 4), SITE(KEEL_OBS_TASK_RESUME, 4),
    SITE(KEEL_OBS_TASK_STACKFUL_FALLBACK, 4), SITE(KEEL_OBS_TASK_COMPLETE, 4),
    SITE(KEEL_OBS_ISOLATE_FAULT, 6), SITE(KEEL_OBS_ISOLATE_DECISION, 6),
    SITE(KEEL_OBS_SCOPE_CANCEL, 4), SITE(KEEL_OBS_SCOPE_CANCEL_DELIVER, 4),
    SITE(KEEL_OBS_LOCK_CONTENDED, 4), SITE(KEEL_OBS_LOCK_ACQUIRE, 4),
    SITE(KEEL_OBS_LOCK_RELEASE, 4), SITE(KEEL_OBS_IO_SUBMIT, 4),
    SITE(KEEL_OBS_IO_CANCEL, 4), SITE(KEEL_OBS_IO_CANCEL_COMPLETE, 4),
    SITE(KEEL_OBS_IO_COMPLETE, 4), SITE(KEEL_OBS_IO_ORPHAN_CQE, 4),
};
#undef SITE

_Static_assert(KEEL_ATOMIC_ALWAYS_LOCK_FREE(unsigned int, ATOMIC_INT_LOCK_FREE) &&
               KEEL_ATOMIC_ALWAYS_LOCK_FREE(bool, ATOMIC_BOOL_LOCK_FREE),
               "worker publication and ring indexes must be lock-free");
_Static_assert(sizeof(keel_obs_tier0_site_t) == 8, "manifest site layout");
_Static_assert(offsetof(keel_obs_open_req_t, plan) == 96, "open lease prefix layout");
_Static_assert(offsetof(keel_obs_page_t, records) == 8, "ring page prefix layout");
_Static_assert(sizeof(keel_obs_read_state_t) == sizeof(uint32_t), "read window state layout");
_Static_assert(offsetof(keel_obs_read_page_t, count) + sizeof(uint32_t) ==
               KEEL_OBS_READ_PAGE_WIRE_PREFIX, "read window wire prefix layout");

typedef struct {
    _Alignas(64) _Atomic bool reading_plan;
    _Atomic bool exhausted;
    /* One publication for the drop count (upper half) and head (lower half).
     * Both counters are bounded by the uint32_t attempt budget per lease. */
    _Atomic uint64_t published;
    _Atomic uint32_t tail;
    uint32_t attempts;
    uint32_t page_units;
} obs_worker_t;

typedef struct {
    uint8_t key[16];
    uint64_t expires;
} obs_key_t;

struct keel_obs_stub {
    keel_obs_config_t config;
    uint64_t next_snapshot;
    _Atomic uint32_t active_site;
    _Atomic uint64_t disabled_gen;
    uint64_t expires;
    uint64_t next_admit;
    uint64_t cooldown_until;
    uint64_t probe_until;
    keel_obs_breaker_state_t state;
    uint32_t used_keys;
    uint32_t count;
    uint32_t projection;
    keel_obs_pred_insn_t plan[KEEL_OBS_PRED_MAX];
    obs_key_t keys[KEEL_OBS_MAX_LEASE_KEYS];
    size_t ring_bytes;
    bool rings_live;
    keel_obs_event_rec_t *rings;
    obs_worker_t *workers;
#if defined(_WIN32) || defined(KEEL_OBS_TEST_WINDOWS_TRANSPORT)
    struct obs_windows_transport *windows_transport;
#endif
#if !defined(_WIN32)
    int listener;
    uid_t peer_uid;
    char socket_path[sizeof(((struct sockaddr_un *)0)->sun_path)];
#endif
};

#if !defined(_WIN32)
static uint64_t obs_monotonic_now(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) == 0)
        return (uint64_t)ts.tv_sec * UINT64_C(1000000000) + (uint64_t)ts.tv_nsec;
    return UINT64_MAX;
}
#endif

static uint64_t obs_now(const keel_obs_stub_t *stub) {
    if (stub->config.clock)
        return stub->config.clock(stub->config.clock_ctx);
#if !defined(_WIN32)
    return obs_monotonic_now();
#else
    /* Match the native runtime's QPC epoch and the Windows client clock. The
     * standalone stub must not pull in the carrier/scheduler archive. */
    LARGE_INTEGER counter, frequency;
    if (QueryPerformanceCounter(&counter) && QueryPerformanceFrequency(&frequency) &&
        counter.QuadPart >= 0 && frequency.QuadPart > 0) {
        const uint64_t ticks = (uint64_t)counter.QuadPart;
        const uint64_t hz = (uint64_t)frequency.QuadPart;
        const uint64_t seconds = ticks / hz;
        const uint64_t ns = (uint64_t)((long double)(ticks % hz) * 1000000000 / hz);
        if (seconds <= (UINT64_MAX - ns) / UINT64_C(1000000000))
            return seconds * UINT64_C(1000000000) + ns;
    }
    return UINT64_MAX;
#endif
}

static uint64_t deadline(uint64_t now, uint64_t duration) {
    return duration > UINT64_MAX - now ? UINT64_MAX : now + duration;
}

keel_obs_stub_t *keel_obs_init(const keel_obs_config_t *config) {
    if (!config)
        return NULL;
    const uint32_t cap = config->ring_capacity;
    const uint32_t workers = config->worker_count;
    size_t pool = config->pool_bytes ? config->pool_bytes : KEEL_OBS_MAX_POOL_BYTES;
    const keel_obs_auth_t zero_auth = {0};
    if (!workers || !cap || (cap & (cap - 1)) || !config->attempts_per_worker ||
        !config->page_units_per_worker || config->probe_units < 2 ||
        config->probe_units / 2 > config->attempts_per_worker ||
        config->probe_units - config->probe_units / 2 > config->page_units_per_worker ||
        !config->soft_pressure || config->hard_pressure <= config->soft_pressure ||
        !config->budget_window_ns || !config->cooldown_ns || !config->probe_window_ns ||
        config->max_ttl_ns < config->probe_window_ns ||
        memcmp(config->auth.token, zero_auth.token, KEEL_OBS_TOKEN_BYTES) == 0 ||
        memcmp(config->auth.build_id, zero_auth.build_id, KEEL_OBS_BUILD_ID_BYTES) == 0 ||
        pool > KEEL_OBS_MAX_POOL_BYTES || pool < sizeof(keel_obs_stub_t))
        return NULL;
    const size_t overhead = sizeof(keel_obs_stub_t) + _Alignof(obs_worker_t) - 1;
    if (pool < overhead || cap > pool / sizeof(keel_obs_event_rec_t))
        return NULL;
    const size_t slice = sizeof(obs_worker_t) + cap * sizeof(keel_obs_event_rec_t);
    if (workers > (pool - overhead) / slice)
        return NULL;
    const size_t ring_bytes =
        ((size_t)workers * cap * sizeof(keel_obs_event_rec_t) + 4095) & ~(size_t)4095;
    /* Worker publication flags must remain valid between leases. */
    keel_obs_stub_t *stub = calloc(1, overhead + workers * sizeof(obs_worker_t));
    if (!stub)
        return NULL;

    stub->config = *config;
    stub->ring_bytes = ring_bytes;
#if !defined(_WIN32)
    /* Reserve the ring budget once without touching pages. Admission only
     * faults in already-reserved pages and reclaim releases them with madvise. */
    stub->rings = mmap(NULL, stub->ring_bytes, PROT_READ | PROT_WRITE,
                       MAP_PRIVATE | OBS_MAP_ANON, -1, 0);
    if (stub->rings == MAP_FAILED) {
        free(stub);
        return NULL;
    }
#endif
#if !defined(_WIN32)
    stub->listener = -1;
    stub->peer_uid = config->peer_uid_configured ? (uid_t)config->peer_uid : geteuid();
#endif
    const uintptr_t mask = _Alignof(obs_worker_t) - 1;
    const size_t padding = (-(uintptr_t)(stub + 1)) & mask;
    stub->workers = (void *)((unsigned char *)(stub + 1) + padding);
    atomic_init(&stub->active_site, 0);
    atomic_init(&stub->disabled_gen, 0);
    for (uint32_t i = 0; i < workers; ++i) {
        obs_worker_t *w = &stub->workers[i];
        atomic_init(&w->reading_plan, false);
        atomic_init(&w->exhausted, false);
        atomic_init(&w->published, 0);
        atomic_init(&w->tail, 0);
    }
    return stub;
}

void keel_obs_destroy(keel_obs_stub_t *stub) {
#if defined(_WIN32) || defined(KEEL_OBS_TEST_WINDOWS_TRANSPORT)
    keel_obs_windows_stop(stub);
#endif
#if !defined(_WIN32)
    if (stub && stub->listener >= 0) {
        close(stub->listener);
        unlink(stub->socket_path);
    }
#endif
    if (stub) {
#if !defined(_WIN32)
        if (stub->rings)
            munmap(stub->rings, stub->ring_bytes);
#else
        free(stub->rings);
#endif
    }
    free(stub);
}

static void retire(keel_obs_stub_t *stub) {
    atomic_store(&stub->active_site, 0);
}

/* Once the gate is zero, the controller can reclaim the rings or reuse the plan after
 * observing each reader quiescent. The worker announces before rechecking the
 * gate. Sequential consistency prevents both sides from missing each other. */
static bool workers_quiescent(const keel_obs_stub_t *stub) {
    for (uint32_t i = 0; i < stub->config.worker_count; ++i) {
        if (atomic_load(&stub->workers[i].reading_plan))
            return false;
    }
    return true;
}

static void reclaim_retired_rings(keel_obs_stub_t *stub) {
    if (stub->rings_live && !atomic_load(&stub->active_site) && workers_quiescent(stub)) {
#if !defined(_WIN32)
        madvise(stub->rings, stub->ring_bytes, OBS_RING_RELEASE);
#else
        free(stub->rings);
        stub->rings = NULL;
#endif
        stub->rings_live = false;
    }
}

static uint32_t enter_plan(keel_obs_stub_t *stub, obs_worker_t *worker) {
    atomic_store(&worker->reading_plan, true);
    return atomic_load(&stub->active_site);
}

void keel_obs_worker_tick(keel_obs_stub_t *stub, uint32_t worker_id) {
    if (OBS_LIKELY(!atomic_load_explicit(&stub->active_site, memory_order_relaxed)))
        return;
    if (worker_id >= stub->config.worker_count)
        return;
    obs_worker_t *worker = &stub->workers[worker_id];
    if (enter_plan(stub, worker) && obs_now(stub) >= stub->expires)
        retire(stub);
    atomic_store(&worker->reading_plan, false);
}

static keel_obs_event_rec_t *ring_slot(keel_obs_stub_t *stub, uint32_t worker,
                                       uint32_t offset) {
    uint32_t cap = stub->config.ring_capacity;
    return &stub->rings[worker * cap + (offset & (cap - 1))];
}

keel_obs_emit_result_t keel_obs_emit(keel_obs_stub_t *stub, uint32_t worker_id,
                                     keel_obs_event_rec_t event) {
    const uint32_t active = atomic_load_explicit(&stub->active_site, memory_order_relaxed);
    if (OBS_LIKELY(!active))
        return KEEL_OBS_EMIT_INACTIVE;
    if (active != event.site_id || worker_id >= stub->config.worker_count)
        return KEEL_OBS_EMIT_INACTIVE;
    /* Pair with lease publication before checking the reset worker budget. */
    atomic_thread_fence(memory_order_acquire);
    obs_worker_t *worker = &stub->workers[worker_id];
    if (atomic_load_explicit(&worker->exhausted, memory_order_relaxed))
        return KEEL_OBS_EMIT_THROTTLED;

    keel_obs_emit_result_t result = KEEL_OBS_EMIT_INACTIVE;
    if (enter_plan(stub, worker) == event.site_id && worker->attempts) {
        event.mono_ns = obs_now(stub);
        if (event.mono_ns >= stub->expires) {
            retire(stub);
        } else {
            if (--worker->attempts == 0)
                atomic_store_explicit(&worker->exhausted, true, memory_order_relaxed);
            keel_obs_scalars_t scalars;
            for (uint32_t i = 0; i < KEEL_OBS_FIELD_COUNT; ++i)
                scalars.values[i] = event.fields[i] =
                    (stub->projection & (1u << i)) ? event.fields[i] : 0;
            result = KEEL_OBS_EMIT_FILTERED;
            if (keel_obs_pred_eval(stub->plan, stub->count, scalars)) {
                uint64_t published = atomic_load_explicit(&worker->published, memory_order_relaxed);
                uint32_t head = (uint32_t)published;
                uint32_t tail = atomic_load_explicit(&worker->tail, memory_order_acquire);
                if (head - tail == stub->config.ring_capacity) {
                    atomic_store_explicit(&worker->published, published + (UINT64_C(1) << 32),
                                          memory_order_release);
                    result = KEEL_OBS_EMIT_DROPPED;
                } else {
                    event.worker_id = worker_id;
                    event.event_kind = (uint16_t)event.site_id;
                    *ring_slot(stub, worker_id, head) = event;
                    atomic_store_explicit(&worker->published, published + 1, memory_order_release);
                    result = KEEL_OBS_EMIT_RECORDED;
                }
            }
        }
    }
    atomic_store(&worker->reading_plan, false);
    return result;
}

static void trip(keel_obs_stub_t *stub, uint64_t now) {
    retire(stub);
    atomic_fetch_add_explicit(&stub->disabled_gen, 1, memory_order_relaxed);
    stub->state = KEEL_OBS_OPEN;
    stub->cooldown_until = deadline(now, stub->config.cooldown_ns);
    stub->probe_until = 0;
}

keel_obs_breaker_state_t keel_obs_health(keel_obs_stub_t *stub, uint32_t pressure) {
    const uint64_t now = obs_now(stub);
    if (atomic_load(&stub->active_site) && now >= stub->expires)
        retire(stub);
    const uint32_t soft = stub->config.soft_pressure;
    const uint32_t hard = stub->config.hard_pressure;
    const bool probe_exhausted = stub->probe_until &&
        atomic_load_explicit(&stub->workers[0].exhausted, memory_order_relaxed);
    if (!stub->probe_until && atomic_load(&stub->active_site)) {
        for (uint32_t i = 0; i < stub->config.worker_count && pressure < hard; ++i)
            pressure += atomic_load_explicit(&stub->workers[i].exhausted, memory_order_relaxed);
    }
    if (now == UINT64_MAX)
        pressure = UINT32_MAX;
    if (stub->state == KEEL_OBS_OPEN) {
        if (now >= stub->cooldown_until && pressure < soft)
            stub->state = KEEL_OBS_HALF_OPEN;
    } else if (probe_exhausted || pressure >= hard ||
               (pressure >= soft && stub->state != KEEL_OBS_CLOSED)) {
        trip(stub, now);
    } else if (pressure >= soft) {
        retire(stub);
        stub->state = KEEL_OBS_DEGRADED;
    } else if (stub->state == KEEL_OBS_DEGRADED ||
               (stub->probe_until && now >= stub->probe_until)) {
        retire(stub);
        stub->probe_until = 0;
        stub->state = KEEL_OBS_CLOSED;
    }
    reclaim_retired_rings(stub);
    return stub->state;
}

static keel_obs_status_t open_lease(keel_obs_stub_t *stub, keel_obs_payload_t *body,
                                    uint32_t len, uint32_t *out, uint64_t now, uint32_t *admission) {
    keel_obs_open_req_t *req = &body->open;
    const uint32_t prefix = offsetof(keel_obs_open_req_t, plan);
    if (stub->state == KEEL_OBS_OPEN)
        return KEEL_OBS_BREAKER_OPEN;
    if (now == UINT64_MAX)
        return KEEL_OBS_UNAVAILABLE;
    if (len < prefix || req->count > KEEL_OBS_PRED_MAX ||
        len != prefix + req->count * sizeof(req->plan[0]))
        return KEEL_OBS_BAD_REQUEST;

    const uint32_t active = atomic_load(&stub->active_site);
    for (uint32_t i = 0; i < stub->used_keys; ++i) {
        if (memcmp(stub->keys[i].key, req->idempotency_key, sizeof(req->idempotency_key)) == 0) {
            body->lease = (keel_obs_lease_t){i + 1, stub->keys[i].expires};
            *out = sizeof(body->lease);
            if (!active || i + 1 != stub->used_keys)
                return KEEL_OBS_EXPIRED;
            *admission = KEEL_OBS_WIRE_LEASE_REPLAYED;
            return KEEL_OBS_OK;
        }
    }

    const bool probe = stub->state == KEEL_OBS_HALF_OPEN;
    if (active || stub->state == KEEL_OBS_DEGRADED || stub->probe_until ||
        (!probe && now < stub->next_admit) || stub->used_keys == KEEL_OBS_MAX_LEASE_KEYS)
        return KEEL_OBS_DENIED;

    const uint32_t site = req->site_id;
    uint64_t ttl = req->ttl_ns;
    if (!site || site > KEEL_OBS_TIER0_COUNT || !ttl || ttl > stub->config.max_ttl_ns ||
        (probe && ttl < stub->config.probe_window_ns))
        return KEEL_OBS_BAD_REQUEST;
    const keel_obs_tier0_site_t *anchor = &keel_obs_tier0_sites[site - 1];
    if (!keel_obs_pred_verify(req->plan, req->count, anchor->allowed_field_mask,
                              anchor->sensitive_mask))
        return KEEL_OBS_BAD_REQUEST;

    if (!workers_quiescent(stub))
        return KEEL_OBS_UNAVAILABLE;

    if (!stub->rings_live) {
#if defined(_WIN32)
        stub->rings = malloc(stub->ring_bytes);
        if (!stub->rings)
            return KEEL_OBS_UNAVAILABLE;
#elif defined(__APPLE__)
        madvise(stub->rings, stub->ring_bytes, OBS_RING_REUSE);
#endif
        /* Fault in the pages on the controller before workers publish events. */
        for (size_t i = 0; i < stub->ring_bytes; i += 4096)
            ((volatile unsigned char *)stub->rings)[i] = 0;
        stub->rings_live = true;
    }

    for (uint32_t i = 0; i < stub->config.worker_count; ++i) {
        obs_worker_t *w = &stub->workers[i];
        w->attempts = probe ? (i == 0 ? stub->config.probe_units / 2 : 0)
                            : stub->config.attempts_per_worker;
        w->page_units = probe ? (i == 0 ? stub->config.probe_units - w->attempts : 0)
                              : stub->config.page_units_per_worker;
        atomic_store_explicit(&w->published, 0, memory_order_relaxed);
        atomic_store_explicit(&w->tail, 0, memory_order_relaxed);
        atomic_store_explicit(&w->exhausted, false, memory_order_relaxed);
    }

    stub->projection = anchor->allowed_field_mask & ~anchor->sensitive_mask;
    stub->count = req->count;
    memcpy(stub->plan, req->plan, req->count * sizeof(req->plan[0]));
    if (probe)
        ttl = stub->config.probe_window_ns;
    stub->expires = deadline(now, ttl);
    stub->next_admit = deadline(now, stub->config.budget_window_ns);
    stub->probe_until = probe ? stub->expires : 0;
    obs_key_t *entry = &stub->keys[stub->used_keys++];
    memcpy(entry->key, req->idempotency_key, sizeof(entry->key));
    entry->expires = stub->expires;
    atomic_store(&stub->active_site, site);

    body->lease = (keel_obs_lease_t){stub->used_keys, stub->expires};
    *out = sizeof(body->lease);
    *admission = KEEL_OBS_WIRE_LEASE_FRESH;
    return KEEL_OBS_OK;
}

static bool valid_poll(const keel_obs_stub_t *stub, const keel_obs_poll_req_t *req) {
    return req->worker_id < stub->config.worker_count && req->limit &&
           req->limit <= KEEL_OBS_PAGE_MAX;
}

static uint32_t read_ring(keel_obs_stub_t *stub, uint32_t i, uint32_t limit,
                          keel_obs_read_window_t *window, keel_obs_event_rec_t *records) {
    obs_worker_t *w = &stub->workers[i];
    /* The control thread owns tail. One acquire fixes the producer boundary
     * before we copy any records or release slots for reuse. */
    const uint32_t tail = atomic_load_explicit(&w->tail, memory_order_relaxed);
    const uint64_t published = atomic_load_explicit(&w->published, memory_order_acquire);
    const uint32_t head = (uint32_t)published;
    *window = (keel_obs_read_window_t){tail, head, (uint32_t)(published >> 32),
                                      KEEL_OBS_READ_BUDGET_EXHAUSTED};
    if (!w->page_units)
        return 0;
    --w->page_units;
    uint32_t count = head - tail;
    if (count > limit)
        count = limit;
    if (count > w->page_units)
        count = w->page_units;
    w->page_units -= count;
    for (uint32_t j = 0; j < count; ++j)
        records[j] = *ring_slot(stub, i, tail + j);
    atomic_store_explicit(&w->tail, tail + count, memory_order_release);
    if (tail + count == head)
        window->state = KEEL_OBS_READ_DONE;
    else if (w->page_units >= 2)
        window->state = KEEL_OBS_READ_MORE;
    return count;
}

static keel_obs_status_t poll_ring(keel_obs_stub_t *stub, keel_obs_payload_t *body,
                                   uint32_t input, uint32_t *out) {
    if (!valid_poll(stub, &body->poll))
        return KEEL_OBS_BAD_REQUEST;
    const uint32_t i = body->poll.worker_id;
    const uint32_t limit = body->poll.limit;
    if (input != sizeof(body->poll)) {
        uint32_t mode;
        memcpy(&mode, body->evidence + sizeof(body->poll), sizeof(mode));
        if (mode != KEEL_OBS_POLL_WINDOW)
            return KEEL_OBS_BAD_REQUEST;
        keel_obs_read_page_t page;
        page.count = read_ring(stub, i, limit, &page.window, page.records);
        memcpy(body->evidence, &page, KEEL_OBS_READ_PAGE_WIRE_PREFIX);
        const uint32_t record_bytes = page.count * sizeof(page.records[0]);
        memcpy(body->evidence + KEEL_OBS_READ_PAGE_WIRE_PREFIX, page.records, record_bytes);
        *out = KEEL_OBS_READ_PAGE_WIRE_PREFIX + record_bytes;
        return KEEL_OBS_OK;
    }
    const obs_worker_t *w = &stub->workers[i];
    if (!w->page_units)
        return KEEL_OBS_PARTIAL;
    keel_obs_read_window_t window;
    const uint32_t count = read_ring(stub, i, limit, &window, body->page.records);
    body->page.count = count;
    /* Legacy replies sample cumulative drops after consuming the page. */
    body->page.dropped = (uint32_t)(atomic_load_explicit(&w->published, memory_order_relaxed) >> 32);
    *out = (uint32_t)(offsetof(keel_obs_page_t, records) + count * sizeof(body->page.records[0]));
    return body->page.dropped || window.state != KEEL_OBS_READ_DONE ? KEEL_OBS_PARTIAL : KEEL_OBS_OK;
}

static bool auth_matches(const keel_obs_auth_t *actual, const keel_obs_auth_t *expected) {
    unsigned diff = 0;
    for (uint32_t i = 0; i < KEEL_OBS_TOKEN_BYTES; ++i)
        diff |= actual->token[i] ^ expected->token[i];
    return !diff && memcmp(actual->build_id, expected->build_id, KEEL_OBS_BUILD_ID_BYTES) == 0;
}

static uint64_t refresh_lease(keel_obs_stub_t *stub) {
    const uint64_t now = obs_now(stub);
    if (now >= stub->expires && atomic_load(&stub->active_site))
        retire(stub);
    reclaim_retired_rings(stub);
    return now;
}

keel_obs_status_t keel_obs_read_ring(keel_obs_stub_t *stub, const keel_obs_poll_req_t *req,
                                     keel_obs_read_page_t *page) {
    if (!stub || !req || !page)
        return KEEL_OBS_BAD_REQUEST;
    if (!auth_matches(&req->auth, &stub->config.auth))
        return KEEL_OBS_DENIED;
    refresh_lease(stub);
    if (!atomic_load(&stub->active_site) || req->lease_id != stub->used_keys)
        return KEEL_OBS_EXPIRED;
    if (!valid_poll(stub, req))
        return KEEL_OBS_BAD_REQUEST;
    page->count = read_ring(stub, req->worker_id, req->limit, &page->window, page->records);
    return KEEL_OBS_OK;
}

static keel_obs_status_t request(keel_obs_stub_t *stub, uint16_t opcode,
                                 keel_obs_payload_t *body, uint32_t *len, uint32_t *admission) {
    const uint32_t input = *len;
    *len = 0;
    if (opcode == KEEL_OBS_OP_GET_MANIFEST) {
        if (input)
            return KEEL_OBS_BAD_REQUEST;
        memcpy(body->manifest.build_id, stub->config.auth.build_id, KEEL_OBS_BUILD_ID_BYTES);
        memcpy(body->manifest.sites, keel_obs_tier0_sites, sizeof(keel_obs_tier0_sites));
        *len = sizeof(body->manifest);
        return KEEL_OBS_OK;
    }
    if (opcode < KEEL_OBS_OP_OVERVIEW || opcode > KEEL_OBS_OP_POLL_RING ||
        input < sizeof(body->auth) || input > sizeof(*body))
        return KEEL_OBS_BAD_REQUEST;
    if (!auth_matches(&body->auth, &stub->config.auth))
        return KEEL_OBS_DENIED;
    const uint64_t now = refresh_lease(stub);

    switch (opcode) {
    case KEEL_OBS_OP_OVERVIEW:
        if (input != sizeof(body->auth))
            return KEEL_OBS_BAD_REQUEST;
        if (stub->config.snapshot && stub->state == KEEL_OBS_CLOSED && now >= stub->next_snapshot) {
            stub->next_snapshot = deadline(now, stub->config.budget_window_ns);
            return stub->config.snapshot(stub->config.snapshot_ctx, opcode, 0, 0,
                                         stub->config.auth.build_id, body->evidence, len);
        }
        body->overview = (keel_obs_overview_t){
            stub->cooldown_until,
            atomic_load_explicit(&stub->disabled_gen, memory_order_relaxed),
            stub->state,
            stub->config.worker_count
        };
        *len = sizeof(body->overview);
        return KEEL_OBS_OK;
    case KEEL_OBS_OP_OPEN_LEASE:
        return open_lease(stub, body, input, len, now, admission);
    case KEEL_OBS_OP_DRILL_DOWN:
    case KEEL_OBS_OP_CAUSAL_SLICE: {
        if (!stub->config.snapshot) return KEEL_OBS_UNAVAILABLE;
        const bool drill = opcode == KEEL_OBS_OP_DRILL_DOWN;
        if (input != offsetof(keel_obs_snapshot_req_t, generation) + (drill ? sizeof(uint32_t) : 0) ||
            !body->snapshot.entity_or_tag || (drill && !body->snapshot.generation)) return KEEL_OBS_BAD_REQUEST;
        if (!atomic_load(&stub->active_site) || body->snapshot.lease_id != stub->used_keys) return KEEL_OBS_EXPIRED;
        if (stub->state == KEEL_OBS_DEGRADED || stub->state == KEEL_OBS_OPEN) return KEEL_OBS_BREAKER_OPEN;
        const uint32_t charge = KEEL_OBS_SNAPSHOT_PAGES + KEEL_OBS_PAGE_MAX;
        const uint32_t workers = stub->config.worker_count < KEEL_OBS_SNAPSHOT_WORKERS ?
            stub->config.worker_count : KEEL_OBS_SNAPSHOT_WORKERS;
        for (uint32_t i = 0; i < workers; ++i)
            if (stub->workers[i].page_units < charge) return KEEL_OBS_PARTIAL;
        for (uint32_t i = 0; i < workers; ++i) stub->workers[i].page_units -= charge;
        const keel_obs_status_t status = stub->config.snapshot(stub->config.snapshot_ctx, opcode,
            body->snapshot.entity_or_tag, drill ? body->snapshot.generation : 0,
            stub->config.auth.build_id, body->evidence, len);
        if (obs_now(stub) < stub->expires) return status;
        *len = 0;
        retire(stub);
        return KEEL_OBS_EXPIRED;
    }
    case KEEL_OBS_OP_CLOSE_LEASE:
    case KEEL_OBS_OP_POLL_RING: {
        const bool close = opcode == KEEL_OBS_OP_CLOSE_LEASE;
        if (input != (close ? sizeof(body->close) : sizeof(body->poll)) &&
            (close || input != sizeof(body->poll) + sizeof(uint32_t)))
            return KEEL_OBS_BAD_REQUEST;
        uint64_t id = close ? body->close.lease_id : body->poll.lease_id;
        if (!atomic_load(&stub->active_site) || id != stub->used_keys)
            return KEEL_OBS_EXPIRED;
        if (!close)
            return poll_ring(stub, body, input, len);
        if (stub->state == KEEL_OBS_HALF_OPEN)
            trip(stub, now);
        else
            retire(stub);
        reclaim_retired_rings(stub);
        return KEEL_OBS_OK;
    }
    default:
        return KEEL_OBS_UNAVAILABLE;
    }
}

keel_obs_status_t keel_obs_request(keel_obs_stub_t *stub, uint16_t opcode,
                                    keel_obs_payload_t *body, uint32_t *len) {
    uint32_t admission = 0;
    return request(stub, opcode, body, len, &admission);
}

#if !defined(_WIN32)
static bool peer_matches(int fd, uid_t expected) {
#if defined(__linux__)
    struct ucred peer;
    socklen_t len = sizeof(peer);
    return getsockopt(fd, SOL_SOCKET, SO_PEERCRED, &peer, &len) == 0 &&
           len == sizeof(peer) && peer.uid == expected;
#else
    uid_t uid;
    gid_t gid;
    return getpeereid(fd, &uid, &gid) == 0 && uid == expected;
#endif
}

static socklen_t uds_address(struct sockaddr_un *addr, int directory_fd, const char *name) {
    const size_t name_length = strnlen(name, sizeof(addr->sun_path));
    if (name_length == sizeof(addr->sun_path))
        return 0;
#if defined(__linux__)
    const int len = snprintf(addr->sun_path, sizeof(addr->sun_path), "/proc/self/fd/%d/%s",
                             directory_fd, name);
    if (len < 0 || (size_t)len >= sizeof(addr->sun_path))
        return 0;
#else
    (void)directory_fd;
    const size_t len = name_length;
    memcpy(addr->sun_path, name, len + 1);
#endif
    addr->sun_family = AF_UNIX;
    const socklen_t size = (socklen_t)(offsetof(struct sockaddr_un, sun_path) + len + 1);
#ifdef __APPLE__
    addr->sun_len = (unsigned char)size;
#endif
    return size;
}

bool keel_obs_uds_identify(int directory_fd, const char *name,
                           keel_obs_uds_identity_t *identity) {
    struct sockaddr_un addr = {0};
    struct stat info;
    if (directory_fd < 0 || !name || !identity || !name[0] ||
        !uds_address(&addr, directory_fd, name) ||
        strpbrk(name, "/\\") || !strcmp(name, ".") || !strcmp(name, "..") ||
        fstat(directory_fd, &info) < 0 || !S_ISDIR(info.st_mode) ||
        (info.st_uid != 0 && info.st_uid != geteuid()) || (info.st_mode & 0022) ||
        fstatat(directory_fd, name, &info, AT_SYMLINK_NOFOLLOW) < 0 ||
        !S_ISSOCK(info.st_mode) || (info.st_mode & 07777) != 0600)
        return false;
    *identity = (keel_obs_uds_identity_t){info.st_dev, info.st_ino, info.st_uid};
    return true;
}

static bool uds_identity_matches(int directory_fd, const char *name,
                                 const keel_obs_uds_identity_t *expected) {
    keel_obs_uds_identity_t current;
    return keel_obs_uds_identify(directory_fd, name, &current) &&
           current.device == expected->device && current.inode == expected->inode &&
           current.owner_uid == expected->owner_uid;
}

static bool uds_wait(int fd, short events, uint64_t expires) {
    struct pollfd pfd = {fd, events, 0};
    for (;;) {
        const uint64_t now = obs_monotonic_now();
        if (now >= expires)
            return false;
        const uint64_t remaining = expires - now;
        const uint64_t ms = remaining / 1000000 + (remaining % 1000000 != 0);
        const int ready = poll(&pfd, 1, ms > INT_MAX ? INT_MAX : (int)ms);
        if (ready > 0)
            return (pfd.revents & (events | POLLHUP)) != 0 && obs_monotonic_now() < expires;
        if (ready < 0 && errno != EINTR)
            return false;
    }
}

static void uds_close_fd(void *context) {
    const int fd = *(const int *)context;
    if (fd >= 0) {
        int cancel_state;
        pthread_setcancelstate(PTHREAD_CANCEL_DISABLE, &cancel_state);
        close(fd);
        pthread_setcancelstate(cancel_state, NULL);
    }
}

#if defined(__APPLE__)
/* Darwin exports this per-thread working-directory SPI from libSystem. */
extern int pthread_fchdir_np(int fd);

typedef struct {
    int socket_fd;
    int directory_fd;
    int result_fd;
    struct sockaddr_un address;
    socklen_t length;
    uint64_t expires;
} uds_connector_t;

enum { UDS_CONNECT_FAILED, UDS_CONNECT_DONE, UDS_CONNECT_PENDING };

static void *uds_run_connector(void *context) {
    uds_connector_t *job = context;
    unsigned char result = UDS_CONNECT_FAILED;
    sigset_t signals;
    /* Host signal handlers must not run with the connector's private cwd. */
    if (sigfillset(&signals) == 0 && pthread_sigmask(SIG_BLOCK, &signals, NULL) == 0 &&
        obs_monotonic_now() < job->expires && pthread_fchdir_np(job->directory_fd) == 0 &&
        obs_monotonic_now() < job->expires) {
        if (connect(job->socket_fd, (const struct sockaddr *)&job->address, job->length) == 0)
            result = UDS_CONNECT_DONE;
        else if (errno == EINPROGRESS)
            result = UDS_CONNECT_PENDING;
    }
    close(job->directory_fd);
    close(job->socket_fd);
    while (write(job->result_fd, &result, sizeof(result)) < 0 && errno == EINTR) {}
    close(job->result_fd);
    free(job);
    return NULL;
}

static int uds_connect_relative(int fd, int directory_fd, const struct sockaddr_un *addr,
                                socklen_t len, uint64_t expires) {
    int cancel_state;
    if (pthread_setcancelstate(PTHREAD_CANCEL_DISABLE, &cancel_state) != 0)
        return -1;
    int done[2];
    if (pipe(done) < 0) {
        pthread_setcancelstate(cancel_state, NULL);
        return -1;
    }

    unsigned char result = UDS_CONNECT_FAILED;
    uds_connector_t *job = NULL;
    pthread_cleanup_push(uds_close_fd, &done[0]);
    if (fcntl(done[0], F_SETFD, FD_CLOEXEC) < 0 ||
        fcntl(done[1], F_SETFD, FD_CLOEXEC) < 0 ||
        fcntl(done[1], F_SETNOSIGPIPE, 1) < 0)
        goto finish;
    job = malloc(sizeof(*job));
    if (!job)
        goto finish;
    *job = (uds_connector_t){fcntl(fd, F_DUPFD_CLOEXEC, 0),
                             fcntl(directory_fd, F_DUPFD_CLOEXEC, 0),
                             done[1], *addr, len, expires};
    /* The detached worker owns both duplicates and its result writer after
     * launch. The exchange can close its own descriptors at the deadline. */
    pthread_attr_t attrs;
    if (job->socket_fd < 0 || job->directory_fd < 0 || pthread_attr_init(&attrs) != 0)
        goto finish;
    pthread_t worker;
    const bool started = pthread_attr_setdetachstate(&attrs, PTHREAD_CREATE_DETACHED) == 0 &&
                         pthread_create(&worker, &attrs, uds_run_connector, job) == 0;
    pthread_attr_destroy(&attrs);
    if (started) {
        job = NULL;
        done[1] = -1;
        pthread_setcancelstate(cancel_state, NULL);
        while (uds_wait(done[0], POLLIN, expires)) {
            unsigned char reported;
            const ssize_t count = read(done[0], &reported, sizeof(reported));
            if (count == sizeof(reported))
                result = reported;
            if (count >= 0 || errno != EINTR)
                break;
        }
        pthread_setcancelstate(PTHREAD_CANCEL_DISABLE, NULL);
    }

finish:
    if (job) {
        if (job->socket_fd >= 0)
            close(job->socket_fd);
        if (job->directory_fd >= 0)
            close(job->directory_fd);
        free(job);
    }
    if (done[1] >= 0)
        close(done[1]);
    pthread_cleanup_pop(1);
    pthread_setcancelstate(cancel_state, NULL);
    if (result == UDS_CONNECT_DONE)
        return 0;
    errno = result == UDS_CONNECT_PENDING ? EINPROGRESS : ECONNREFUSED;
    return -1;
}
#elif !defined(__linux__)
/* Resolve the basename relative to the pinned FD without changing the
 * calling process's working directory. The child only uses POSIX
 * async-signal-safe calls and shares the nonblocking socket with its parent. */
static int uds_connect_relative(int fd, int directory_fd, const struct sockaddr *addr,
                                socklen_t len, uint64_t expires) {
    int done[2];
    if (pipe(done) < 0)
        return -1;
    pid_t child = -1;
    if (fcntl(done[0], F_SETFD, FD_CLOEXEC) == 0 &&
        fcntl(done[1], F_SETFD, FD_CLOEXEC) == 0)
        child = fork();
    if (child == 0) {
        if (fchdir(directory_fd) < 0)
            _exit(2);
        if (connect(fd, addr, len) == 0)
            _exit(0);
        _exit(errno == EINPROGRESS ? 1 : 2);
    }
    close(done[1]);
    const bool ready = child > 0 && uds_wait(done[0], POLLIN, expires);
    close(done[0]);
    if (child > 0) {
        int status;
        pid_t reaped;
        do {
            reaped = waitpid(child, &status, ready ? 0 : WNOHANG);
        } while (reaped < 0 && errno == EINTR);
        if (reaped == 0) {
            kill(child, SIGKILL);
            do {
                reaped = waitpid(child, &status, 0);
            } while (reaped < 0 && errno == EINTR);
        }
        if (ready && reaped == child && WIFEXITED(status)) {
            if (WEXITSTATUS(status) == 0)
                return 0;
            if (WEXITSTATUS(status) == 1) {
                errno = EINPROGRESS;
                return -1;
            }
        }
    }
    errno = ECONNREFUSED;
    return -1;
}
#endif

static bool uds_connect(int fd, int directory_fd, const char *name, uint64_t expires) {
    struct sockaddr_un addr = {0};
    const socklen_t size = uds_address(&addr, directory_fd, name);
    if (!size)
        return false;
#if !defined(__linux__)
    if (fcntl(fd, F_SETFD, FD_CLOEXEC) < 0 || fcntl(fd, F_SETFL, O_NONBLOCK) < 0)
        return false;
#endif
#ifdef SO_NOSIGPIPE
    const int enabled = 1;
    if (setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &enabled, sizeof(enabled)) < 0)
        return false;
#endif
#if defined(__linux__)
    const int connected = connect(fd, (const struct sockaddr *)&addr, size);
#elif defined(__APPLE__)
    const int connected = uds_connect_relative(fd, directory_fd, &addr, size, expires);
#else
    /* Reap the connector child before the caller can be canceled. */
    int cancel_state;
    if (pthread_setcancelstate(PTHREAD_CANCEL_DISABLE, &cancel_state) != 0)
        return false;
    const int connected = uds_connect_relative(fd, directory_fd, (const struct sockaddr *)&addr,
                                               size, expires);
    const int connect_error = errno;
    pthread_setcancelstate(cancel_state, NULL);
    errno = connect_error;
#endif
    if (connected < 0) {
        int error;
        socklen_t error_size = sizeof(error);
        if (errno != EINPROGRESS || !uds_wait(fd, POLLOUT, expires) ||
            getsockopt(fd, SOL_SOCKET, SO_ERROR, &error, &error_size) < 0 || error)
            return false;
    }
    return true;
}

static bool uds_transfer(int fd, const void *request, void *reply, size_t len,
                         uint64_t expires) {
    size_t offset = 0;
#ifdef MSG_NOSIGNAL
    const int send_flags = MSG_NOSIGNAL;
#else
    const int send_flags = 0;
#endif
    while (offset < len) {
        if (!uds_wait(fd, request ? POLLOUT : POLLIN, expires))
            return false;
        const ssize_t count = request
            ? send(fd, (const unsigned char *)request + offset, len - offset, send_flags)
            : recv(fd, (unsigned char *)reply + offset, len - offset, 0);
        if (count > 0)
            offset += (size_t)count;
        else if (count == 0 || (errno != EINTR && errno != EAGAIN && errno != EWOULDBLOCK))
            return false;
    }
    return true;
}

static bool uds_wire_header_valid(const keel_obs_wire_hdr_t *hdr) {
    return hdr->magic == KEEL_OBS_WIRE_MAGIC && hdr->version == KEEL_OBS_WIRE_VERSION &&
           hdr->opcode >= KEEL_OBS_OP_GET_MANIFEST && hdr->opcode <= KEEL_OBS_OP_POLL_RING &&
           hdr->status <= KEEL_OBS_BREAKER_OPEN && hdr->payload_len <= KEEL_OBS_WIRE_MAX_PAYLOAD;
}

size_t keel_obs_uds_exchange(int directory_fd, const char *name,
                             const keel_obs_uds_identity_t *identity, uint32_t timeout_ms,
                             const void *request, size_t request_size,
                             void *reply, size_t reply_capacity) {
    keel_obs_wire_hdr_t tx, rx;
    if (!timeout_ms || !identity || !request || request_size < sizeof(tx) ||
        !reply || reply_capacity < sizeof(rx))
        return 0;
    const uint64_t now = obs_monotonic_now();
    if (now == UINT64_MAX)
        return 0;
    const uint64_t expires = deadline(now, (uint64_t)timeout_ms * 1000000);
    memcpy(&tx, request, sizeof(tx));
    if (!uds_wire_header_valid(&tx) || tx.status || tx.payload_len != request_size - sizeof(tx) ||
        (tx.flags && (tx.opcode != KEEL_OBS_OP_OPEN_LEASE || tx.flags != KEEL_OBS_WIRE_LEASE_ADMISSION)) ||
        tx.crc32 != keel_obs_wire_crc32(&tx, (const unsigned char *)request + sizeof(tx)) ||
        !uds_identity_matches(directory_fd, name, identity) || obs_monotonic_now() >= expires)
        return 0;
#if defined(__linux__)
    int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
#else
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
#endif
    if (fd < 0)
        return 0;
    size_t size = 0;
    unsigned char *body = (unsigned char *)reply + sizeof(rx);
    pthread_cleanup_push(uds_close_fd, &fd);
    if (uds_connect(fd, directory_fd, name, expires) &&
        peer_matches(fd, (uid_t)identity->owner_uid) &&
        uds_identity_matches(directory_fd, name, identity) &&
        uds_transfer(fd, request, NULL, request_size, expires) &&
        uds_transfer(fd, NULL, &rx, sizeof(rx), expires) &&
        uds_wire_header_valid(&rx) && rx.opcode == tx.opcode && rx.request_id == tx.request_id &&
        rx.payload_len <= reply_capacity - sizeof(rx) &&
        ((tx.flags == KEEL_OBS_WIRE_LEASE_ADMISSION && rx.status == KEEL_OBS_OK)
            ? (rx.flags == KEEL_OBS_WIRE_LEASE_FRESH || rx.flags == KEEL_OBS_WIRE_LEASE_REPLAYED)
            : rx.flags == 0) &&
        uds_transfer(fd, NULL, body, rx.payload_len, expires) &&
        rx.crc32 == keel_obs_wire_crc32(&rx, body) &&
        uds_identity_matches(directory_fd, name, identity) && obs_monotonic_now() < expires) {
        memcpy(reply, &rx, sizeof(rx));
        size = sizeof(rx) + rx.payload_len;
    }
    pthread_cleanup_pop(1);
    return size;
}

static bool audit_complete_length(int fd, off_t length, off_t *boundary) {
    char block[4096];
    while (length > 0) {
        const size_t count = length > (off_t)sizeof(block) ? sizeof(block) : (size_t)length;
        const off_t offset = length - (off_t)count;
        ssize_t got;
        do {
            got = pread(fd, block, count, offset);
        } while (got < 0 && errno == EINTR);
        if (got != (ssize_t)count)
            return false;
        for (size_t i = count; i > 0; --i) {
            if (block[i - 1] == '\n') {
                *boundary = offset + (off_t)i;
                return true;
            }
        }
        length = offset;
    }
    *boundary = 0;
    return true;
}

static bool audit_file_size_allowed(uintmax_t size) {
    struct rlimit limit;
    return getrlimit(RLIMIT_FSIZE, &limit) == 0 &&
           (limit.rlim_cur == RLIM_INFINITY || size <= limit.rlim_cur);
}

#if defined(__APPLE__)
/* Darwin's libSystem exports the fork syscall wrapper used by libc fork().
 * It skips pthread_atfork handlers, which can try to take the audit lock. */
extern pid_t __fork(void);
#endif

static bool audit_change_size(int fd, const char *record, size_t length, off_t boundary) {
#if defined(__linux__)
    sigset_t file_size_signal, previous_mask, pending;
    if (sigemptyset(&file_size_signal) < 0 || sigaddset(&file_size_signal, SIGXFSZ) < 0 ||
        pthread_sigmask(SIG_BLOCK, &file_size_signal, &previous_mask) != 0)
        return false;
    if (sigpending(&pending) < 0) {
        pthread_sigmask(SIG_SETMASK, &previous_mask, NULL);
        return false;
    }

    const ssize_t result = record ? write(fd, record, length) : ftruncate(fd, boundary);
    /* A limit failure can queue SIGXFSZ on this thread. Preserve a signal
     * that was already pending and only drain a newly generated one. */
    if (result < 0 && errno == EFBIG && sigismember(&pending, SIGXFSZ) == 0) {
        const struct timespec immediate = {0};
        while (sigtimedwait(&file_size_signal, NULL, &immediate) < 0 && errno == EINTR) {}
    }
    pthread_sigmask(SIG_SETMASK, &previous_mask, NULL);
    return result == (ssize_t)length;
#else
    /* Darwin sends SIGXFSZ to the process. Give the child the locked file
     * description, the limit and a blocked signal mask. Shared memory
     * reports success even if the host reaps the child. */
    atomic_bool *completed = mmap(NULL, sizeof(*completed), PROT_READ | PROT_WRITE,
                                  MAP_SHARED | OBS_MAP_ANON, -1, 0);
    if (completed == MAP_FAILED)
        return false;
    atomic_init(completed, false);
    sigset_t signals, previous_mask;
    if (sigfillset(&signals) < 0 || pthread_sigmask(SIG_BLOCK, &signals, &previous_mask) != 0) {
        munmap(completed, sizeof(*completed));
        return false;
    }
#if defined(__APPLE__)
    const pid_t child = __fork();
#elif _POSIX_VERSION >= 202405L
    const pid_t child = _Fork();
#else
    const pid_t child = -1;
#endif
    if (child == 0) {
        const ssize_t result = record ? write(fd, record, length) : ftruncate(fd, boundary);
        atomic_store_explicit(completed, result == (ssize_t)length, memory_order_release);
        _exit(0);
    }
    pthread_sigmask(SIG_SETMASK, &previous_mask, NULL);
    bool success = false;
    if (child > 0) {
        int status;
        pid_t reaped;
        do {
            reaped = waitpid(child, &status, 0);
        } while ((reaped < 0 && errno == EINTR) || (reaped == child && WIFSTOPPED(status)));
        if (reaped == child || (reaped < 0 && errno == ECHILD))
            success = atomic_load_explicit(completed, memory_order_acquire);
    }
    munmap(completed, sizeof(*completed));
    return success;
#endif
}

static bool audit_truncate(int fd, off_t boundary) {
#if !defined(__linux__)
    if (!audit_file_size_allowed((uintmax_t)boundary))
        return false;
#endif
    /* Linux allows shrinking to a boundary above RLIMIT_FSIZE. */
    return audit_change_size(fd, NULL, 0, boundary);
}

static bool audit_append_locked(int fd, int directory_fd, const char *record, size_t length) {
    struct stat info;
    off_t boundary;
    if (fstat(fd, &info) < 0 || !S_ISREG(info.st_mode) || flock(fd, LOCK_EX) < 0 ||
        fstat(fd, &info) < 0 || !audit_complete_length(fd, info.st_size, &boundary) ||
        (boundary != info.st_size && !audit_truncate(fd, boundary)))
        return false;

    /* Darwin checks RLIMIT_FSIZE at the current offset before applying
     * O_APPEND. Position at the repaired end so that check sees the same end.
     * With room for at least one byte, a limit-clipped write can be rolled back. */
    /* Any appender can acquire the lock before the file's creator does. */
    if (lseek(fd, boundary, SEEK_SET) >= 0 &&
        audit_file_size_allowed((uintmax_t)boundary + 1) &&
        audit_change_size(fd, record, length, boundary) &&
        fsync(fd) == 0 && fsync(directory_fd) == 0)
        return true;
    if (audit_truncate(fd, boundary))
        fsync(fd);
    return false;
}

bool keel_obs_audit_append(const char *path, const char *record, size_t length) {
    if (!path || !path[0] || !record || !length || length > (size_t)SSIZE_MAX ||
        record[length - 1] != '\n' || memchr(record, '\n', length - 1))
        return false;
    const char *slash = strrchr(path, '/');
    const char *name = slash ? slash + 1 : path;
    if (!*name)
        return false;

    /* Finish the append or rollback and close both descriptors before cancellation. */
    int cancel_state;
    if (pthread_setcancelstate(PTHREAD_CANCEL_DISABLE, &cancel_state) != 0)
        return false;
    char *parent = slash ? strndup(path, (size_t)(name - path)) : NULL;
    const int directory_fd = (parent || !slash)
        ? open(parent ? parent : ".", O_RDONLY | O_DIRECTORY | O_CLOEXEC) : -1;
    free(parent);
    bool written = false;
    if (directory_fd >= 0) {
        const int fd = openat(directory_fd, name,
                              O_RDWR | O_CREAT | O_APPEND | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK,
                              0600);
        if (fd >= 0) {
            written = audit_append_locked(fd, directory_fd, record, length);
            written = close(fd) == 0 && written;
        }
        written = close(directory_fd) == 0 && written;
    }
    pthread_setcancelstate(cancel_state, NULL);
    return written;
}

/* The lock-free bool requirement also covers stores from the signal handler. */
static atomic_bool obs_stop_requested;

static void obs_request_stop(int signo) {
    (void)signo;
    atomic_store_explicit(&obs_stop_requested, true, memory_order_relaxed);
}

int keel_obs_install_stop_signals(void) {
    struct sigaction action = {0};
    struct sigaction previous;
    action.sa_handler = obs_request_stop;
    if (sigemptyset(&action.sa_mask) < 0 || sigaction(SIGINT, &action, &previous) < 0)
        return -1;
    if (sigaction(SIGTERM, &action, NULL) == 0)
        return 0;
    const int error = errno;
    sigaction(SIGINT, &previous, NULL);
    errno = error;
    return -1;
}

bool keel_obs_stop_requested(void) {
    return atomic_load_explicit(&obs_stop_requested, memory_order_relaxed);
}

int keel_obs_listen(keel_obs_stub_t *stub, const char *path) {
    struct sockaddr_un addr = {0};
    size_t len = strlen(path);
    if (stub->listener >= 0 || !len || len >= sizeof(addr.sun_path))
        return -1;
    addr.sun_family = AF_UNIX;
    memcpy(addr.sun_path, path, len + 1);
#if defined(__linux__)
    int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
    if (fd < 0)
        return -1;
#else
    addr.sun_len = sizeof(addr);
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0)
        return -1;
    if (fcntl(fd, F_SETFD, FD_CLOEXEC) < 0 || fcntl(fd, F_SETFL, O_NONBLOCK) < 0) {
        close(fd);
        return -1;
    }
#endif
    if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) == 0) {
        if (chmod(path, 0600) == 0 && listen(fd, 16) == 0) {
            memcpy(stub->socket_path, path, len + 1);
            stub->listener = fd;
            return fd;
        }
        unlink(path);
    }
    close(fd);
    return -1;
}

typedef struct {
    keel_obs_wire_hdr_t hdr;
    keel_obs_payload_t body;
} obs_frame_t;

_Static_assert(offsetof(obs_frame_t, body) == sizeof(keel_obs_wire_hdr_t),
               "contiguous frame");

static int serve_peer(keel_obs_stub_t *stub, int fd) {
    const struct timeval timeout = {0, 100000};
    if (!peer_matches(fd, stub->peer_uid) ||
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout)) < 0 ||
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout)) < 0)
        return -1;
#if defined(SO_NOSIGPIPE)
    const int no_sigpipe = 1;
    if (setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &no_sigpipe, sizeof(no_sigpipe)) < 0)
        return -1;
#endif

    obs_frame_t msg;
    keel_obs_wire_hdr_t *hdr = &msg.hdr;
    if (recv(fd, hdr, sizeof(*hdr), MSG_WAITALL) != (ssize_t)sizeof(*hdr) ||
        hdr->magic != KEEL_OBS_WIRE_MAGIC || hdr->version != KEEL_OBS_WIRE_VERSION)
        return -1;

    uint32_t len = hdr->payload_len;
    uint32_t status = KEEL_OBS_BAD_REQUEST;
    uint32_t admission = 0;
    const bool wants_admission = hdr->opcode == KEEL_OBS_OP_OPEN_LEASE &&
                                 hdr->flags == KEEL_OBS_WIRE_LEASE_ADMISSION;
    if (len <= KEEL_OBS_WIRE_MAX_PAYLOAD && len <= sizeof(msg.body) &&
        (!hdr->flags || wants_admission) && !hdr->status &&
        (!len || recv(fd, &msg.body, len, MSG_WAITALL) == (ssize_t)len) &&
        hdr->crc32 == keel_obs_wire_crc32(hdr, &msg.body)) {
        status = request(stub, hdr->opcode, &msg.body, &len, &admission);
    } else {
        len = 0;
    }

    hdr->flags = wants_admission ? admission : 0;
    hdr->status = status;
    hdr->payload_len = len;
    hdr->crc32 = keel_obs_wire_crc32(hdr, &msg.body);
    const size_t reply_len = sizeof(*hdr) + len;
#if defined(MSG_NOSIGNAL)
    const int send_flags = MSG_NOSIGNAL;
#else
    const int send_flags = 0;
#endif
    return send(fd, &msg, reply_len, send_flags) == (ssize_t)reply_len ? 0 : -1;
}

int keel_obs_serve_once(keel_obs_stub_t *stub) {
#if defined(KEEL_OBS_TEST_WINDOWS_TRANSPORT)
    if (stub && stub->windows_transport) return obs_windows_serve(stub);
#endif
#if defined(__linux__)
    int fd = accept4(stub->listener, NULL, NULL, SOCK_CLOEXEC);
#else
    int fd = accept(stub->listener, NULL, NULL);
#endif
    if (fd < 0)
        return -1;
    int result = -1;
#if !defined(__linux__)
    if (fcntl(fd, F_SETFD, FD_CLOEXEC) == 0 && fcntl(fd, F_SETFL, 0) == 0)
#endif
        result = serve_peer(stub, fd);
    close(fd);
    return result;
}
#else
bool keel_obs_uds_identify(int directory_fd, const char *name,
                           keel_obs_uds_identity_t *identity) {
    (void)directory_fd; (void)name; (void)identity;
    return false;
}

size_t keel_obs_uds_exchange(int directory_fd, const char *name,
                             const keel_obs_uds_identity_t *identity, uint32_t timeout_ms,
                             const void *request, size_t request_size,
                             void *reply, size_t reply_capacity) {
    (void)directory_fd; (void)name; (void)identity; (void)timeout_ms;
    (void)request; (void)request_size; (void)reply; (void)reply_capacity;
    return 0;
}

bool keel_obs_audit_append(const char *path, const char *record, size_t length) {
    (void)path; (void)record; (void)length;
    return false;
}

int keel_obs_install_stop_signals(void) {
    return -1;
}

bool keel_obs_stop_requested(void) {
    return false;
}

int keel_obs_listen(keel_obs_stub_t *stub, const char *path) {
    (void)stub;
    (void)path;
    return -1;
}

int keel_obs_serve_once(keel_obs_stub_t *stub) {
    return obs_windows_serve(stub);
}
#endif

#if defined(_WIN32) || defined(KEEL_OBS_TEST_WINDOWS_TRANSPORT)
#include "obs_windows/transport.inc"
#endif
