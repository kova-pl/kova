#pragma once
#include <stddef.h>
#include <stdint.h>
#ifdef __cplusplus
extern "C" {
#endif
typedef struct keel_h2_session keel_h2_session_t;
enum {
  KEEL_H2_OK = 0,
  KEEL_H2_INVALID = -1,
  KEEL_H2_SYSTEM = -2,
  KEEL_H2_UNAVAILABLE = -3,
  KEEL_H2_LIMIT = -4
};
enum {
  KEEL_H2_HEADERS = 1,
  KEEL_H2_DATA,
  KEEL_H2_STREAM_CLOSE,
  KEEL_H2_GOAWAY,
  KEEL_H2_WANT_READ,
  KEEL_H2_WANT_WRITE
};
const char *keel_rt_h2_backend_name(void);
/* Limits: 1..65535 streams, 0..2^31-1 window, 16384..16777215 frame.
 * NULL on failure, status in err. Sessions require serialized access. */
keel_h2_session_t *keel_rt_h2_client_new(int32_t streams, int32_t window,
                                         int32_t frame, int32_t *err);
keel_h2_session_t *keel_rt_h2_server_new(int32_t streams, int32_t window,
                                         int32_t frame, int32_t *err);
void keel_rt_h2_destroy(keel_h2_session_t *);
/* Counts or negative status. Drain until zero. */
int64_t keel_rt_h2_feed_bytes(keel_h2_session_t *, const uint8_t *, size_t);
int64_t keel_rt_h2_drain_bytes(keel_h2_session_t *, uint8_t *, size_t);
/* Headers are alternating NUL-terminated name/value pairs, including
 * pseudo-headers. Request returns stream ID. Other submissions return status.
 */
int32_t keel_rt_h2_submit_request(keel_h2_session_t *, const uint8_t *, size_t,
                                  int32_t end);
int32_t keel_rt_h2_submit_response(keel_h2_session_t *, int32_t id,
                                   const uint8_t *, size_t, int32_t end);
int32_t keel_rt_h2_submit_data(keel_h2_session_t *, int32_t id, const uint8_t *,
                               size_t, int32_t end);
/* Returns event kind, zero if done, or status. HEADERS carries one pair per
 * event followed by an empty frame marker. Detail is END_STREAM on frame
 * markers and DATA, or the error code on CLOSE/GOAWAY. LIMIT retains event
 * and reports required length. GOAWAY id denotes the last stream. */
int32_t keel_rt_h2_poll_event(keel_h2_session_t *, int32_t *id,
                              uint32_t *detail, uint8_t *out, size_t cap,
                              size_t *length);
#ifdef __cplusplus
}
#endif
