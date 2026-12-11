/* The bootstrap compiler links the native allocation fast paths. Allocation
 * capture and reporting become available when Stage-1 links the Kova core. */
#include "keel/runtime/rt_test.h"

void keel_alloc_track_start_from_env(void) {}

void keel_alloc_track_domain_record(const void* resource, uint32_t category, size_t bytes) {
    (void)resource;
    (void)category;
    (void)bytes;
}

void keel_alloc_track_domain_release(const void* resource, uint32_t category) {
    (void)resource;
    (void)category;
}

void keel_alloc_track_domain_transfer(const void* resource, uint32_t category) {
    (void)resource;
    (void)category;
}
