/* The compiler's native filesystem archive also contains the test-only
 * simulated filesystem. The seed never binds one of those filesystems. */
#include "keel/runtime/rt_sim.h"

#include <stdlib.h>

int keel_sim_storage_create(keel_sim_storage_t* storage, const char* name) {
    (void)storage;
    (void)name;
    abort();
}

bool keel_sim_storage_read_page(const keel_sim_storage_t* storage, int file, size_t page, uint8_t* out) {
    (void)storage;
    (void)file;
    (void)page;
    (void)out;
    abort();
}

bool keel_sim_storage_write_page(keel_sim_storage_t* storage, int file, size_t page, const uint8_t* data) {
    (void)storage;
    (void)file;
    (void)page;
    (void)data;
    abort();
}

void keel_sim_storage_fsync_file(keel_sim_storage_t* storage, int file) {
    (void)storage;
    (void)file;
    abort();
}

void keel_sim_storage_fsync_dir(keel_sim_storage_t* storage) {
    (void)storage;
    abort();
}
