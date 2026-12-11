/* The seed's scope support references this constructor on failure. */
#include "keel/runtime/rt_types.h"

#include <stdlib.h>

keel_cold_err_t keel_cold_err_new(const char* code, const char* message, uint32_t site_id) {
    (void)code;
    (void)message;
    (void)site_id;
    abort();
}

keel_cold_err_t keel_cold_err_group(keel_cold_err_t causes) {
    (void)causes;
    abort();
}

keel_cold_err_t keel_cold_err_next_cause(keel_cold_err_t error) {
    (void)error;
    abort();
}

void keel_cold_err_link_cause(keel_cold_err_t previous, keel_cold_err_t next) {
    (void)previous;
    (void)next;
    abort();
}

void keel_cold_err_free(keel_cold_err_t error) {
    if (error) abort();
}

int64_t keel_cold_err_live_count(void) { return 0; }
