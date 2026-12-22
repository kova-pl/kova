"""Verify QUIC native random provider fallback and failure propagation (R16-03)."""

import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
QUIC_PKG_DEPS = [
    "libngtcp2 >= 1.16",
    "libnghttp3 >= 1.10",
    "libngtcp2_crypto_gnutls >= 1.16",
    "gnutls >= 3.7.2",
]

# Same test-only ECDSA trust chain as tests/http/m27_h2_quic_sansio_test.kova.
TEST_CA_PEM = (
    "-----BEGIN CERTIFICATE-----\n"
    "MIIBfTCCASKgAwIBAgIUJyNkvVgW76sAOr0GKYRLYWHbH/AwCgYIKoZIzj0EAwIw\n"
    "GzEZMBcGA1UEAwwQS2VlbCBNMjcgVGVzdCBDQTAgFw0yNjEyMTgwMTM1MzZaGA8y\n"
    "MTI2MTEyNDAxMzUzNlowGzEZMBcGA1UEAwwQS2VlbCBNMjcgVGVzdCBDQTBZMBMG\n"
    "ByqGSM49AgEGCCqGSM49AwEHA0IABASkbNeJX0gaZDsWMZpQu3cRBbQWKRY7BpA6\n"
    "TEt3nP10s5Nmd/h54I6BJm5UM6hXLN/m0AtXbqJEMeNm730QpJGjQjBAMB0GA1Ud\n"
    "DgQWBBRtOwEylR6Gh8yiVAd5Srt0tzIpAzAPBgNVHRMBAf8EBTADAQH/MA4GA1Ud\n"
    "DwEB/wQEAwIBBjAKBggqhkjOPQQDAgNJADBGAiEAkjd80FvEPcAyfabJ/CXX2+Ka\n"
    "/qYGjnqPGX7tIoBCVpICIQCKVbos0/Z2cG5uJtpl3qHazDh49toV+l5FrEwBYpOH\n"
    "yg==\n"
    "-----END CERTIFICATE-----\n"
)

TEST_SERVER_CERT_PEM = (
    "-----BEGIN CERTIFICATE-----\n"
    "MIIBkDCCATagAwIBAgIUDV58U5G+5ihFuF4fL9Y+MKutAO0wCgYIKoZIzj0EAwIw\n"
    "GzEZMBcGA1UEAwwQS2VlbCBNMjcgVGVzdCBDQTAgFw0yNjEyMTgwMTM1MzZaGA8y\n"
    "MTI2MTEyNDAxMzUzNlowFjEUMBIGA1UEAwwLc2Fuc2lvLnRlc3QwWTATBgcqhkjO\n"
    "PQIBBggqhkjOPQMBBwNCAAS7Awo4BOfmczxijxKKeDyVsViZJkTun87WZwH7sge6\n"
    "P7CBQJ386AXaHkaCaji0iOaqDM3Yp82Kf/anqiF0zLzio1swWTAJBgNVHRMEAjAA\n"
    "MA4GA1UdDwEB/wQEAwIHgDATBgNVHSUEDDAKBggrBgEFBQcDATAnBgNVHREEIDAe\n"
    "ggtzYW5zaW8udGVzdIIJbG9jYWxob3N0hwR/AAABMAoGCCqGSM49BAMCA0gAMEUC\n"
    "IBNDO5ZcB4jeY6TGeOUdo0kiRB3ttx3f/e7cDDiwqMUCAiEAjD9eilIcVR37nUC/\n"
    "uFRr4qpXemcYgxM1uTQs5bXtswE=\n"
    "-----END CERTIFICATE-----\n"
)

TEST_SERVER_KEY_PEM = (
    "-----BEGIN EC PRIVATE KEY-----\n"
    "MHcCAQEEIMnc+R2EmmkS2U2x8NxLlYmftlAKoNz1BC2iLl6ycqWuoAoGCCqGSM49\n"
    "AwEHoUQDQgAEuwMKOATn5nM8Yo8Sing8lbFYmSZE7p/O1mcB+7IHuj+wgUCd/OgF\n"
    "2h5Ggmo4tIjmqgzN2KfNin/2p6ohdMy84g==\n"
    "-----END EC PRIVATE KEY-----\n"
)


