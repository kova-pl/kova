#ifdef _WIN32
#include "kpgo_internal.h"
#include <assert.h>
#include <stdio.h>
#include <windows.h>

int main(void) {
    kpgo_mapping mapping = {0};
    mapping.bytes = 4096;
    uint64_t id;
    assert(kpgo_map(&mapping, "win.kpgo", &id));
    mapping.header->run_id = id;
    assert(kpgo_sync(&mapping, false));
    mapping.header->sequence = 42;
    assert(kpgo_sync(&mapping, true));
    kpgo_unmap(&mapping);
    FILE *f = fopen(mapping.path, "rb");
    assert(f);
    kpgo_header copy;
    assert(fread(&copy, sizeof copy, 1, f) == 1);
    assert(copy.run_id == id && copy.sequence == 42);
    fclose(f);
    assert(DeleteFileA(mapping.path));
    return 0;
}
#endif
