#pragma once
#include <stddef.h>
#include <stdint.h>
#ifdef __cplusplus
extern "C" {
#endif
typedef struct keel_quic_conn keel_quic_conn_t;
enum {
  KEEL_QUIC_OK = 0,
  KEEL_QUIC_INVALID = -1,
  KEEL_QUIC_SYSTEM = -2,
  KEEL_QUIC_UNAVAILABLE = -3,
  KEEL_QUIC_LIMIT = -4,
  KEEL_QUIC_AGAIN = -5
};
enum { KEEL_QUIC_HEADER = 1, KEEL_QUIC_DATA = 2, KEEL_QUIC_FIN = 3 };
const char *keel_rt_quic_backend_name(void);
/* One fixed path per connection. Serialize calls. Client takes DNS name
 * and trust PEM, server takes chain PEM and key PEM. All inputs borrowed
 * for one call. NULL on failure, negative status in err. */
keel_quic_conn_t *keel_rt_quic_client_new(const uint8_t *name, size_t name_len,
                                          const uint8_t *trust,
                                          size_t trust_len, int32_t *err);
keel_quic_conn_t *keel_rt_quic_server_new(const uint8_t *cert, size_t cert_len,
                                          const uint8_t *key, size_t key_len,
                                          int32_t *err);
void keel_rt_quic_destroy(keel_quic_conn_t *);
/* Absolute monotonic nanoseconds. Drain with >=1200 bytes until zero.
 * Feed returns status. Next timeout returns INT64_MAX if unscheduled. */
int32_t keel_rt_quic_feed_datagram(keel_quic_conn_t *, const uint8_t *, size_t,
                                   int64_t now_ns);
int64_t keel_rt_quic_drain_datagram(keel_quic_conn_t *, uint8_t *, size_t,
                                    int64_t now_ns);
int64_t keel_rt_quic_next_timeout_ns(keel_quic_conn_t *);
int32_t keel_rt_quic_handle_expiry(keel_quic_conn_t *, int64_t now_ns);
/* Client opens a request stream (AGAIN until ready). Both endpoints submit
 * headers (alternating NUL-terminated names and values) before body writes.
 * Write returns accepted bytes. Read returns bytes and sets id/kind for
 * the next header pair, body chunk, or FIN. AGAIN means no event. */
int64_t keel_rt_quic_open_stream(keel_quic_conn_t *);
int32_t keel_rt_quic_submit_headers(keel_quic_conn_t *, int64_t id,
                                    const uint8_t *, size_t, int32_t fin);
int64_t keel_rt_quic_write_stream(keel_quic_conn_t *, int64_t id,
                                  const uint8_t *, size_t, int32_t fin);
int64_t keel_rt_quic_read_stream(keel_quic_conn_t *, int64_t *id, int32_t *kind,
                                 uint8_t *, size_t);
int32_t keel_rt_quic_close_conn(keel_quic_conn_t *, int64_t app_error);
#ifdef __cplusplus
}
#endif
