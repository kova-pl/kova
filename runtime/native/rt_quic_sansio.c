#if !defined(_WIN32) && !defined(__wasm__) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif
#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE
#endif
#include "rt_quic_sansio.h"
typedef keel_quic_conn_t Q;
#if defined(KEEL_HAS_NGTCP2) && defined(KEEL_HAS_NGHTTP3) &&                   \
    defined(KEEL_HAS_NGTCP2_CRYPTO_GNUTLS) && !defined(__wasm__)
#define NATIVE_QUIC
#include "rt_crypto_provider.h"
#include <gnutls/crypto.h>
#include <nghttp3/nghttp3.h>
#include <ngtcp2/ngtcp2_crypto.h>
#include <ngtcp2/ngtcp2_crypto_gnutls.h>
#include <stdlib.h>
#include <string.h>
#ifdef KEEL_QUIC_DYNAMIC
#include <dlfcn.h>
#include <pthread.h>
#define L lib.
#define IMPORTS(X)                                                             \
  X(crypto, gnutls_alpn_set_protocols)                                         \
  X(crypto, gnutls_certificate_allocate_credentials)                           \
  X(crypto, gnutls_certificate_free_credentials)                               \
  X(crypto, gnutls_certificate_set_x509_key_mem)                               \
  X(crypto, gnutls_certificate_set_x509_trust_mem)                             \
  X(crypto, gnutls_credentials_set)                                            \
  X(crypto, gnutls_deinit)                                                     \
  X(crypto, gnutls_init)                                                       \
  X(crypto, gnutls_priority_set_direct)                                        \
  X(crypto, gnutls_rnd)                                                        \
  X(crypto, gnutls_server_name_set)                                            \
  X(crypto, gnutls_session_set_ptr)                                            \
  X(crypto, gnutls_session_set_verify_cert)                                    \
  X(http, nghttp3_conn_add_ack_offset)                                         \
  X(http, nghttp3_conn_add_write_offset)                                       \
  X(http, nghttp3_conn_bind_control_stream)                                    \
  X(http, nghttp3_conn_bind_qpack_streams)                                     \
  X(http, nghttp3_conn_block_stream)                                           \
  X(http, nghttp3_conn_client_new_versioned)                                   \
  X(http, nghttp3_conn_close_stream)                                           \
  X(http, nghttp3_conn_del)                                                    \
  X(http, nghttp3_conn_read_stream)                                            \
  X(http, nghttp3_conn_resume_stream)                                          \
  X(http, nghttp3_conn_server_new_versioned)                                   \
  X(http, nghttp3_conn_set_max_client_streams_bidi)                            \
  X(http, nghttp3_conn_submit_request)                                         \
  X(http, nghttp3_conn_submit_response)                                        \
  X(http, nghttp3_conn_unblock_stream)                                         \
  X(http, nghttp3_conn_writev_stream)                                          \
  X(http, nghttp3_rcbuf_get_buf)                                               \
  X(http, nghttp3_settings_default_versioned)                                  \
  X(tcp, ngtcp2_accept)                                                        \
  X(tcp, ngtcp2_ccerr_default)                                                 \
  X(tcp, ngtcp2_ccerr_set_application_error)                                   \
  X(tcp, ngtcp2_conn_client_new_versioned)                                     \
  X(tcp, ngtcp2_conn_del)                                                      \
  X(tcp, ngtcp2_conn_extend_max_offset)                                        \
  X(tcp, ngtcp2_conn_extend_max_stream_offset)                                 \
  X(tcp, ngtcp2_conn_extend_max_streams_bidi)                                  \
  X(tcp, ngtcp2_conn_get_expiry)                                               \
  X(tcp, ngtcp2_conn_handle_expiry)                                            \
  X(tcp, ngtcp2_conn_open_bidi_stream)                                         \
  X(tcp, ngtcp2_conn_open_uni_stream)                                          \
  X(tcp, ngtcp2_conn_read_pkt_versioned)                                       \
  X(tcp, ngtcp2_conn_server_new_versioned)                                     \
  X(tcp, ngtcp2_conn_set_tls_native_handle)                                    \
  X(tcp, ngtcp2_conn_update_pkt_tx_time)                                       \
  X(tcp, ngtcp2_conn_write_connection_close_versioned)                         \
  X(tcp, ngtcp2_conn_writev_stream_versioned)                                  \
  X(crypto, ngtcp2_crypto_client_initial_cb)                                   \
  X(crypto, ngtcp2_crypto_decrypt_cb)                                          \
  X(crypto, ngtcp2_crypto_delete_crypto_aead_ctx_cb)                           \
  X(crypto, ngtcp2_crypto_delete_crypto_cipher_ctx_cb)                         \
  X(crypto, ngtcp2_crypto_encrypt_cb)                                          \
  X(crypto, ngtcp2_crypto_get_path_challenge_data_cb)                          \
  X(crypto, ngtcp2_crypto_gnutls_configure_client_session)                     \
  X(crypto, ngtcp2_crypto_gnutls_configure_server_session)                     \
  X(crypto, ngtcp2_crypto_hp_mask_cb)                                          \
  X(crypto, ngtcp2_crypto_recv_client_initial_cb)                              \
  X(crypto, ngtcp2_crypto_recv_crypto_data_cb)                                 \
  X(crypto, ngtcp2_crypto_recv_retry_cb)                                       \
  X(crypto, ngtcp2_crypto_update_key_cb)                                       \
  X(crypto, ngtcp2_crypto_version_negotiation_cb)                              \
  X(tcp, ngtcp2_settings_default_versioned)                                    \
  X(tcp, ngtcp2_transport_params_default_versioned)
