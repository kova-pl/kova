#include "carrier_heartbeat.h"
#include "rt_sched_sysmon.h"
#include "kova/runtime/rt_internal.h"

/* A native carrier or reactor owns this slot for its entire thread lifetime. */
static KEEL_THREAD_LOCAL keel_carrier_heartbeat_128b_t carrier_heartbeat;
static _Atomic bool g_heartbeat_flight_active;
#if defined(__linux__)
#include "flight_recorder.h"
static KEEL_THREAD_LOCAL keel_carrier_heartbeat_128b_t* shared_heartbeat;
static KEEL_THREAD_LOCAL keel_flight_carrier_state_t* shared_heartbeat_state;
static KEEL_THREAD_LOCAL unsigned heartbeat_users;
static _Atomic uint32_t g_active_flight_carriers;
#endif

void kova_heartbeat_set_flight_active(bool active) {
    atomic_store_explicit(&g_heartbeat_flight_active, active, memory_order_release);
}

bool kova_heartbeat_clock_required(void) {
#if defined(__linux__)
    if (atomic_load_explicit(&g_active_flight_carriers, memory_order_acquire) > 0u)
        return true;
#endif
    return atomic_load_explicit(&g_heartbeat_flight_active, memory_order_acquire);
}

keel_carrier_heartbeat_128b_t* keel_carrier_hb128_current(void) {
#if defined(__linux__)
    if (shared_heartbeat) return shared_heartbeat;
#endif
    return &carrier_heartbeat;
}

void keel_heartbeat_attach(void) {
#if defined(__linux__)
    if (heartbeat_users++ == 0) {
        shared_heartbeat = keel_obs_flight_attach(&shared_heartbeat_state);
        if (shared_heartbeat) {
            atomic_fetch_add_explicit(&g_active_flight_carriers, 1u, memory_order_acq_rel);
        }
    }
#endif
}

