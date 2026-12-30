#pragma once

#include "kova/runtime/rt_core.h"

#ifdef __cplusplus
extern "C" {
#endif

typedef struct keel_net_egress_policy {
    keel_scoped_slot_t slot;
    const struct keel_net_egress_policy* outer;
    struct keel_net_egress_rule* rules;
    size_t count;
} keel_net_egress_policy_t;

/* Copies the allowlist into an execution-local scope. Entries accept DNS names,
 * *.suffix, IP literals, CIDRs, and localhost (loopback). Append :port to
 * constrain the port, using brackets for IPv6, e.g. [::1]:443. An empty list
 * denies all egress. The first nonempty allowlist requires unrestricted
 * egress. Nested allowlists intersect with their outer policies.
 * Failure leaves the scope inactive. Pop in LIFO order. */
bool keel_net_egress_push_allowlist(keel_net_egress_policy_t* policy,
                                   const char* const* entries, size_t count);
void keel_net_egress_pop(keel_net_egress_policy_t* policy);
/* Checks a name or literal without resolving it. Socket paths also enforce
 * every scope against the actual destination selected by the resolver. */
bool keel_net_egress_check(const char* host, int64_t port);

/* Numeric IPv4/IPv6 addresses in resolver order, separated by newlines.
 * Returns a Keel-runtime string, or "" on failure or cancellation. */
const char* keel_net_resolve_host(const char* host, int64_t port);

/* KOV-2179: Async DNS mode and testable resolver APIs.
 * Mode values: 0 = auto, 1 = kova, 2 = system (controlled via KOVA_DNS_MODE). */
int32_t kova_dns_mode(void);
const char* kova_dns_resolve_with_server(const char* host, const char* server_ip,
                                         int64_t server_port, int64_t timeout_ms,
                                         int64_t attempts);
const char* kova_dns_resolve_with_servers(const char* host, const char* server_list,
                                          int64_t timeout_ms, int64_t attempts);
const char* kova_dns_resolve_srv(const char* name);
const char* kova_dns_resolve_srv_with_server(const char* name, const char* server_ip,
                                             int64_t server_port, int64_t timeout_ms,
                                             int64_t attempts);
const char* kova_dns_resolve_srv_with_servers(const char* name, const char* server_list,
                                              int64_t timeout_ms, int64_t attempts);
bool kova_dns_parse_resolv_options_for_test(const char* text, int32_t* out_ndots,
                                            int32_t* out_timeout_ms, int32_t* out_attempts);
bool kova_dns_nsswitch_allows_async_for_test(const char* text);

/* Bind accepts port zero and creates an IPv6-only socket for IPv6 addresses.
 * Numeric binds need listen authority. Hostname lookup also needs egress
 * authority for the name and port.
 * Close with keel_tcp_close or keel_udp_close, including after reactor waits. */
int64_t keel_tcp_listen_addr(const char* host, int64_t port);
int64_t keel_tcp_connect_addr(const char* host, int64_t port);
int64_t keel_udp_bind_addr(const char* host, int64_t port);
int64_t keel_net_local_port(int64_t fd);
/* Write network-order IP bytes to a 16-byte buffer (if supplied).
 * Return (IP version << 16) | host-order port, or -1 on failure. */
int64_t keel_net_socket_addr(int64_t fd, int32_t peer, uint8_t* bytes, uint32_t* scope_id);

typedef struct {
    uint32_t trigger_kind;
    int32_t os_errno;
    uint64_t conn_idle_ms;
    uint64_t reuse_count;
    uint32_t tcp_state;
    uint32_t rtt_us;
    uint32_t rttvar_us;
    uint32_t snd_cwnd;
    uint32_t total_retrans;
    uint32_t lost_packets;
    uint32_t local_port;
    uint32_t classification;
} keel_tcp_slowpath_info_abi_t;

keel_tcp_slowpath_info_abi_t keel_net_read_tcp_slowpath_info(
    int64_t fd, uint32_t trigger_kind, int32_t os_errno, uint64_t conn_idle_ms, uint64_t reuse_count);
int64_t keel_udp_send_to_addr(int64_t fd, const char* host, int64_t port,
                              const char* data, int64_t length);

/* One available stream chunk per call. The caller retains the Bytes handle
 * and serializes mutations while the operation is parked on the reactor. */
int64_t keel_net_send_buffer(int64_t fd, int64_t buffer);
int64_t keel_net_recv_buffer(int64_t fd, int64_t buffer);

#ifdef __cplusplus
}
#endif
