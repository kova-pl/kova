#ifndef KPGO_USE
#include "kova/runtime/kpgo.h"
#endif
#include "kova/runtime/rt_wait_core.h"
#include <assert.h>
#include <stdio.h>

int32_t train_fixture(void) {
#ifndef KPGO_USE
    static unsigned char catalog[1024 * 1024];
    FILE *f = fopen("runtime.kpgo", "rb");
    assert(f);
    size_t n = fread(catalog, 1, sizeof catalog, f);
    fclose(f);
    assert(n >= 160 && n < sizeof catalog);
    uint32_t count = catalog[28] + 256u * catalog[29] + 65536u * catalog[30];
    kpgo_config config = {"member.kpgo", catalog, (uint32_t)n, 1, count, 0, NULL, 0, 0, 0, false};
    if (!kpgo_start(&config)) return 1;
#endif
    keel_wait_slot_core_t slot = {0};
    assert(keel_wait_core_init(&slot, 1, 2, 3));
    assert(keel_wait_core_state(&slot, 1, 2, 3) >= 0);
#ifndef KPGO_USE
    unsigned hits = 0;
    for (unsigned i = 0; i < config.counters; ++i) hits += kpgo_tls.base[i] != 0;
    assert(hits >= 2);
#endif
    return 0;
}
