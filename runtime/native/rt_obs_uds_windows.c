#include "keel/runtime/rt_obs_stub.h"

/* The portable seed references these unavailable UDS operations on COFF.
 * Keep them in their own archive member, independent of the observation VM. */
bool keel_obs_uds_identify(int directory_fd, const char *name,
                           keel_obs_uds_identity_t *identity) {
    (void)directory_fd; (void)name; (void)identity;
    return false;
}

size_t keel_obs_uds_exchange(int directory_fd, const char *name,
                             const keel_obs_uds_identity_t *identity, uint32_t timeout_ms,
                             const void *request, size_t request_size,
                             void *reply, size_t reply_capacity) {
    (void)directory_fd; (void)name; (void)identity; (void)timeout_ms;
    (void)request; (void)request_size; (void)reply; (void)reply_capacity;
    return 0;
}
