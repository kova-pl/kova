#include "obs_runtime_hooks.h"

uint64_t obs_next_incarnation(void) {
    static _Atomic uint64_t next = 1;
    return atomic_fetch_add_explicit(&next, 1, memory_order_relaxed);
}

#include <kova/runtime/kova_obs_v3.h>
extern uint64_t keel_monotonic_now_ns(void);
extern bool kova_obs_active(void);
extern void kova_obs_runtime_write_at(uint64_t, uintptr_t, uintptr_t, uintptr_t);
#if !defined(_WIN32)
#pragma weak kova_obs_runtime_write_at
#endif

static void obs_write(uint64_t now, kova_obs_record_t record, const obs_identity_v3_t* id,
                      const obs_extension_v3_t* ext) {
#if !defined(_WIN32)
    if (!kova_obs_runtime_write_at) return; // bootstrap without Kova runtime
#endif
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
static _Thread_local bool elevated;

void obs_poll_elevated(bool enabled) { elevated = enabled; }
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
    if (!elevated && elapsed <= 50000) ++omitted;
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