#define FIELD(module, name) __typeof__(&name) name;
static struct {
  IMPORTS(FIELD)
} lib;
static int loaded;
static void load(void) {
  void *tls = NULL;
#ifdef KEEL_PATH_gnutls
  tls = dlopen(KEEL_PATH_gnutls, RTLD_NOW | RTLD_LOCAL);
#elif defined(__APPLE__)
  tls = dlopen("libgnutls.30.dylib", RTLD_NOW | RTLD_LOCAL);
  if (!tls)
    tls = dlopen("libgnutls.dylib", RTLD_NOW | RTLD_LOCAL);
#else
  tls = dlopen("libgnutls.so.30", RTLD_NOW | RTLD_LOCAL);
#endif
#ifdef KEEL_PATH_ngtcp2
  void *tcp = dlopen(KEEL_PATH_ngtcp2, RTLD_NOW | RTLD_LOCAL);
  void *crypto = dlopen(KEEL_PATH_ngtcp2_crypto_gnutls, RTLD_NOW | RTLD_LOCAL);
  void *http = dlopen(KEEL_PATH_nghttp3, RTLD_NOW | RTLD_LOCAL);
#elif defined(__APPLE__)
  void *tcp = dlopen("libngtcp2.16.dylib", RTLD_NOW | RTLD_LOCAL);
  void *crypto =
      dlopen("libngtcp2_crypto_gnutls.8.dylib", RTLD_NOW | RTLD_LOCAL);
  void *http = dlopen("libnghttp3.9.dylib", RTLD_NOW | RTLD_LOCAL);
#else
  void *tcp = dlopen("libngtcp2.so.16", RTLD_NOW | RTLD_LOCAL);
  void *crypto = dlopen("libngtcp2_crypto_gnutls.so.8", RTLD_NOW | RTLD_LOCAL);
  void *http = dlopen("libnghttp3.so.9", RTLD_NOW | RTLD_LOCAL);
#endif
  if (!tcp || !http || !crypto) {
    goto missing;
  }
#define LOAD(module, name)                                                     \
  do {                                                                         \
    void *p = dlsym(module, #name);                                            \
    if (!p && tls)                                                             \
      p = dlsym(tls, #name);                                                   \
    if (!p)                                                                    \
      goto missing;                                                            \
    memcpy(&lib.name, &p, sizeof p);                                           \
  } while (0);
  IMPORTS(LOAD)
  loaded = 1;
  return;
missing:
  memset(&lib, 0, sizeof lib);
  if (http) {
    dlclose(http);
  }
  if (crypto) {
    dlclose(crypto);
  }
  if (tcp) {
    dlclose(tcp);
  }
  if (tls) {
    dlclose(tls);
  }
}
static int available(void) {
  static pthread_once_t once = PTHREAD_ONCE_INIT;
  pthread_once(&once, load);
  return loaded;
}
#else
#define L
static int available(void) { return 1; }
#endif
typedef struct chunk {
  struct chunk *next;
  int64_t id;
  int kind, submitted;
  size_t size, offset;
  uint8_t data[];
} chunk;
typedef struct {
  int64_t id;
  enum { FREE, OPEN, BODY, FINISHED } state;
} Request;
struct keel_quic_conn {
  Request requests[100];
  ngtcp2_conn *transport;
  nghttp3_conn *http;
  ngtcp2_crypto_conn_ref ref;
  gnutls_certificate_credentials_t cred;
  gnutls_session_t tls;
  char host[254];
  ngtcp2_sockaddr_in local, remote;
  ngtcp2_path path;
  int server, ready, failed, closing;
  int64_t now, code;
  size_t used;
  chunk *rx, *tx, *rx_tail;
};
static Request *request(Q *q, int64_t id, int create) {
  Request *slot = NULL;
  for (size_t i = 0; i < 100; i++) {
    Request *r = &q->requests[i];
    if (!r->state)
      slot = r;
    else if (r->id == id)
      return r;
  }
  if (!create || !slot)
    return NULL;
  *slot = (Request){id, OPEN};
  return slot;
}
static void pop(Q *q, chunk **head) {
  chunk *c = *head;
  *head = c->next;
  if (head == &q->rx && !q->rx) {
    q->rx_tail = NULL;
  }
  q->used -= sizeof *c + c->size;
  free(c);
}
static void unlink_tx(Q *q, chunk *target) {
  for (chunk **p = &q->tx; *p; p = &(*p)->next) {
    if (*p == target) {
      pop(q, p);
      return;
    }
  }
}
static chunk *append(Q *q, chunk **head, int64_t id, int kind, size_t size) {
  if (size > 1048576u || sizeof(chunk) + size > 8388608u ||
      q->used > 8388608u - sizeof(chunk) - size) {
    return NULL;
  }
  chunk *c = calloc(1, sizeof *c + size);
  if (!c) {
    return NULL;
  }
  q->used += sizeof *c + size;
  c->id = id;
  c->size = size;
  c->kind = kind;
  if (head == &q->rx) {
    if (q->rx)
      q->rx_tail->next = c;
    else
      q->rx = c;
    q->rx_tail = c;
    return c;
  }
  while (*head) {
    head = &(*head)->next;
  }
  *head = c;
  return c;
}
static int header(nghttp3_conn *h, int64_t id, int32_t token, nghttp3_rcbuf *k,
                  nghttp3_rcbuf *v, uint8_t flags, void *u, void *stream) {
  (void)h;
  (void)token;
  (void)flags;
  (void)stream;
  Q *q = u;
  if (q->server && !request(q, id, 1))
    return NGHTTP3_ERR_CALLBACK_FAILURE;
  nghttp3_vec key = L nghttp3_rcbuf_get_buf(k),
              value = L nghttp3_rcbuf_get_buf(v);
  if (key.len > 65536u || value.len > 65536u) {
    return NGHTTP3_ERR_CALLBACK_FAILURE;
  }
  chunk *c = append(q, &q->rx, id, KEEL_QUIC_HEADER, key.len + value.len + 2);
  if (!c) {
    return NGHTTP3_ERR_CALLBACK_FAILURE;
  }
  if (key.len) {
    memcpy(c->data, key.base, key.len);
  }
  if (value.len) {
    memcpy(c->data + key.len + 1, value.base, value.len);
  }
  return 0;
}
static int data(nghttp3_conn *h, int64_t id, const uint8_t *p, size_t n,
                void *u, void *stream) {
  (void)h;
  (void)stream;
  Q *q = u;
  chunk *c = append(q, &q->rx, id, KEEL_QUIC_DATA, n);
  if (!c) {
    return NGHTTP3_ERR_CALLBACK_FAILURE;
  }
  if (n) {
    memcpy(c->data, p, n);
  }
  return 0;
}
static int end(nghttp3_conn *h, int64_t id, void *u, void *stream) {
  (void)h;
  (void)stream;
  Q *q = u;
  return append(q, &q->rx, id, KEEL_QUIC_FIN, 0) ? 0
                                                 : NGHTTP3_ERR_CALLBACK_FAILURE;
}
static void consume(Q *q, int64_t id, size_t n) {
  if (!q->transport || !n) {
    return;
  }
  L ngtcp2_conn_extend_max_stream_offset(q->transport, id, n);
  L ngtcp2_conn_extend_max_offset(q->transport, n);
}
static int deferred_consume(nghttp3_conn *h, int64_t id, size_t n, void *u,
                            void *stream) {
  (void)h;
  (void)stream;
  consume(u, id, n);
  return 0;
}
static int receive(ngtcp2_conn *t, uint32_t flags, int64_t id, uint64_t off,
                   const uint8_t *p, size_t n, void *u, void *stream) {
  (void)t;
  (void)off;
  (void)stream;
  Q *q = u;
  if (!q->http) {
    return NGTCP2_ERR_CALLBACK_FAILURE;
  }
  nghttp3_ssize len = L nghttp3_conn_read_stream(
      q->http, id, p, n, !!(flags & NGTCP2_STREAM_DATA_FLAG_FIN));
  if (len < 0) {
    return NGTCP2_ERR_CALLBACK_FAILURE;
  }
  consume(q, id, (size_t)len);
  return 0;
}
static int ack(ngtcp2_conn *t, int64_t id, uint64_t off, uint64_t n, void *u,
               void *stream) {
  (void)t;
  (void)off;
  (void)stream;
  Q *q = u;
  return L nghttp3_conn_add_ack_offset(q->http, id, n)
             ? NGTCP2_ERR_CALLBACK_FAILURE
             : 0;
}
static int stream_closed(ngtcp2_conn *t, uint32_t flags, int64_t id,
                         uint64_t code, void *u, void *stream) {
  (void)flags;
  (void)stream;
  Q *q = u;
  Request *r = request(q, id, 0);
  if (r)
    r->state = FREE;
  int rc = L nghttp3_conn_close_stream(q->http, id,
                                       code ? code : NGHTTP3_H3_NO_ERROR);
  if (rc && rc != NGHTTP3_ERR_STREAM_NOT_FOUND) {
    return NGTCP2_ERR_CALLBACK_FAILURE;
  }
  for (chunk **p = &q->tx; *p;) {
    if ((*p)->id == id) {
      pop(q, p);
    } else {
      p = &(*p)->next;
    }
  }
  if (q->server && !(id & 3)) {
    L ngtcp2_conn_extend_max_streams_bidi(t, 1);
  }
  return 0;
}
static int unblock(ngtcp2_conn *t, int64_t id, uint64_t max, void *u,
                   void *stream) {
  (void)t;
  (void)max;
  (void)stream;
  Q *q = u;
  return L nghttp3_conn_unblock_stream(q->http, id)
             ? NGTCP2_ERR_CALLBACK_FAILURE
             : 0;
}
static nghttp3_ssize provide(nghttp3_conn *h, int64_t id, nghttp3_vec *v,
                             size_t cap, uint32_t *flags, void *u,
                             void *stream) {
  (void)h;
  (void)stream;
  Q *q = u;
  for (chunk **p = &q->tx; *p && cap;) {
    chunk *c = *p;
    if (c->id == id && !c->submitted) {
      if (c->size == 0) {
        if (c->kind) {
          *flags |= NGHTTP3_DATA_FLAG_EOF;
        }
        pop(q, p);
        return 0;
      }
      c->submitted = 1;
      v[0] = (nghttp3_vec){c->data, c->size};
      if (c->kind) {
        *flags |= NGHTTP3_DATA_FLAG_EOF;
      }
      return 1;
    }
    p = &c->next;
  }
  return NGHTTP3_ERR_WOULDBLOCK;
}
static int acknowledged(nghttp3_conn *h, int64_t id, uint64_t n, void *u,
                        void *stream) {
  (void)h;
  (void)stream;
  Q *q = u;
  for (chunk **p = &q->tx; *p && n;) {
    chunk *c = *p;
    if (c->id != id) {
      p = &c->next;
      continue;
    }
    size_t left = c->size - c->offset;
    if (n < left) {
      c->offset += (size_t)n;
      break;
    }
    n -= left;
    pop(q, p);
  }
  return 0;
}
static ngtcp2_conn *get_conn(ngtcp2_crypto_conn_ref *r) {
  Q *q = r->user_data;
  return q->transport;
}
static int fill_random(gnutls_rnd_level_t level, uint8_t *p, size_t n) {
  if (!n) {
    return 0;
  }
  if (!p) {
    return -1;
  }
  if (L gnutls_rnd(level, p, n) == 0) {
    return 0;
  }
  if (keel_crypto_random_bytes(p, n) == 0) {
    return 0;
  }
  memset(p, 0, n);
  return -1;
}
static void random_bytes(uint8_t *p, size_t n, const ngtcp2_rand_ctx *ctx) {
  Q *q = ctx ? (Q *)ctx->native_handle : NULL;
  if (fill_random(GNUTLS_RND_NONCE, p, n) != 0 && q) {
    q->failed = 1;
  }
}
static int new_id(ngtcp2_conn *t, ngtcp2_cid *cid, uint8_t *token, size_t n,
                  void *u) {
  (void)t;
  Q *q = u;
  cid->datalen = n;
  if (fill_random(GNUTLS_RND_RANDOM, cid->data, n) ||
      fill_random(GNUTLS_RND_RANDOM, token, NGTCP2_STATELESS_RESET_TOKENLEN)) {
    if (q) {
      q->failed = 1;
    }
    return NGTCP2_ERR_CALLBACK_FAILURE;
  }
  return 0;
}
static int handshake(ngtcp2_conn *t, void *u) {
  Q *q = u;
  int64_t ctrl, enc, dec;
  if (L ngtcp2_conn_open_uni_stream(t, &ctrl, NULL) ||
      L ngtcp2_conn_open_uni_stream(t, &enc, NULL) ||
      L ngtcp2_conn_open_uni_stream(t, &dec, NULL) ||
      L nghttp3_conn_bind_control_stream(q->http, ctrl) ||
      L nghttp3_conn_bind_qpack_streams(q->http, enc, dec)) {
    return NGTCP2_ERR_CALLBACK_FAILURE;
  }
  q->ready = 1;
  return 0;
}
/* The caller routes datagrams. Stable private address labels identify the
 * single path required by the transport without opening a socket. */
static int start(Q *q, const ngtcp2_pkt_hd *initial) {
  q->local.sin_family = q->remote.sin_family = AF_INET;
  q->local.sin_port = 1;
  q->remote.sin_port = 2;
  q->path.local.addr = (ngtcp2_sockaddr *)&q->local;
  q->path.local.addrlen = sizeof q->local;
  q->path.remote.addr = (ngtcp2_sockaddr *)&q->remote;
  q->path.remote.addrlen = sizeof q->remote;
  ngtcp2_callbacks cb = {
      .client_initial = L ngtcp2_crypto_client_initial_cb,
      .recv_client_initial = L ngtcp2_crypto_recv_client_initial_cb,
      .recv_crypto_data = L ngtcp2_crypto_recv_crypto_data_cb,
      .encrypt = L ngtcp2_crypto_encrypt_cb,
      .decrypt = L ngtcp2_crypto_decrypt_cb,
      .hp_mask = L ngtcp2_crypto_hp_mask_cb,
      .recv_retry = L ngtcp2_crypto_recv_retry_cb,
      .update_key = L ngtcp2_crypto_update_key_cb,
      .delete_crypto_aead_ctx = L ngtcp2_crypto_delete_crypto_aead_ctx_cb,
      .delete_crypto_cipher_ctx = L ngtcp2_crypto_delete_crypto_cipher_ctx_cb,
      .get_path_challenge_data = L ngtcp2_crypto_get_path_challenge_data_cb,
      .version_negotiation = L ngtcp2_crypto_version_negotiation_cb,
      .rand = random_bytes,
      .get_new_connection_id = new_id,
      .handshake_completed = handshake,
      .recv_stream_data = receive,
      .acked_stream_data_offset = ack,
      .stream_close = stream_closed,
      .extend_max_stream_data = unblock};
  ngtcp2_settings settings;
  L ngtcp2_settings_default(&settings);
  settings.initial_ts = q->now;
  settings.max_tx_udp_payload_size = 1200;
  settings.no_pmtud = 1;
  settings.rand_ctx.native_handle = q;
  ngtcp2_transport_params params;
  L ngtcp2_transport_params_default(&params);
  params.initial_max_stream_data_bidi_local =
      params.initial_max_stream_data_bidi_remote =
          params.initial_max_stream_data_uni = 262144;
  params.initial_max_data = 1048576;
  params.initial_max_streams_uni = 3;
  params.initial_max_streams_bidi = q->server ? 100 : 0;
  params.max_idle_timeout = 30 * NGTCP2_SECONDS;
  params.disable_active_migration = 1;
  ngtcp2_cid src = {.datalen = 16}, dst = {.datalen = 16};
  if (fill_random(GNUTLS_RND_RANDOM, src.data, 16)) {
    return -1;
  }
  if (initial) {
    params.original_dcid = initial->dcid;
    params.original_dcid_present = 1;
    if (L ngtcp2_conn_server_new(&q->transport, &initial->scid, &src, &q->path,
                                 NGTCP2_PROTO_VER_V1, &cb, &settings, &params,
                                 NULL, q) ||
        q->failed) {
      return -1;
    }
  } else if (fill_random(GNUTLS_RND_RANDOM, dst.data, 16) ||
             L ngtcp2_conn_client_new(&q->transport, &dst, &src, &q->path,
                                      NGTCP2_PROTO_VER_V1, &cb, &settings,
                                      &params, NULL, q) ||
             q->failed) {
    return -1;
  }
  L ngtcp2_conn_set_tls_native_handle(q->transport, q->tls);
  return 0;
}
static int setup(Q *q, const uint8_t *a, size_t n, const uint8_t *b, size_t m) {
  gnutls_datum_t first = {(uint8_t *)a, (unsigned)n},
                 second = {(uint8_t *)b, (unsigned)m},
                 alpn = {(uint8_t *)"h3", 2};
  if (L gnutls_certificate_allocate_credentials(&q->cred) ||
      L gnutls_init(&q->tls, q->server ? GNUTLS_SERVER : GNUTLS_CLIENT)) {
    return -1;
  }
  if (q->server) {
    if (L gnutls_certificate_set_x509_key_mem(q->cred, &first, &second,
                                              GNUTLS_X509_FMT_PEM) < 0 ||
        L ngtcp2_crypto_gnutls_configure_server_session(q->tls)) {
      return -1;
    }
  } else {
    if (L gnutls_certificate_set_x509_trust_mem(q->cred, &second,
                                                GNUTLS_X509_FMT_PEM) <= 0 ||
        L ngtcp2_crypto_gnutls_configure_client_session(q->tls) ||
        memchr(a, 0, n)) {
      return -1;
    }
    memcpy(q->host, a, n);
    q->host[n] = '\0';
    if (L gnutls_server_name_set(q->tls, GNUTLS_NAME_DNS, a, n)) {
      return -1;
    }
    L gnutls_session_set_verify_cert(q->tls, q->host, 0);
  }
  q->ref.get_conn = get_conn;
  q->ref.user_data = q;
  L gnutls_session_set_ptr(q->tls, &q->ref);
  if (L gnutls_priority_set_direct(
          q->tls, "NORMAL:-VERS-ALL:+VERS-TLS1.3:%DISABLE_TLS13_COMPAT_MODE",
          NULL) ||
      L gnutls_credentials_set(q->tls, GNUTLS_CRD_CERTIFICATE, q->cred) ||
      L gnutls_alpn_set_protocols(q->tls, &alpn, 1, GNUTLS_ALPN_MANDATORY)) {
    return -1;
  }
  nghttp3_callbacks cb = {.acked_stream_data = acknowledged,
                          .recv_data = data,
                          .deferred_consume = deferred_consume,
                          .recv_header = header,
                          .end_stream = end,
                          .recv_trailer = header};
  nghttp3_settings settings;
  L nghttp3_settings_default(&settings);
  settings.max_field_section_size = 65536;
  if (q->server) {
    if (L nghttp3_conn_server_new(&q->http, &cb, &settings, NULL, q)) {
      return -1;
    }
    L nghttp3_conn_set_max_client_streams_bidi(q->http, 100);
    return 0;
  }
  return L nghttp3_conn_client_new(&q->http, &cb, &settings, NULL, q);
}
static int tick(Q *q, int64_t now) {
  if (q->failed || now < q->now) {
    return -1;
  }
  q->now = now;
  return 0;
}
static int fail(Q *q) {
  q->failed = 1;
  return KEEL_QUIC_INVALID;
}
#else
static int available(void) { return 0; }
#endif
const char *keel_rt_quic_backend_name(void) {
  return available() ? "ngtcp2+nghttp3" : "none";
}
void keel_rt_quic_destroy(Q *q) {
#ifdef NATIVE_QUIC
  if (!q) {
    return;
  }
  if (q->transport) {
    L ngtcp2_conn_del(q->transport);
  }
  if (q->http) {
    L nghttp3_conn_del(q->http);
  }
  if (q->tls) {
    L gnutls_deinit(q->tls);
  }
  if (q->cred) {
    L gnutls_certificate_free_credentials(q->cred);
  }
  while (q->rx) {
    pop(q, &q->rx);
  }
  while (q->tx) {
    pop(q, &q->tx);
  }
  free(q);
#else
  (void)q;
#endif
}
static Q *create(int server, const uint8_t *a, size_t n, const uint8_t *b,
                 size_t m, int32_t *err) {
  int32_t ignored;
  if (!err) {
    err = &ignored;
  }
  *err = KEEL_QUIC_INVALID;
  if (!a || !n || !b || !m || n > (server ? 4194304u : 253u) || m > 4194304) {
    return NULL;
  }
  *err = KEEL_QUIC_UNAVAILABLE;
#ifdef NATIVE_QUIC
  if (available()) {
    Q *q = calloc(1, sizeof *q);
    if (!q) {
      *err = KEEL_QUIC_SYSTEM;
      return NULL;
    }
    q->server = server;
    if (setup(q, a, n, b, m)) {
      keel_rt_quic_destroy(q);
      *err = KEEL_QUIC_INVALID;
      return NULL;
    }
    *err = 0;
    return q;
  }
#endif
  return NULL;
}
Q *keel_rt_quic_client_new(const uint8_t *a, size_t n, const uint8_t *b,
                           size_t m, int32_t *e) {
  return create(0, a, n, b, m, e);
}
Q *keel_rt_quic_server_new(const uint8_t *a, size_t n, const uint8_t *b,
                           size_t m, int32_t *e) {
  return create(1, a, n, b, m, e);
}
int32_t keel_rt_quic_feed_datagram(Q *q, const uint8_t *p, size_t n,
                                   int64_t now) {
  if (!q || !p || !n || n > 65535 || now < 0) {
    return KEEL_QUIC_INVALID;
  }
#ifdef NATIVE_QUIC
  if (tick(q, now) || q->closing) {
    return KEEL_QUIC_INVALID;
  }
  if (!q->transport) {
    ngtcp2_pkt_hd initial;
    if (!q->server || L ngtcp2_accept(&initial, p, n) ||
        initial.version != NGTCP2_PROTO_VER_V1) {
      return KEEL_QUIC_INVALID;
    }
    if (start(q, &initial)) {
      return fail(q);
    }
  }
  if (L ngtcp2_conn_read_pkt(q->transport, &q->path, NULL, p, n, now) ||
      q->failed) {
    return fail(q);
  }
  return 0;
#else
  return KEEL_QUIC_UNAVAILABLE;
#endif
}
int64_t keel_rt_quic_drain_datagram(Q *q, uint8_t *out, size_t cap,
                                    int64_t now) {
  if (!q || !out || cap < 1200 || now < 0) {
    return KEEL_QUIC_INVALID;
  }
#ifdef NATIVE_QUIC
  if (tick(q, now)) {
    return KEEL_QUIC_INVALID;
  }
  if (!q->transport) {
    if (q->server) {
      return 0;
    }
    if (start(q, NULL)) {
      memset(out, 0, 1200);
      return fail(q);
    }
  }
  if (q->closing) {
    if (q->closing == 2) {
      return 0;
    }
    ngtcp2_ccerr e;
    L ngtcp2_ccerr_default(&e);
    L ngtcp2_ccerr_set_application_error(&e, q->code, NULL, 0);
    ngtcp2_ssize n = L ngtcp2_conn_write_connection_close(
        q->transport, NULL, NULL, out, 1200, &e, now);
    if (n < 0 || q->failed) {
      memset(out, 0, 1200);
      return fail(q);
    }
    if (n) {
      q->closing = 2;
    }
    return n;
  }
  int64_t id = -1;
  int fin = 0;
  nghttp3_vec hv[8];
  ngtcp2_vec tv[8];
  nghttp3_ssize count =
      q->ready ? L nghttp3_conn_writev_stream(q->http, &id, &fin, hv, 8) : 0;
  if (count < 0) {
    return fail(q);
  }
  for (int i = 0; i < count; i++) {
    tv[i] = (ngtcp2_vec){hv[i].base, hv[i].len};
  }
  ngtcp2_ssize sent = -1;
  ngtcp2_ssize n = L ngtcp2_conn_writev_stream(
      q->transport, NULL, NULL, out, 1200, &sent,
      fin ? NGTCP2_WRITE_STREAM_FLAG_FIN : 0, id, tv, count, now);
  if (n == NGTCP2_ERR_STREAM_DATA_BLOCKED && !q->failed) {
    L nghttp3_conn_block_stream(q->http, id);
    n = L ngtcp2_conn_writev_stream(q->transport, NULL, NULL, out, 1200, &sent,
                                    0, -1, NULL, 0, now);
  }
  if (q->failed || n < 0 ||
      (sent >= 0 &&
       L nghttp3_conn_add_write_offset(q->http, id, (size_t)sent))) {
    memset(out, 0, 1200);
    return fail(q);
  }
  if (n > 0) {
    L ngtcp2_conn_update_pkt_tx_time(q->transport, now);
  }
  return n;
#else
  return KEEL_QUIC_UNAVAILABLE;
#endif
}
int64_t keel_rt_quic_next_timeout_ns(Q *q) {
  if (!q) {
    return KEEL_QUIC_INVALID;
  }
#ifdef NATIVE_QUIC
  if (q->failed) {
    return KEEL_QUIC_INVALID;
  }
  uint64_t t =
      q->transport ? L ngtcp2_conn_get_expiry(q->transport) : UINT64_MAX;
  return t > INT64_MAX ? INT64_MAX : (int64_t)t;
#else
  return KEEL_QUIC_UNAVAILABLE;
#endif
}
int32_t keel_rt_quic_handle_expiry(Q *q, int64_t now) {
  if (!q || now < 0) {
    return KEEL_QUIC_INVALID;
  }
#ifdef NATIVE_QUIC
  if (tick(q, now)) {
    return KEEL_QUIC_INVALID;
  }
  if (q->transport &&
      (L ngtcp2_conn_handle_expiry(q->transport, now) || q->failed)) {
    return fail(q);
  }
  return q->failed ? fail(q) : 0;
#else
  return KEEL_QUIC_UNAVAILABLE;
#endif
}
int64_t keel_rt_quic_open_stream(Q *q) {
  if (!q) {
    return KEEL_QUIC_INVALID;
  }
#ifdef NATIVE_QUIC
  if (q->failed || q->closing || q->server) {
    return KEEL_QUIC_INVALID;
  }
  int64_t id;
  if (!q->ready) {
    return KEEL_QUIC_AGAIN;
  }
  if (L ngtcp2_conn_open_bidi_stream(q->transport, &id, NULL)) {
    return q->failed ? fail(q) : KEEL_QUIC_AGAIN;
  }
  if (q->failed || !request(q, id, 1))
    return fail(q);
  return id;
#else
  return KEEL_QUIC_UNAVAILABLE;
#endif
}
int32_t keel_rt_quic_submit_headers(Q *q, int64_t id, const uint8_t *p,
                                    size_t n, int32_t fin) {
  if (!q || id < 0 || (id & 3) || id >> 62 || !p || !n || n > 65536 ||
      (fin != 0 && fin != 1)) {
    return KEEL_QUIC_INVALID;
  }
#ifdef NATIVE_QUIC
  if (!q->ready || q->failed || q->closing) {
    return KEEL_QUIC_INVALID;
  }
  Request *r = request(q, id, 0);
  if (!r || r->state != OPEN)
    return KEEL_QUIC_INVALID;
  nghttp3_nv fields[128];
  size_t count = 0;
  const uint8_t *stop = p + n;
  while (p < stop) {
    const uint8_t *k = memchr(p, 0, (size_t)(stop - p));
    if (!k || k == p || k + 1 >= stop || count == 128) {
      return KEEL_QUIC_INVALID;
    }
    const uint8_t *v = memchr(k + 1, 0, (size_t)(stop - (k + 1)));
    if (!v) {
      return KEEL_QUIC_INVALID;
    }
    fields[count++] = (nghttp3_nv){(uint8_t *)p, (uint8_t *)(k + 1),
                                   (size_t)(k - p), (size_t)(v - (k + 1)), 0};
    p = v + 1;
  }
  nghttp3_data_reader reader = {provide};
  int rc = q->server
               ? L nghttp3_conn_submit_response(q->http, id, fields, count,
                                                fin ? NULL : &reader)
               : L nghttp3_conn_submit_request(q->http, id, fields, count,
                                               fin ? NULL : &reader, NULL);
  if (!rc)
    r->state = fin ? FINISHED : BODY;
  return rc ? KEEL_QUIC_INVALID : 0;
#else
  return KEEL_QUIC_UNAVAILABLE;
#endif
}
int64_t keel_rt_quic_write_stream(Q *q, int64_t id, const uint8_t *p, size_t n,
                                  int32_t fin) {
  if (!q || id < 0 || (id & 3) || id >> 62 || (!p && n) || (!n && !fin) ||
      (fin != 0 && fin != 1)) {
    return KEEL_QUIC_INVALID;
  }
#ifdef NATIVE_QUIC
  Request *r = request(q, id, 0);
  if (!r || r->state != BODY || q->failed || q->closing) {
    return KEEL_QUIC_INVALID;
  }
  chunk *c = append(q, &q->tx, id, fin, n);
  if (!c) {
    return KEEL_QUIC_LIMIT;
  }
  if (n) {
    memcpy(c->data, p, n);
  }
  if (L nghttp3_conn_resume_stream(q->http, id)) {
    unlink_tx(q, c);
    return KEEL_QUIC_INVALID;
  }
  if (fin)
    r->state = FINISHED;
  return (int64_t)n;
#else
  return KEEL_QUIC_UNAVAILABLE;
#endif
}
int64_t keel_rt_quic_read_stream(Q *q, int64_t *id, int32_t *kind, uint8_t *out,
                                 size_t cap) {
  if (!q || !id || !kind || !out || !cap) {
    return KEEL_QUIC_INVALID;
  }
  *id = 0;
  *kind = 0;
#ifdef NATIVE_QUIC
  if (q->failed) {
    return KEEL_QUIC_INVALID;
  }
  chunk *c = q->rx;
  if (!c) {
    return KEEL_QUIC_AGAIN;
  }
  if (c->size > cap) {
    return KEEL_QUIC_LIMIT;
  }
  *id = c->id;
  *kind = c->kind;
  size_t n = c->size;
  if (n) {
    memcpy(out, c->data, n);
  }
  if (c->kind == KEEL_QUIC_DATA) {
    consume(q, c->id, n);
  }
  pop(q, &q->rx);
  return (int64_t)n;
#else
  return KEEL_QUIC_UNAVAILABLE;
#endif
}
int32_t keel_rt_quic_close_conn(Q *q, int64_t code) {
  if (!q || code < 0 || code >> 62) {
    return KEEL_QUIC_INVALID;
  }
#ifdef NATIVE_QUIC
  if (!q->transport || q->failed || q->closing) {
    return KEEL_QUIC_INVALID;
  }
  q->closing = 1;
  q->code = code;
  return 0;
#else
  return KEEL_QUIC_UNAVAILABLE;
#endif
}
