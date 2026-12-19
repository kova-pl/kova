#include <kova/runtime/kova_obs_safepoint.h>
#include <kova/runtime/kova_obs_ring.h>

extern uint64_t keel_monotonic_now_ns(void);
extern void kova_obs_install(uintptr_t, uint32_t);
extern bool kova_obs_ring_binding_live(const kova_obs_worker_ring_hdr_t *hdr);

// Keep the controller entry points alongside the rooted recorder on GC links.
#if defined(__APPLE__)
#define KOVA_OBS_ENTRY __attribute__((used))
#elif defined(__has_attribute)
#if __has_attribute(retain)
#define KOVA_OBS_ENTRY __attribute__((used, retain))
#endif
#endif
#ifndef KOVA_OBS_ENTRY
#define KOVA_OBS_ENTRY
#endif

_Thread_local kova_exec_flags_t kova_exec_worker_flags;
static _Thread_local const kova_obs_worker_ring_hdr_t *kova_obs_bound;
static _Thread_local kova_obs_probe_lease_t kova_obs_lease;
static _Thread_local uint64_t kova_obs_window_start, kova_obs_window_count;
static _Thread_local void (*kova_obs_forward_slot)(uintptr_t);

KOVA_OBS_ENTRY uint64_t kova_obs_mono_ns(void) {
    return keel_monotonic_now_ns();
}

static void kova_obs_disarm(void) {
    kova_obs_lease.lease_id = 0;
    atomic_fetch_and_explicit(&kova_exec_worker_flags.pending, ~KOVA_EXEC_OBS_CONTROL, memory_order_acq_rel);
}

static void kova_obs_invalidate_binding(bool taken) {
    if (taken)
        kova_obs_lease.lease_id = 0;
    else
        kova_obs_disarm();
    kova_obs_bound = NULL;
    kova_obs_forward_slot = NULL;
    kova_obs_install(0, 0);
}

static bool kova_obs_binding_live(bool taken) {
    if (!kova_obs_bound)
        return false;
    if (!kova_obs_ring_binding_live(kova_obs_bound)) {
        kova_obs_invalidate_binding(taken);
        return false;
    }
    return true;
}

static void kova_obs_poll_slot(uintptr_t slot) {
    kova_exec_safepoint_poll();
    if (kova_obs_bound && !kova_obs_ring_binding_live(kova_obs_bound))
        kova_obs_invalidate_binding(false);
    void (*forward)(uintptr_t) = kova_obs_forward_slot;
    if (forward)
        forward(slot);
}

static void (*const kova_obs_poll_sink)(uintptr_t) = kova_obs_poll_slot;

// Ring binding and shutdown both replace the producer's callback cell.
// A lease must never follow a worker across a rebind.
void kova_obs_install_safepoint(uintptr_t cell, uint32_t elevated) {
    kova_obs_disarm();
    kova_obs_bound = NULL;
    kova_obs_forward_slot = cell ? *(void (*const *)(uintptr_t))cell : NULL;
    kova_obs_install(cell ? (uintptr_t)&kova_obs_poll_sink : 0, elevated);
}

KOVA_OBS_ENTRY bool kova_exec_bind_worker(uint32_t worker_id) {
    kova_obs_bound = kova_obs_ring_acquire_worker(worker_id);
    return kova_obs_bound != NULL;
}

static bool kova_obs_live(uint64_t now, bool taken) {
    if (!kova_obs_binding_live(taken))
        return false;
    if (!kova_obs_lease.lease_id)
        return false;
    if (now < kova_obs_window_start || now >= kova_obs_lease.expires_mono_ns ||
        atomic_load(&kova_obs_bound->frozen_epoch)) {
        // An exchange already consumed CONTROL on the cold path. Leave any
        // subsequent request, even a new CONTROL, for the next poll.
        if (taken)
            kova_obs_lease.lease_id = 0;
        else
            kova_obs_disarm();
        return false;
    }
    return true;
}

