// Optional native worker adapter. The standalone runtime needs no C sink.
#include <stdint.h>

typedef struct KovaObsSlotV1 KovaObsSlotV1;
extern void kova_obs_emit_slot(const KovaObsSlotV1 *);
extern void kova_obs_install(uintptr_t, uint32_t);

static void kova_obs_forward(uintptr_t slot) {
    kova_obs_emit_slot((const KovaObsSlotV1 *)slot);
}

void kova_obs_attach_worker(uint32_t elevated) {
    static void (*const kova_obs_sink)(uintptr_t) = kova_obs_forward;
    kova_obs_install((uintptr_t)&kova_obs_sink, elevated);
}
