#if !defined(_WIN32) && !defined(__wasm__) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif
#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE
#endif
#include "rt_http2_sansio.h"
#if !defined(__wasm__) && (!defined(_WIN32) || defined(KEEL_HAS_NGHTTP2))
#define H2_ENABLED
#include <stdlib.h>
#include <string.h>
#if defined(_WIN32)
typedef ptrdiff_t keel_h2_ssize_t;
#else
#include <sys/types.h>
typedef ssize_t keel_h2_ssize_t;
#endif
#if defined(KEEL_HAS_NGHTTP2) && !defined(KEEL_H2_DYNAMIC)
#include <nghttp2/nghttp2.h>
#else
#include <dlfcn.h>
#include <pthread.h>
/* Private libnghttp2.so.14 ABI subset for hosts without development headers. */
typedef struct nghttp2_session nghttp2_session;
typedef struct nghttp2_session_callbacks nghttp2_session_callbacks;
typedef struct nghttp2_priority_spec nghttp2_priority_spec;
typedef struct {
  size_t length;
  int32_t stream_id;
  uint8_t type, flags, reserved;
} frame_header;
typedef union {
  frame_header hd;
  struct {
    frame_header hd;
    int32_t last_stream_id;
    uint32_t error_code;
  } goaway;
} nghttp2_frame;
typedef struct {
  uint8_t *name, *value;
  size_t namelen, valuelen;
  uint8_t flags;
} nghttp2_nv;
typedef struct {
  int32_t id;
  uint32_t value;
} nghttp2_settings_entry;
typedef union {
  int fd;
  void *ptr;
} nghttp2_data_source;
typedef struct {
  nghttp2_data_source source;
  keel_h2_ssize_t (*read_callback)(nghttp2_session *, int32_t, uint8_t *,
                                   size_t, uint32_t *, nghttp2_data_source *,
                                   void *);
} nghttp2_data_provider;
typedef int (*nghttp2_on_frame_recv_callback)(nghttp2_session *,
                                              const nghttp2_frame *, void *);
typedef int (*nghttp2_on_header_callback)(nghttp2_session *,
                                          const nghttp2_frame *,
                                          const uint8_t *, size_t,
                                          const uint8_t *, size_t, uint8_t,
                                          void *);
typedef int (*nghttp2_on_data_chunk_recv_callback)(nghttp2_session *, uint8_t,
                                                   int32_t, const uint8_t *,
                                                   size_t, void *);
typedef int (*nghttp2_on_stream_close_callback)(nghttp2_session *, int32_t,
                                                uint32_t, void *);
#endif
enum {
  H2_FRAME_DATA = 0,
  H2_FRAME_HEADERS = 1,
  H2_FRAME_GOAWAY = 7,
  H2_FLAG_END_STREAM = 1,
  H2_DATA_FLAG_EOF = 1,
  H2_SETTINGS_ENABLE_PUSH = 2,
  H2_SETTINGS_MAX_CONCURRENT_STREAMS = 3,
  H2_SETTINGS_INITIAL_WINDOW_SIZE = 4,
  H2_SETTINGS_MAX_FRAME_SIZE = 5,
  H2_ERR_CALLBACK_FAILURE = -902
};
#define API(X)                                                                 \
  X(int, session_callbacks_new, (nghttp2_session_callbacks **))                \
  X(void, session_callbacks_del, (nghttp2_session_callbacks *))                \
  X(void, session_callbacks_set_on_frame_recv_callback,                        \
    (nghttp2_session_callbacks *, nghttp2_on_frame_recv_callback))             \
  X(void, session_callbacks_set_on_header_callback,                            \
    (nghttp2_session_callbacks *, nghttp2_on_header_callback))                 \
  X(void, session_callbacks_set_on_data_chunk_recv_callback,                   \
    (nghttp2_session_callbacks *, nghttp2_on_data_chunk_recv_callback))        \
  X(void, session_callbacks_set_on_stream_close_callback,                      \
    (nghttp2_session_callbacks *, nghttp2_on_stream_close_callback))           \
  X(int, session_client_new,                                                   \
    (nghttp2_session **, const nghttp2_session_callbacks *, void *))           \
  X(int, session_server_new,                                                   \
    (nghttp2_session **, const nghttp2_session_callbacks *, void *))           \
  X(void, session_del, (nghttp2_session *))                                    \
  X(int, submit_settings,                                                      \
    (nghttp2_session *, uint8_t, const nghttp2_settings_entry *, size_t))      \
  X(int32_t, submit_headers,                                                   \
    (nghttp2_session *, uint8_t, int32_t, const nghttp2_priority_spec *,       \
     const nghttp2_nv *, size_t, void *))                                      \
  X(int, submit_data,                                                          \
    (nghttp2_session *, uint8_t, int32_t, const nghttp2_data_provider *))      \
  X(keel_h2_ssize_t, session_mem_recv,                                         \
    (nghttp2_session *, const uint8_t *, size_t))                              \
  X(keel_h2_ssize_t, session_mem_send, (nghttp2_session *, const uint8_t **))  \
  X(int, session_want_read, (nghttp2_session *))                               \
  X(int, session_want_write, (nghttp2_session *))