KOVA_OBS_ENTRY bool kova_obs_probe_install(const kova_obs_probe_lease_t *p) {
    uint64_t now = kova_obs_mono_ns();
    if (!kova_obs_binding_live(false) || atomic_load(&kova_obs_bound->frozen_epoch) || kova_obs_live(now, false) ||
        !p || !p->lease_id || !p->site_mask || !now || now >= p->expires_mono_ns ||
        !p->max_events || p->max_bytes < sizeof(kova_obs_slot_v1_t) || !p->rate_limit_per_sec ||
        (p->allowed_field_mask & ~UINT64_C(7)) || p->pred_count > KOVA_OBS_MAX_PRED)
        return false;
    for (uint32_t i = 0; i < p->pred_count; ++i) {
        uint64_t field = p->pred_vm[i].field;
        if (!(field & p->allowed_field_mask) || (field & (field - 1)))
            return false;
    }
    kova_obs_lease = *p;
    kova_obs_window_start = now;
    kova_obs_window_count = 0;
    kova_exec_request(kova_exec_current_flags(), KOVA_EXEC_OBS_CONTROL);
    return true;
}

KOVA_OBS_ENTRY bool kova_obs_probe_revoke(uint64_t id) {
    if (!kova_obs_binding_live(false) || !id || kova_obs_lease.lease_id != id)
        return false;
    kova_obs_disarm();
    return true;
}

KOVA_OBS_ENTRY bool kova_obs_probe_try_capture(const kova_obs_slot_v1_t *s) {
    uint64_t now = kova_obs_mono_ns();
    kova_obs_probe_lease_t *p = &kova_obs_lease;
    if (!kova_obs_live(now, false) || !s || s->site_id >= 64 || !(p->site_mask & (UINT64_C(1) << s->site_id)))
        return false;
    if (now - kova_obs_window_start >= UINT64_C(1000000000)) {
        kova_obs_window_start = now;
        kova_obs_window_count = 0;
    }
    if (kova_obs_window_count >= p->rate_limit_per_sec)
        return false;
    for (uint32_t i = 0; i < p->pred_count; ++i) {
        const kova_obs_pred_t *op = &p->pred_vm[i];
        uint64_t value = op->field == KOVA_OBS_FIELD_ARG0 ? s->arg0 :
                         op->field == KOVA_OBS_FIELD_ARG1 ? s->arg1 : s->task_id;
        if ((value & op->mask) != op->value)
            return false;
    }
    uint64_t fields = p->allowed_field_mask;
    kova_obs_emit_slot(s->site_id, s->kind, 0, fields & KOVA_OBS_FIELD_TASK ? s->task_id : 0,
                       fields & KOVA_OBS_FIELD_ARG0 ? s->arg0 : 0, fields & KOVA_OBS_FIELD_ARG1 ? s->arg1 : 0);
    ++kova_obs_window_count;
    p->max_bytes -= sizeof(*s);
    if (!--p->max_events || p->max_bytes < sizeof(*s))
        kova_obs_disarm();
    return true;
}

#if defined(__GNUC__) || defined(__clang__)
__attribute__((cold, noinline))
#endif
void kova_obs_safepoint_slow_path(void) {
    kova_exec_flags_t *f = kova_exec_current_flags();
    uint64_t bits = kova_exec_take(f);
    if (bits & KOVA_EXEC_OBS_FLUSH)
        kova_obs_ring_freeze(KOVA_EXEC_OBS_FLUSH, 0, NULL);
    uint64_t remaining = bits & ~(KOVA_EXEC_OBS_CONTROL | KOVA_EXEC_OBS_FLUSH);
    if (kova_obs_live(kova_obs_mono_ns(), true))
        remaining |= KOVA_EXEC_OBS_CONTROL;
    if (remaining)
        kova_exec_request(f, remaining);
}
