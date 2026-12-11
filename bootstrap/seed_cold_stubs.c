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
