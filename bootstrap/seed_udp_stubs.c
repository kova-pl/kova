/* Link-only networking entry points for the portable seed and its LLVM worker. */
#include "keel/runtime/rt_net_public.h"

/* Networking is unavailable until the self-hosted runtime is built. */
int64_t keel_udp_bind_addr(const char* host, int64_t port) {
    (void)host;
    (void)port;
    return -1;
}

int64_t keel_udp_send_to_addr(int64_t fd, const char* host, int64_t port,
                              const char* data, int64_t len) {
    (void)fd;
    (void)host;
    (void)port;
    (void)data;
    (void)len;
    return -1;
}
