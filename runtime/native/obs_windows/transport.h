#ifndef KEEL_OBS_WINDOWS_TRANSPORT_H
#define KEEL_OBS_WINDOWS_TRANSPORT_H

#include "keel/runtime/rt_obs_stub.h"

#ifdef __cplusplus
extern "C" {
#endif

typedef struct {
    const char *cert_file; /* PEM certificate chain and unencrypted private key. */
    const char *key_file;
    const char *ca_file;   /* Explicit client CA; system roots are not used. */
    const char *peer_cn;   /* Required, exact authenticated client common name. */
    uint16_t port;         /* IPv4 loopback only; zero chooses an ephemeral port. */
    uint32_t timeout_ms;   /* Total accepted-connection I/O budget: 1..60000 ms. */
} keel_obs_windows_tls_config_t;

/* Windows implementation, built into keel_rt_obs_stub. Returns the bound port
 * (1..65535), or -1 without retaining resources. Config strings are borrowed
 * only for this call. OpenSSL 3 DLLs must be beside the executable or in a
 * trusted system/installation directory, as for the shared mTLS client.
 * Serve using keel_obs_serve_once; it returns 0 only after the reply and both
 * TLS close_notify phases complete, or -1 on idle/error/timeout. Serialize all calls
 * with the stub's other control operations. The POSIX pathname API remains
 * unsupported on Windows: credentials must be supplied explicitly here. */
int keel_obs_windows_listen(keel_obs_stub_t *stub, const keel_obs_windows_tls_config_t *config);

/* Idempotent. Stops the listener and releases its context and Winsock reference.
 * Call after serve_once returns; the per-connection budget bounds shutdown
 * latency. May listen again afterward. Destroy also stops the listener. */
void keel_obs_windows_stop(keel_obs_stub_t *stub);

#ifdef __cplusplus
}
#endif
#endif