def _c_compiler() -> str:
    for candidate in (
        os.environ.get("CC"),
        shutil.which("cc"),
        shutil.which("clang"),
        shutil.which("gcc"),
    ):
        if candidate:
            return candidate
    raise RuntimeError("No C compiler found")


def _c_string_literal(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{escaped}"'


NON_NATIVE_HARNESS = r"""
#include "rt_quic_sansio.h"
#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

int main(void) {
  assert(strcmp(keel_rt_quic_backend_name(), "none") == 0);
  int32_t err = 0;
  const uint8_t host[] = "sansio.test";
  const uint8_t pem[] = "pem";
  assert(keel_rt_quic_client_new(host, sizeof(host) - 1, pem, sizeof(pem) - 1, &err) == NULL);
  assert(err == KEEL_QUIC_UNAVAILABLE);
  err = 0;
  assert(keel_rt_quic_server_new(pem, sizeof(pem) - 1, pem, sizeof(pem) - 1, &err) == NULL);
  assert(err == KEEL_QUIC_UNAVAILABLE);

  keel_quic_conn_t *dummy = (keel_quic_conn_t *)(uintptr_t)0x1000;
  uint8_t buf[1200] = {0};
  int64_t sid = 0;
  int32_t kind = 0;
  assert(keel_rt_quic_feed_datagram(dummy, buf, 16, 1) == KEEL_QUIC_UNAVAILABLE);
  assert(keel_rt_quic_drain_datagram(dummy, buf, sizeof(buf), 1) == KEEL_QUIC_UNAVAILABLE);
  assert(keel_rt_quic_next_timeout_ns(dummy) == KEEL_QUIC_UNAVAILABLE);
  assert(keel_rt_quic_handle_expiry(dummy, 1) == KEEL_QUIC_UNAVAILABLE);
  assert(keel_rt_quic_open_stream(dummy) == KEEL_QUIC_UNAVAILABLE);
  assert(keel_rt_quic_submit_headers(dummy, 0, pem, 1, 1) == KEEL_QUIC_UNAVAILABLE);
  assert(keel_rt_quic_write_stream(dummy, 0, pem, 1, 1) == KEEL_QUIC_UNAVAILABLE);
  assert(keel_rt_quic_read_stream(dummy, &sid, &kind, buf, sizeof(buf)) == KEEL_QUIC_UNAVAILABLE);
  assert(keel_rt_quic_close_conn(dummy, 0) == KEEL_QUIC_UNAVAILABLE);
  puts("NON_NATIVE_UNAVAILABLE_OK");
  return 0;
}
"""


def _native_stub_harness() -> str:
    return (
        """
#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif
#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE
#endif

#include "rt_crypto_provider.h"
#include "rt_quic_sansio.h"
#include <assert.h>
#include <dlfcn.h>
#include <gnutls/crypto.h>
#include <gnutls/gnutls.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static const char *kCaPem = """
        + _c_string_literal(TEST_CA_PEM)
        + """;
static const char *kCertPem = """
        + _c_string_literal(TEST_SERVER_CERT_PEM)
        + """;
static const char *kKeyPem = """
        + _c_string_literal(TEST_SERVER_KEY_PEM)
        + """;

typedef int (*gnutls_rnd_fn)(gnutls_rnd_level_t, void *, size_t);

enum {
  OS_RAND_OK = 0,
  OS_RAND_ALL_ZERO_OK = 1,
  OS_RAND_FAIL_NONZERO = 2,
};

static int g_fail_gnutls_nonce = 0;
static int g_fail_gnutls_random = 0;
static int g_fail_gnutls_random_quota = 0;
static int g_os_rand_mode = OS_RAND_OK;
static int g_gnutls_nonce_calls = 0;
static int g_gnutls_random_calls = 0;
static int g_os_rand_calls = 0;

static void reset_controls(void) {
  g_fail_gnutls_nonce = 0;
  g_fail_gnutls_random = 0;
  g_fail_gnutls_random_quota = 0;
  g_os_rand_mode = OS_RAND_OK;
  g_gnutls_nonce_calls = 0;
  g_gnutls_random_calls = 0;
  g_os_rand_calls = 0;
}

static gnutls_rnd_fn real_gnutls_rnd(void) {
  static gnutls_rnd_fn fn = NULL;
  if (!fn) {
    void *sym = dlsym(RTLD_NEXT, "gnutls_rnd");
    assert(sym != NULL);
    memcpy(&fn, &sym, sizeof fn);
  }
  return fn;
}

int gnutls_rnd(gnutls_rnd_level_t level, void *data, size_t len) {
  if (level == GNUTLS_RND_NONCE) {
    g_gnutls_nonce_calls++;
    if (g_fail_gnutls_nonce) {
      if (data && len) {
        memset(data, 0x5A, len);
      }
      return GNUTLS_E_RANDOM_FAILED;
    }
  } else if (level == GNUTLS_RND_RANDOM) {
    g_gnutls_random_calls++;
    if (g_fail_gnutls_random) {
      if (data && len) {
        memset(data, 0x5B, len);
      }
      return GNUTLS_E_RANDOM_FAILED;
    }
    if (g_fail_gnutls_random_quota > 0) {
      g_fail_gnutls_random_quota--;
      if (data && len) {
        memset(data, 0x5C, len);
      }
      return GNUTLS_E_RANDOM_FAILED;
    }
  }
  return real_gnutls_rnd()(level, data, len);
}

int32_t keel_crypto_random_bytes(uint8_t *out, size_t len) {
  g_os_rand_calls++;
  if (!out && len) {
    return KEEL_PROVIDER_INVALID;
  }
  if (!len) {
    return 0;
  }
  if (g_os_rand_mode == OS_RAND_ALL_ZERO_OK) {
    memset(out, 0, len);
    return 0;
  }
  if (g_os_rand_mode == OS_RAND_FAIL_NONZERO) {
    memset(out, 0xA5, len);
    return KEEL_PROVIDER_SYSTEM;
  }
  return real_gnutls_rnd()(GNUTLS_RND_RANDOM, out, len) == 0
             ? 0
             : KEEL_PROVIDER_SYSTEM;
}

static keel_quic_conn_t *make_client(void) {
  int32_t err = -99;
  keel_quic_conn_t *c = keel_rt_quic_client_new(
      (const uint8_t *)"sansio.test", 11, (const uint8_t *)kCaPem,
      strlen(kCaPem), &err);
  assert(c != NULL && err == 0);
  return c;
}

static keel_quic_conn_t *make_server(void) {
  int32_t err = -99;
  keel_quic_conn_t *s = keel_rt_quic_server_new(
      (const uint8_t *)kCertPem, strlen(kCertPem), (const uint8_t *)kKeyPem,
      strlen(kKeyPem), &err);
  assert(s != NULL && err == 0);
  return s;
}

static int transfer_one(keel_quic_conn_t *from, keel_quic_conn_t *to,
                        int64_t now) {
  int64_t deadline = keel_rt_quic_next_timeout_ns(from);
  if (deadline < 0) {
    return (int)deadline;
  }
  if (deadline <= now) {
    int32_t rc = keel_rt_quic_handle_expiry(from, now);
    if (rc < 0) {
      return rc;
    }
  }
  uint8_t pkt[1200];
  int64_t n = keel_rt_quic_drain_datagram(from, pkt, sizeof(pkt), now);
  if (n < 0) {
    return (int)n;
  }
  if (n > 0) {
    return keel_rt_quic_feed_datagram(to, pkt, (size_t)n, now);
  }
  return 0;
}

static void run_full_h3_exchange(void) {
  keel_quic_conn_t *client = make_client();
  keel_quic_conn_t *server = make_server();

  static const uint8_t req_hdrs[] =
      ":method\\0" "POST\\0" ":scheme\\0" "https\\0"
      ":authority\\0" "sansio.test\\0" ":path\\0" "/\\0";
  static const uint8_t resp_hdrs[] = ":status\\0" "200\\0";

  int sent = 0;
  int received = 0;
  int done = 0;
  for (int64_t now = 1000000; now < 1000000000 && !done; now += 1000000) {
    assert(transfer_one(client, server, now) == 0);
    assert(transfer_one(server, client, now) == 0);
    if (!sent) {
      int64_t id = keel_rt_quic_open_stream(client);
      if (id >= 0) {
        assert(keel_rt_quic_submit_headers(client, id, req_hdrs,
                                           sizeof(req_hdrs) - 1, 0) == 0);
        assert(keel_rt_quic_write_stream(client, id, (const uint8_t *)"abc", 3,
                                         0) == 3);
        assert(keel_rt_quic_write_stream(client, id, (const uint8_t *)"", 0,
                                         1) == 0);
        sent = 1;
      } else {
        assert(id == KEEL_QUIC_AGAIN);
      }
    }
    int64_t sid = 0;
    int32_t kind = 0;
    uint8_t buf[256];
    int64_t rn = keel_rt_quic_read_stream(server, &sid, &kind, buf, sizeof(buf));
    if (rn >= 0) {
      if (kind == KEEL_QUIC_DATA) {
        assert(rn == 3 && memcmp(buf, "abc", 3) == 0);
        received = 1;
      } else if (kind == KEEL_QUIC_FIN) {
        assert(keel_rt_quic_submit_headers(server, sid, resp_hdrs,
                                           sizeof(resp_hdrs) - 1, 1) == 0);
      }
    } else {
      assert(rn == KEEL_QUIC_AGAIN);
    }
    rn = keel_rt_quic_read_stream(client, &sid, &kind, buf, sizeof(buf));
    if (rn >= 0) {
      if (kind == KEEL_QUIC_FIN) {
        assert(received && sid == 0);
        done = 1;
      }
    } else {
      assert(rn == KEEL_QUIC_AGAIN);
    }
  }
  assert(done);
  keel_rt_quic_destroy(client);
  keel_rt_quic_destroy(server);
}

static void assert_conn_poisoned(keel_quic_conn_t *q, int64_t now) {
  uint8_t buf[1200];
  memset(buf, 0xCC, sizeof(buf));
  assert(keel_rt_quic_drain_datagram(q, buf, sizeof(buf), now) ==
         KEEL_QUIC_INVALID);
  assert(keel_rt_quic_feed_datagram(q, buf, 16, now) == KEEL_QUIC_INVALID);
  assert(keel_rt_quic_next_timeout_ns(q) == KEEL_QUIC_INVALID);
  assert(keel_rt_quic_handle_expiry(q, now) == KEEL_QUIC_INVALID);
  assert(keel_rt_quic_open_stream(q) == KEEL_QUIC_INVALID);
  assert(keel_rt_quic_close_conn(q, 0) == KEEL_QUIC_INVALID);
}

int main(void) {
  assert(gnutls_check_version(NULL) != NULL);
  assert(strcmp(keel_rt_quic_backend_name(), "ngtcp2+nghttp3") == 0);

  /* Case 1: Normal GnuTLS provider succeeds without falling back. */
  reset_controls();
  run_full_h3_exchange();
  assert(g_gnutls_random_calls > 0);
  assert(g_gnutls_nonce_calls > 0);
  assert(g_os_rand_calls == 0);

  /* Case 2: Primary GNUTLS_RND_NONCE failure falls back to OS CSPRNG. */
  reset_controls();
  g_fail_gnutls_nonce = 1;
  g_os_rand_mode = OS_RAND_OK;
  run_full_h3_exchange();
  assert(g_gnutls_nonce_calls > 0);
  assert(g_os_rand_calls > 0);

  /* Case 3: All-zero bytes with status 0 are accepted as valid success. */
  reset_controls();
  g_fail_gnutls_nonce = 1;
  g_os_rand_mode = OS_RAND_ALL_ZERO_OK;
  {
    keel_quic_conn_t *client = make_client();
    uint8_t pkt[1200];
    int64_t n = keel_rt_quic_drain_datagram(client, pkt, sizeof(pkt), 1000000);
    assert(n > 0);
    assert(g_gnutls_nonce_calls > 0);
    assert(g_os_rand_calls > 0);
    keel_rt_quic_destroy(client);
  }

  /* Case 4: Dual failure in .rand (void callback) even with non-zero sentinel
   * bytes must fail the drain, wipe output, and poison the connection. */
  reset_controls();
  g_fail_gnutls_nonce = 1;
  g_os_rand_mode = OS_RAND_FAIL_NONZERO;
  {
    keel_quic_conn_t *client = make_client();
    uint8_t pkt[1200];
    memset(pkt, 0xEE, sizeof(pkt));
    int64_t n = keel_rt_quic_drain_datagram(client, pkt, sizeof(pkt), 1000000);
    assert(n == KEEL_QUIC_INVALID);
    assert(g_gnutls_nonce_calls > 0);
    assert(g_os_rand_calls > 0);
    for (size_t i = 0; i < sizeof(pkt); i++) {
      assert(pkt[i] == 0);
    }
    assert_conn_poisoned(client, 2000000);
    keel_rt_quic_destroy(client);
  }

  /* Case 5: Dual failure during feed_datagram on server propagates failure. */
  reset_controls();
  {
    keel_quic_conn_t *client = make_client();
    keel_quic_conn_t *server = make_server();
    uint8_t pkt[1200];
    int64_t n = keel_rt_quic_drain_datagram(client, pkt, sizeof(pkt), 1000000);
    assert(n > 0);

    g_fail_gnutls_nonce = 1;
    g_os_rand_mode = OS_RAND_FAIL_NONZERO;
    int32_t rc = keel_rt_quic_feed_datagram(server, pkt, (size_t)n, 1000000);
    if (rc == 0) {
      int64_t sn = keel_rt_quic_drain_datagram(server, pkt, sizeof(pkt), 1000000);
      assert(sn == KEEL_QUIC_INVALID);
    } else {
      assert(rc == KEEL_QUIC_INVALID);
    }
    assert(g_gnutls_nonce_calls > 0);
    assert(g_os_rand_calls > 0);
    assert_conn_poisoned(server, 2000000);
    keel_rt_quic_destroy(client);
    keel_rt_quic_destroy(server);
  }

  /* Case 6a: CID generation (GNUTLS_RND_RANDOM) falls back on primary failure. */
  reset_controls();
  g_fail_gnutls_random_quota = 2;
  g_os_rand_mode = OS_RAND_OK;
  {
    keel_quic_conn_t *client = make_client();
    uint8_t pkt[1200];
    int64_t n = keel_rt_quic_drain_datagram(client, pkt, sizeof(pkt), 1000000);
    assert(n > 0);
    assert(g_os_rand_calls >= 2);
    keel_rt_quic_destroy(client);
  }

  /* Case 6b: CID generation dual failure fails cleanly and poisons conn. */
  reset_controls();
  g_fail_gnutls_random = 1;
  g_os_rand_mode = OS_RAND_FAIL_NONZERO;
  {
    keel_quic_conn_t *client = make_client();
    uint8_t pkt[1200];
    int64_t n = keel_rt_quic_drain_datagram(client, pkt, sizeof(pkt), 1000000);
    assert(n == KEEL_QUIC_INVALID);
    assert(g_os_rand_calls > 0);
    assert_conn_poisoned(client, 2000000);
    keel_rt_quic_destroy(client);
  }

  puts("NATIVE_QUIC_RANDOM_STUB_OK");
  return 0;
}
"""
    )


def _native_real_os_crypto_harness() -> str:
    return (
        """
#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif
#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE
#endif

#include "rt_quic_sansio.h"
#include <assert.h>
#include <dlfcn.h>
#include <gnutls/crypto.h>
#include <gnutls/gnutls.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static const char *kCaPem = """
        + _c_string_literal(TEST_CA_PEM)
        + """;

typedef int (*gnutls_rnd_fn)(gnutls_rnd_level_t, void *, size_t);

int gnutls_rnd(gnutls_rnd_level_t level, void *data, size_t len) {
  static gnutls_rnd_fn real_fn = NULL;
  if (!real_fn) {
    void *sym = dlsym(RTLD_NEXT, "gnutls_rnd");
    assert(sym != NULL);
    memcpy(&real_fn, &sym, sizeof real_fn);
  }
  if (level == GNUTLS_RND_NONCE) {
    return GNUTLS_E_RANDOM_FAILED;
  }
  return real_fn(level, data, len);
}

int main(void) {
  assert(gnutls_check_version(NULL) != NULL);
  assert(strcmp(keel_rt_quic_backend_name(), "ngtcp2+nghttp3") == 0);
  const char *expect_fail = getenv("KEEL_CSPRNG_FAIL_TEST");
#if defined(KEEL_CSPRNG_FAULT_INJECTION) && KEEL_CSPRNG_FAULT_INJECTION
  int should_fail = expect_fail && strcmp(expect_fail, "1") == 0;
#else
  (void)expect_fail;
  int should_fail = 0;
#endif

  int32_t err = -99;
  keel_quic_conn_t *client = keel_rt_quic_client_new(
      (const uint8_t *)"sansio.test", 11, (const uint8_t *)kCaPem,
      strlen(kCaPem), &err);
  assert(client != NULL && err == 0);

  uint8_t pkt[1200];
  memset(pkt, 0xEE, sizeof(pkt));
  int64_t n = keel_rt_quic_drain_datagram(client, pkt, sizeof(pkt), 1000000);
  if (should_fail) {
    assert(n == KEEL_QUIC_INVALID);
    assert(keel_rt_quic_drain_datagram(client, pkt, sizeof(pkt), 2000000) ==
           KEEL_QUIC_INVALID);
    puts("REAL_OS_CRYPTO_FAIL_OK");
  } else {
    assert(n > 0);
    puts("REAL_OS_CRYPTO_FALLBACK_OK");
  }
  keel_rt_quic_destroy(client);
  return 0;
}
"""
    )


class QuicRandomFailureTests(unittest.TestCase):
    def test_non_native_unavailable_path(self):
        cc = _c_compiler()
        with tempfile.TemporaryDirectory() as directory:
            harness = Path(directory) / "non_native.c"
            binary = Path(directory) / "non_native_bin"
            harness.write_text(NON_NATIVE_HARNESS, encoding="utf-8")
            subprocess.run(
                [
                    cc,
                    "-std=c11",
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    f"-I{ROOT / 'runtime/native'}",
                    str(ROOT / "runtime/native/rt_quic_sansio.c"),
                    str(harness),
                    "-o",
                    str(binary),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            run = subprocess.run(
                [str(binary)],
                check=True,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertIn("NON_NATIVE_UNAVAILABLE_OK", run.stdout)

    def test_native_quic_random_provider_paths(self):
        pkg_config = shutil.which("pkg-config")
        if not pkg_config:
            self.fail(
                "pkg-config is required to verify native QUIC backend "
                "(libngtcp2 >= 1.16, libnghttp3 >= 1.10, "
                "libngtcp2_crypto_gnutls >= 1.16, gnutls >= 3.7.2); "
                "refusing to report pass without native backend."
            )
        probe = subprocess.run(
            [pkg_config, "--exists", *QUIC_PKG_DEPS],
            capture_output=True,
            text=True,
        )
        if probe.returncode != 0:
            self.fail(
                "Native QUIC backend libraries are unavailable "
                f"({', '.join(QUIC_PKG_DEPS)}); refusing to report pass "
                "without native backend."
            )

        cflags = shlex.split(
            subprocess.check_output(
                [pkg_config, "--cflags", *QUIC_PKG_DEPS], text=True
            )
        )
        libs = shlex.split(
            subprocess.check_output(
                [pkg_config, "--libs", *QUIC_PKG_DEPS], text=True
            )
        )
        cc = _c_compiler()
        extra_link = ["-Wl,-dead_strip", "-lpthread"]
        if sys.platform != "darwin":
            extra_link = ["-Wl,--no-as-needed", "-ldl", "-lpthread"]

        with tempfile.TemporaryDirectory() as directory:
            stub_src = Path(directory) / "native_stub.c"
            stub_bin = Path(directory) / "native_stub_bin"
            stub_src.write_text(_native_stub_harness(), encoding="utf-8")
            subprocess.run(
                [
                    cc,
                    "-std=c11",
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    "-DKEEL_HAS_NGTCP2",
                    "-DKEEL_HAS_NGHTTP3",
                    "-DKEEL_HAS_NGTCP2_CRYPTO_GNUTLS",
                    f"-I{ROOT / 'runtime/native'}",
                    *cflags,
                    str(ROOT / "runtime/native/rt_quic_sansio.c"),
                    str(stub_src),
                    *extra_link,
                    *libs,
                    "-o",
                    str(stub_bin),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            stub_run = subprocess.run(
                [str(stub_bin)],
                check=True,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertIn("NATIVE_QUIC_RANDOM_STUB_OK", stub_run.stdout)

            real_src = Path(directory) / "native_real_os.c"
            real_prod_bin = Path(directory) / "native_real_os_prod_bin"
            real_fault_bin = Path(directory) / "native_real_os_fault_bin"
            real_src.write_text(_native_real_os_crypto_harness(), encoding="utf-8")
            real_common_cmd = [
                cc,
                "-std=c11",
                "-Wall",
                "-Wextra",
                "-Werror",
                "-DKEEL_HAS_NGTCP2",
                "-DKEEL_HAS_NGHTTP3",
                "-DKEEL_HAS_NGTCP2_CRYPTO_GNUTLS",
                f"-I{ROOT / 'runtime/abi/include'}",
                f"-I{ROOT / 'runtime/native'}",
                *cflags,
                str(ROOT / "runtime/native/rt_quic_sansio.c"),
                str(ROOT / "runtime/native/rt_os_crypto.c"),
                str(real_src),
                *extra_link,
                *libs,
            ]

            # Normal/production rt_os_crypto.c must ignore KEEL_CSPRNG_FAIL_TEST=1.
            subprocess.run(
                [*real_common_cmd, "-o", str(real_prod_bin)],
                check=True,
                capture_output=True,
                text=True,
            )
            env_fail = os.environ.copy()
            env_fail["KEEL_CSPRNG_FAIL_TEST"] = "1"
            real_prod_run = subprocess.run(
                [str(real_prod_bin)],
                env=env_fail,
                check=True,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertIn("REAL_OS_CRYPTO_FALLBACK_OK", real_prod_run.stdout)

            # Explicit fault-injection test build exercises both fallback and failure.
            subprocess.run(
                [
                    real_common_cmd[0],
                    "-DKEEL_CSPRNG_FAULT_INJECTION=1",
                    *real_common_cmd[1:],
                    "-o",
                    str(real_fault_bin),
                ],
                check=True,
                capture_output=True,
                text=True,
            )

            env_ok = os.environ.copy()
            env_ok["KEEL_CSPRNG_FAIL_TEST"] = "0"
            real_ok = subprocess.run(
                [str(real_fault_bin)],
                env=env_ok,
                check=True,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertIn("REAL_OS_CRYPTO_FALLBACK_OK", real_ok.stdout)

            real_fail = subprocess.run(
                [str(real_fault_bin)],
                env=env_fail,
                check=True,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertIn("REAL_OS_CRYPTO_FAIL_OK", real_fail.stdout)


if __name__ == "__main__":
    unittest.main()
