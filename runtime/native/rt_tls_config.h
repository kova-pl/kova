#pragma once

#include <stdint.h>

/* Config handles are immutable and may be shared across threads. Keep an
 * owned reference for the duration of each call. Successful streams hold
 * their own reference. ALPN is a Bytes handle with the wire-format protocol
 * list, or zero. */
int64_t keel_tls_client_config_create(const char* hostname, const char* ca_file,
                                      const char* cert_file, const char* key_file,
                                      int32_t minimum_version, int64_t alpn);
int64_t keel_tls_server_config_create(const char* cert_file, const char* key_file,
                                      const char* client_ca_file, int32_t minimum_version,
                                      int64_t alpn);
void keel_tls_config_retain(int64_t handle);
void keel_tls_config_release(int64_t handle);
int64_t keel_tls_connect_config(int64_t fd, int64_t config, uint64_t deadline);
int64_t keel_tls_accept_config(int64_t fd, int64_t config, uint64_t deadline);
int32_t keel_tls_session_reused(int64_t stream);
int64_t keel_tls_selected_alpn(int64_t stream, char* output, int64_t capacity);
