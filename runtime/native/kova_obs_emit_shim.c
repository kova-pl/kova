// Optional native worker adapter. Attach after kova_obs_ring_acquire_worker.
// The standalone archive uses the Kova callback directly, without this object.
#include <stdint.h>
#include <string.h>

#if defined(__has_include)
#if __has_include(<kova/runtime/kova_obs_ring.h>)
#include <kova/runtime/kova_obs_ring.h>
#endif
#endif
#ifndef KOVA_OBS_RING_H
typedef struct {
    uint64_t mono_ns, task_id, arg0;
    uint32_t arg1;
    uint16_t site_id;
    uint8_t kind, aux;
} kova_obs_slot_v1_t;
extern void kova_obs_emit_slot(uint16_t, uint8_t, uint8_t, uint64_t, uint64_t, uint32_t);
#endif

extern void kova_obs_install(uintptr_t, uint32_t);

static void kova_obs_forward(uintptr_t address) {
    kova_obs_slot_v1_t slot;
    memcpy(&slot, (const void *)address, sizeof(slot));
    // The C writer stamps publication time. Poll end carries elapsed ns.
    kova_obs_emit_slot(slot.site_id, slot.kind, slot.aux, slot.task_id, slot.arg0, slot.arg1);
}

void kova_obs_attach_worker(uint32_t elevated) {
    static void (*const kova_obs_sink)(uintptr_t) = kova_obs_forward;
    kova_obs_install((uintptr_t)&kova_obs_sink, elevated);
}
