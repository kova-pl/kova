"""Run with KOVA_BIN pointing to the compiler under test."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


def run(*args, **kwargs):
    result = subprocess.run(args, cwd=ROOT, text=True, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, timeout=240, **kwargs)
    if result.returncode:
        raise AssertionError("\n".join(result.stdout.splitlines()[-80:]))
    return result.stdout


class TLSFootprint(unittest.TestCase):
    def test_hello_world(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "hello.kova"
            binary = Path(tmp) / ("hello.exe" if os.name == "nt" else "hello")
            source.write_text('fn main() -> i64 {\n    println("Hello World")\n    return 0\n}\n')
            run(KOVA, "build", source, "--release", "-o", binary)
            self.assertEqual(run(binary).strip(), "Hello World")
            # g_tls_* is thread-local runtime state, unrelated to transport security.
            symbols = run("nm", binary)
            self.assertNotIn("no symbols", symbols.lower())
            self.assertNotRegex(symbols, r"(?i)keel_tls_|kova_pal_tls|sansio_|webpki_roots|"
                                         r"mozilla_root_ca_pem|SSL_CTX_|X509_STORE_|SecTrust|SecCertificate")
            if sys.platform == "darwin":
                self.assertNotRegex(run("otool", "-L", binary),
                                    r"Security\.framework|libssl|libcrypto")
            data = binary.read_bytes()
            for marker in (b"-----BEGIN CERTIFICATE-----", b"Security.framework/Security",
                           b"CertEnumCertificatesInStore", b"webpki_roots"):
                self.assertNotIn(marker, data, marker.decode())

    @unittest.skipUnless(sys.platform == "darwin", "requires the macOS trust store")
    def test_native_anchors_and_identity(self):
        # Bypass the Kova guard and disable file fallback. Count only successful
        # DER decodes and insertions into a fresh native certificate store.
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "anchors.c"
            binary = Path(tmp) / "anchors"
            source.write_text(r"""
#include "rt_tls_sansio.c"
#include <assert.h>

static int added;
static bool count_anchor(void* ctx, const unsigned char* data, size_t len) {
    if (!sansio_add_der(ctx, data, len)) return false;
    ++added;
    return true;
}
static bool no_files(void* ctx, const char* file, const char* dir) { return false; }

int main(void) {
    int32_t err = 0;
    keel_tls_sansio_ctx_t* ctx = sansio_ctx_alloc(false, true, NULL, 0, &err);
    assert(ctx);
    assert(keel_tls_os_roots_load(ctx->ssl_ctx, no_files, count_anchor));
    assert(added > 0);
    assert(!keel_tls_sansio_session_create(ctx, NULL, 0, &err));
    assert(err == KEEL_TLS_SANSIO_ERR_INVALID_ARG);
    assert(!keel_tls_sansio_session_create(ctx, "", 0, &err));
    assert(err == KEEL_TLS_SANSIO_ERR_INVALID_ARG);
    keel_tls_sansio_ctx_destroy(ctx);
    setenv("SSL_CERT_FILE", "/nonexistent/m30.pem", 1);
    assert(!keel_tls_sansio_client_ctx_create_pem(NULL, 0, NULL, 0, NULL, 0,
                                                  772, NULL, 0, 1, &err));
    assert(err == KEEL_TLS_SANSIO_ERR_CONFIG);
    return 0;
}
""")
            run("cc", "-Iruntime/native", "-Iruntime/abi/include", source,
                "runtime/native/rt_tls_os_roots.c", "-o", binary)
            env = os.environ.copy()
            env.pop("SSL_CERT_FILE", None)
            env.pop("SSL_CERT_DIR", None)
            run(binary, env=env)


if __name__ == "__main__":
    unittest.main()