void keel_heartbeat_detach(void) {
#if defined(__linux__)
    if (--heartbeat_users == 0 && shared_heartbeat_state) {
        keel_obs_flight_detach(shared_heartbeat_state);
        shared_heartbeat_state = NULL;
        shared_heartbeat = NULL;
        atomic_fetch_sub_explicit(&g_active_flight_carriers, 1u, memory_order_acq_rel);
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

/* Classify existing deltas without publishing another sample. Divide the
 * two addends separately so even a 65-bit sum is compared exactly. */
static int32_t classify_poll(uint64_t tasks, uint64_t zero, uint64_t empty,
                             uint64_t median, uint32_t carriers) {
    uint64_t groups = zero / 16u + empty / 16u + (zero % 16u + empty % 16u) / 16u;
    if (groups >= 4u && groups >= tasks)
        return KEEL_WD_STATE_HIGH_EMPTY_SPIN;
    if (carriers >= 2u && tasks >= 256u && tasks / 4u >= (median ? median : 1u))
        return KEEL_WD_STATE_CARRIER_LOAD_SKEW;
    return KEEL_WD_STATE_RUNNING;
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
    return classify_poll(tasks_delta, zero_timeout_delta, empty_wake_delta,
                         peer_median_tasks_delta, active_carriers);
}

/* One writer per physical carrier. Odd generations invalidate a sample
 * during publication. Idle carriers do not retain a borrowed pool pointer. */
static KEEL_THREAD_LOCAL kova_carrier_progress_t* progress;

static void publish_progress(kova_carrier_progress_t* p, uint32_t state, uint32_t depth,
                             bool dispatch) {
    uint64_t now = keel_monotonic_now_ns();
    uint64_t gen = atomic_load_explicit(&p->generation, memory_order_relaxed);
    atomic_store_explicit(&p->generation, gen + 1, memory_order_relaxed);
    atomic_thread_fence(memory_order_release);
    if (dispatch) atomic_store_explicit(&p->dispatch_started_ns, now, memory_order_relaxed);
    atomic_store_explicit(&p->last_progress_ns, now, memory_order_relaxed);
    atomic_store_explicit(&p->blocking_depth, depth, memory_order_relaxed);
    atomic_store_explicit(&p->execution_state, state, memory_order_relaxed);
    atomic_store_explicit(&p->generation, gen + 2, memory_order_release);
}

void kova_sched_sysmon_progress(ws_worker_t* worker, bool running) {
    kova_carrier_progress_t* p = kova_running_spare ? &kova_running_spare->progress :
                                  &worker->sched->sysmon->carriers[worker->index];
    progress = running ? p : NULL;
    publish_progress(p, running ? KOVA_CARRIER_RUNNING : KOVA_CARRIER_IDLE, 0, running);
}

void kova_sched_blocking_enter(void) {
    if (!progress) return;
    uint32_t depth = atomic_load_explicit(&progress->blocking_depth, memory_order_relaxed);
    publish_progress(progress, KOVA_CARRIER_BLOCKED, depth + 1, false);
}

void kova_sched_blocking_leave(void) {
    if (!progress) return;
    uint32_t depth = atomic_load_explicit(&progress->blocking_depth, memory_order_relaxed);
    if (depth) publish_progress(progress, depth == 1 ? KOVA_CARRIER_RUNNING : KOVA_CARRIER_BLOCKED,
                                depth - 1, false);
}

#include "obs_runtime_hooks.h"

/* Registry v2 is independent of the 16-entry v1 SHM projection. Retain
 * storage for process lifetime, returning leases on outermost poll exit. */
static _Alignas(128) obs_live_poll_t live_polls[OBS_LIVE_CAPACITY];
static _Atomic uint32_t next_poll_slot;
static KEEL_THREAD_LOCAL obs_live_poll_t* live_slot;

void obs_live_publish(const obs_poll_frame_t* frame, uint64_t now) {
    if (frame && !live_slot) {
        unsigned start = atomic_fetch_add_explicit(&next_poll_slot, 1, memory_order_relaxed);
        for (unsigned i = 0; i < 16; ++i) {
            obs_live_poll_t* c = &live_polls[(start + i) % OBS_LIVE_CAPACITY];
            uint32_t idle = 0;
            if (atomic_compare_exchange_strong(&c->state, &idle, 2)) {
                live_slot = c;
                break;
            }
        }
    }
    obs_live_poll_t* c = live_slot;
    if (!c) return;
    ++c->version;
    c->last_progress_ns = now;
    c->task_id64 = frame ? frame->identity.task_id64 : 0;
    c->incarnation = frame ? frame->identity.incarnation : 0;
    c->poll_seq = frame ? frame->sequence : 0;
    c->poll_started_ns = frame ? frame->started + frame->nested : 0;
    c->cpu_started_ns = frame ? frame->cpu : 0;
    c->site_id = frame ? frame->site : 0;
    if (frame) {
        c->dispatch_seq = frame->sequence;
        c->state = 1;
    }
    ++c->version;
    if (!frame) {
        live_slot = NULL;
        atomic_store_explicit(&c->state, 0, memory_order_release);
    }
}

bool obs_live_read(unsigned index, uint64_t now, obs_live_sample_t* out) {
    if (index >= OBS_LIVE_CAPACITY || !out) return false;
    obs_live_poll_t* c = &live_polls[index];
    uint64_t v = c->version;
    if ((v & 1) || c->state != 1) return false;
    obs_live_sample_t sample = {.task_id64=c->task_id64, .incarnation=c->incarnation,
        .poll_seq=c->poll_seq, .poll_started_ns=c->poll_started_ns, .site_id=c->site_id,
        .cpu_started_ns=c->cpu_started_ns};
    if (v != c->version || !sample.task_id64 || now < sample.poll_started_ns) return false;
    sample.lower_bound_ns = now - sample.poll_started_ns;
    *out = sample;
    return true;
}