#define FIELD(r, n, a) r(*n) a;
struct functions {
  API(FIELD)
};
#if defined(KEEL_HAS_NGHTTP2) && !defined(KEEL_H2_DYNAMIC)
#define LINK(r, n, a) .n = nghttp2_##n,
static const struct functions api = {API(LINK)};
static int available(void) { return 1; }
#else
static struct functions api;
static int loaded;
static void load(void) {
  static const char *const candidates[] = {
#ifdef KEEL_H2_DYNAMIC
      KEEL_H2_DYNAMIC,
#endif
#if defined(__APPLE__)
      "libnghttp2.14.dylib",
      "libnghttp2.dylib",
      "/opt/homebrew/lib/libnghttp2.14.dylib",
      "/opt/homebrew/lib/libnghttp2.dylib",
      "/usr/local/lib/libnghttp2.14.dylib",
      "/usr/local/lib/libnghttp2.dylib",
#else
      "libnghttp2.so.14",
      "libnghttp2.so",
#endif
  };
  void *lib = NULL;
  for (size_t i = 0; i < sizeof(candidates) / sizeof(candidates[0]); i++) {
    lib = dlopen(candidates[i], RTLD_NOW | RTLD_LOCAL);
    if (lib)
      break;
  }
  if (!lib)
    return;
#define LOAD(r, n, a)                                                          \
  do {                                                                         \
    void *p = dlsym(lib, "nghttp2_" #n);                                       \
    if (!p) {                                                                  \
      memset(&api, 0, sizeof api);                                             \
      dlclose(lib);                                                            \
      return;                                                                  \
    }                                                                          \
    memcpy(&api.n, &p, sizeof p);                                              \
  } while (0);
  API(LOAD)
  loaded = 1;
}
static int available(void) {
  static pthread_once_t once = PTHREAD_ONCE_INIT;
  pthread_once(&once, load);
  return loaded;
}
#endif

typedef struct block {
  struct block *next;
  int32_t kind, id;
  uint32_t detail;
  size_t len, pos;
  uint8_t bytes[];
} block;
struct keel_h2_session {
  nghttp2_session *session;
  int server, failed;
  block *first, *last, *pending;
  size_t used;
  uint8_t *tx_buf;
  size_t tx_cap, tx_pos, tx_len;
};
typedef keel_h2_session_t H;
#define BUDGET (16u * 1024 * 1024)
#define TX_RECLAIM_THRESHOLD (16u * 1024)
static void reclaim_tx_buf(H *s) {
  if (s->tx_buf) {
    free(s->tx_buf);
    s->tx_buf = NULL;
  }
  s->used -= s->tx_cap;
  s->tx_cap = 0;
  s->tx_pos = 0;
  s->tx_len = 0;
}
static block *alloc_block(H *s, int kind, int32_t id, uint32_t detail,
                          size_t len) {
  if (len > BUDGET - sizeof(block) || s->used > BUDGET - sizeof(block) - len)
    return NULL;
  block *b = malloc(sizeof *b + len);
  if (b) {
    *b = (block){NULL, kind, id, detail, len, 0};
    s->used += sizeof *b + len;
  }
  return b;
}
static void release(H *s, block *b) {
  s->used -= sizeof *b + b->len;
  free(b);
}
static int queue(H *s, block *b) {
  if (!b)
    return H2_ERR_CALLBACK_FAILURE;
  if (s->last)
    s->last->next = b;
  else
    s->first = b;
  s->last = b;
  return 0;
}
static int header(nghttp2_session *n, const nghttp2_frame *f, const uint8_t *k,
                  size_t kl, const uint8_t *v, size_t vl, uint8_t flags,
                  void *u) {
  (void)n;
  (void)flags;
  if (kl > BUDGET || vl > BUDGET)
    return H2_ERR_CALLBACK_FAILURE;
  block *b = alloc_block(u, KEEL_H2_HEADERS, f->hd.stream_id, 0, kl + vl + 2);
  if (b) {
    if (kl)
      memcpy(b->bytes, k, kl);
    b->bytes[kl] = 0;
    if (vl)
      memcpy(b->bytes + kl + 1, v, vl);
    b->bytes[b->len - 1] = 0;
  }
  return queue(u, b);
}
static int frame(nghttp2_session *n, const nghttp2_frame *f, void *u) {
  (void)n;
  if (f->hd.type == H2_FRAME_GOAWAY)
    return queue(u, alloc_block(u, KEEL_H2_GOAWAY, f->goaway.last_stream_id,
                                f->goaway.error_code, 0));
  if (f->hd.type == H2_FRAME_HEADERS ||
      (f->hd.type == H2_FRAME_DATA && (f->hd.flags & H2_FLAG_END_STREAM)))
    return queue(u, alloc_block(u,
                                f->hd.type == H2_FRAME_HEADERS ? KEEL_H2_HEADERS
                                                               : KEEL_H2_DATA,
                                f->hd.stream_id,
                                f->hd.flags & H2_FLAG_END_STREAM, 0));
  return 0;
}
static int chunk(nghttp2_session *n, uint8_t flags, int32_t id,
                 const uint8_t *p, size_t len, void *u) {
  (void)n;
  (void)flags;
  block *b = alloc_block(u, KEEL_H2_DATA, id, 0, len);
  if (b && len)
    memcpy(b->bytes, p, len);
  return queue(u, b);
}
static void unlink_body(H *s, block *b) {
  block **p = &s->pending;
  while (*p && *p != b)
    p = &(*p)->next;
  if (*p == b) {
    *p = b->next;
    release(s, b);
  }
}
static int closed(nghttp2_session *n, int32_t id, uint32_t code, void *u) {
  (void)n;
  H *s = u;
  for (block *b = s->pending, *next; b; b = next) {
    next = b->next;
    if (b->id == id)
      unlink_body(s, b);
  }
  return queue(s, alloc_block(s, KEEL_H2_STREAM_CLOSE, id, code, 0));
}
static keel_h2_ssize_t body(nghttp2_session *n, int32_t id, uint8_t *out,
                            size_t cap, uint32_t *flags,
                            nghttp2_data_source *src, void *u) {
  (void)n;
  (void)id;
  block *b = src->ptr;
  size_t len = b->len - b->pos;
  if (len > cap)
    len = cap;
  if (len)
    memcpy(out, b->bytes + b->pos, len);
  b->pos += len;
  if (b->pos == b->len) {
    *flags |= H2_DATA_FLAG_EOF;
    unlink_body(u, b);
  }
  return (keel_h2_ssize_t)len;
}
#else
typedef keel_h2_session_t H;
static int available(void) { return 0; }
#endif
const char *keel_rt_h2_backend_name(void) {
  return available() ? "nghttp2" : "none";
}
void keel_rt_h2_destroy(H *s) {
#ifdef H2_ENABLED
  if (!s)
    return;
  if (s->session)
    api.session_del(s->session);
  while (s->first) {
    block *b = s->first;
    s->first = b->next;
    release(s, b);
  }
  s->last = NULL;
  while (s->pending)
    unlink_body(s, s->pending);
  reclaim_tx_buf(s);
  free(s);
#else
  (void)s;
#endif
}
static H *create(int server, int32_t streams, int32_t window, int32_t max,
                 int32_t *err) {
  int32_t ignored;
  if (!err)
    err = &ignored;
  *err = KEEL_H2_INVALID;
  if (streams < 1 || streams > 65535 || window < 0 || max < 16384 ||
      max > 16777215)
    return NULL;
  *err = KEEL_H2_UNAVAILABLE;
#ifdef H2_ENABLED
  if (!available())
    return NULL;
  *err = KEEL_H2_SYSTEM;
  H *s = calloc(1, sizeof *s);
  if (!s)
    return NULL;
  s->server = server;
  nghttp2_session_callbacks *c;
  if (api.session_callbacks_new(&c)) {
    free(s);
    return NULL;
  }
  api.session_callbacks_set_on_frame_recv_callback(c, frame);
  api.session_callbacks_set_on_header_callback(c, header);
  api.session_callbacks_set_on_data_chunk_recv_callback(c, chunk);
  api.session_callbacks_set_on_stream_close_callback(c, closed);
  int rc = (server ? api.session_server_new
                   : api.session_client_new)(&s->session, c, s);
  api.session_callbacks_del(c);
  nghttp2_settings_entry settings[] = {
      {H2_SETTINGS_MAX_CONCURRENT_STREAMS, (uint32_t)streams},
      {H2_SETTINGS_INITIAL_WINDOW_SIZE, (uint32_t)window},
      {H2_SETTINGS_MAX_FRAME_SIZE, (uint32_t)max},
      {H2_SETTINGS_ENABLE_PUSH, 0}};
  if (rc || api.submit_settings(s->session, 0, settings, server ? 3 : 4)) {
    keel_rt_h2_destroy(s);
    return NULL;
  }
  *err = 0;
  return s;
#else
  (void)server;
  return NULL;
#endif
}
H *keel_rt_h2_client_new(int32_t a, int32_t b, int32_t c, int32_t *e) {
  return create(0, a, b, c, e);
}
H *keel_rt_h2_server_new(int32_t a, int32_t b, int32_t c, int32_t *e) {
  return create(1, a, b, c, e);
}
int64_t keel_rt_h2_feed_bytes(H *s, const uint8_t *p, size_t len) {
  if (!s || !p || !len || len > INT32_MAX)
    return KEEL_H2_INVALID;
#ifdef H2_ENABLED
  if (s->failed)
    return KEEL_H2_INVALID;
  keel_h2_ssize_t n = api.session_mem_recv(s->session, p, len);
  if (n < 0) {
    s->failed = 1;
    return KEEL_H2_INVALID;
  }
  return (int64_t)n;
#else
  return KEEL_H2_UNAVAILABLE;
#endif
}
int64_t keel_rt_h2_drain_bytes(H *s, uint8_t *out, size_t cap) {
  if (!s || !out || !cap)
    return KEEL_H2_INVALID;
#ifdef H2_ENABLED
  if (s->failed)
    return KEEL_H2_INVALID;
  if (s->tx_pos < s->tx_len) {
    size_t avail = s->tx_len - s->tx_pos;
    size_t take = cap < avail ? cap : avail;
    memcpy(out, s->tx_buf + s->tx_pos, take);
    s->tx_pos += take;
    if (s->tx_pos == s->tx_len) {
      s->tx_pos = 0;
      s->tx_len = 0;
      if (s->tx_cap > TX_RECLAIM_THRESHOLD)
        reclaim_tx_buf(s);
    }
    return (int64_t)take;
  }
  const uint8_t *wire = NULL;
  keel_h2_ssize_t n = api.session_mem_send(s->session, &wire);
  if (n < 0) {
    s->failed = 1;
    return KEEL_H2_SYSTEM;
  }
  if (!n)
    return 0;
  size_t total = (size_t)n;
  if (total <= cap) {
    memcpy(out, wire, total);
    return (int64_t)total;
  }
  size_t rem = total - cap;
  if (rem > s->tx_cap) {
    size_t delta = rem - s->tx_cap;
    if (rem > BUDGET || s->used > BUDGET - delta) {
      s->failed = 1;
      return KEEL_H2_LIMIT;
    }
    uint8_t *buf = realloc(s->tx_buf, rem);
    if (!buf) {
      s->failed = 1;
      return KEEL_H2_SYSTEM;
    }
    s->tx_buf = buf;
    s->used += delta;
    s->tx_cap = rem;
  }
  memcpy(out, wire, cap);
  memcpy(s->tx_buf, wire + cap, rem);
  s->tx_pos = 0;
  s->tx_len = rem;
  return (int64_t)cap;
#else
  return KEEL_H2_UNAVAILABLE;
#endif
}
static int32_t headers(H *s, int32_t id, const uint8_t *p, size_t len,
                       int32_t end) {
  if (!s || !p || !len || len > 65536 || (end != 0 && end != 1))
    return KEEL_H2_INVALID;
#ifdef H2_ENABLED
  if (s->failed || s->server != (id > 0))
    return KEEL_H2_INVALID;
  nghttp2_nv fields[128];
  size_t count = 0;
  const uint8_t *stop = p + len;
  while (p < stop) {
    const uint8_t *k = memchr(p, 0, (size_t)(stop - p));
    if (!k || k == p || k + 1 >= stop || count == 128)
      return KEEL_H2_INVALID;
    const uint8_t *v = memchr(k + 1, 0, (size_t)(stop - (k + 1)));
    if (!v)
      return KEEL_H2_INVALID;
    fields[count++] = (nghttp2_nv){(uint8_t *)p, (uint8_t *)(k + 1),
                                   (size_t)(k - p), (size_t)(v - (k + 1)), 0};
    p = v + 1;
  }
  uint8_t flags = end ? H2_FLAG_END_STREAM : 0;
  int32_t rc =
      api.submit_headers(s->session, flags, id, NULL, fields, count, NULL);
  return rc < 0 ? KEEL_H2_INVALID : rc;
#else
  (void)id;
  return KEEL_H2_UNAVAILABLE;
#endif
}
int32_t keel_rt_h2_submit_request(H *s, const uint8_t *p, size_t len,
                                  int32_t end) {
  return headers(s, -1, p, len, end);
}
int32_t keel_rt_h2_submit_response(H *s, int32_t id, const uint8_t *p,
                                   size_t len, int32_t end) {
  return id > 0 ? headers(s, id, p, len, end) : KEEL_H2_INVALID;
}
int32_t keel_rt_h2_submit_data(H *s, int32_t id, const uint8_t *p, size_t len,
                               int32_t end) {
  if (!s || id <= 0 || (!p && len) || (end != 0 && end != 1))
    return KEEL_H2_INVALID;
#ifdef H2_ENABLED
  if (s->failed)
    return KEEL_H2_INVALID;
  block *b = alloc_block(s, 0, id, 0, len);
  if (!b)
    return KEEL_H2_LIMIT;
  if (len)
    memcpy(b->bytes, p, len);
  b->next = s->pending;
  s->pending = b;
  nghttp2_data_provider provider = {.source = {.ptr = b},
                                    .read_callback = body};
  uint8_t flags = end ? H2_FLAG_END_STREAM : 0;
  if (api.submit_data(s->session, flags, id, &provider)) {
    unlink_body(s, b);
    return KEEL_H2_INVALID;
  }
  return 0;
#else
  return KEEL_H2_UNAVAILABLE;
#endif
}
int32_t keel_rt_h2_poll_event(H *s, int32_t *id, uint32_t *detail, uint8_t *out,
                              size_t cap, size_t *length) {
  if (!s || !id || !detail || (!out && cap) || !length)
    return KEEL_H2_INVALID;
  *id = 0;
  *detail = 0;
  *length = 0;
#ifdef H2_ENABLED
  if (s->failed)
    return KEEL_H2_INVALID;
  block *b = s->first;
  if (!b) {
    if (s->tx_pos < s->tx_len || api.session_want_write(s->session))
      return KEEL_H2_WANT_WRITE;
    return api.session_want_read(s->session) ? KEEL_H2_WANT_READ : 0;
  }
  *id = b->id;
  *detail = b->detail;
  *length = b->len;
  if (cap < b->len)
    return KEEL_H2_LIMIT;
  if (b->len)
    memcpy(out, b->bytes, b->len);
  int kind = b->kind;
  s->first = b->next;
  if (!s->first)
    s->last = NULL;
  release(s, b);
  return kind;
#else
  return KEEL_H2_UNAVAILABLE;
#endif
}
