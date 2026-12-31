#include "kpgo_internal.h"
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

int32_t train_fixture(void) {
    unsigned char catalog[4096];
    FILE *f = fopen("catalog", "rb");
    assert(f);
    size_t n = fread(catalog, 1, sizeof catalog, f);
    fclose(f);
    const kpgo_symbol symbols[] = {{0x1122334455667788ULL, 0, 0}};
    kpgo_config config = {"profile.kpgo", catalog, (uint32_t)n, 1, 77, 1, symbols, 1, 0, 2};
    if (!kpgo_start(&config)) return 1;
    kpgo_tls_state t = kpgo_tls;
    kpgo_increment(t, 0);
    for (int i = 0; i < 100; ++i) {
        kpgo_increment(t, i < 94 ? 1 : 2);
        kpgo_increment(t, 3 + (i % 2));
        kpgo_indirect(t, 0, i < 95 ? symbols[0].address : (uint64_t)i);
    }
    kpgo_increment(t, 6);
    kpgo_increment(t, 8);
    kpgo_alloc_size(t, 9, 64);
    kpgo_alloc_size(t, 9, 0);
    return 0;
}
