#pragma once

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Numeric IPv4/IPv6 addresses in resolver order, separated by newlines.
 * Returns a Keel-runtime string, or "" on failure or cancellation. */
const char* keel_net_resolve_host(const char* host, int64_t port);

/* Bind accepts port zero and creates an IPv6-only socket for IPv6 addresses.
 * Close with keel_tcp_close or keel_udp_close, including after reactor waits. */
int64_t keel_tcp_listen_addr(const char* host, int64_t port);
int64_t keel_tcp_connect_addr(const char* host, int64_t port);
int64_t keel_udp_bind_addr(const char* host, int64_t port);
int64_t keel_net_local_port(int64_t fd);
int64_t keel_udp_send_to_addr(int64_t fd, const char* host, int64_t port,
                              const char* data, int64_t length);

/* One available stream chunk per call. The caller retains the Bytes handle
 * and serializes mutations while the operation is parked on the reactor. */
int64_t keel_net_send_buffer(int64_t fd, int64_t buffer);
int64_t keel_net_recv_buffer(int64_t fd, int64_t buffer);

#ifdef __cplusplus
}
#endif
