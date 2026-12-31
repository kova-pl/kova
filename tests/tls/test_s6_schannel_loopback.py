"""Loopback TLS peer runner for S6 Schannel client certificate verification.

Starts an independent loopback TLS server using the same self-signed test leaf
certificate as `m30_tls_trust_matrix_test.kova` and runs
`tests/tls/s6_tls_backend_matrix_test.kova` with:
- `KEEL_TLS_TEST_INVALID_HOST` / `KEEL_TLS_TEST_INVALID_PORT` (untrusted cert)
- `KEEL_TLS_TEST_VALID_HOST` / `KEEL_TLS_TEST_VALID_PORT` / `KEEL_TLS_TEST_VALID_CA`
  (positive control using the matching test CA)

Works on Windows Schannel without requiring `std.tls` server mode or OpenSSL DLLs.
"""
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import tempfile
import threading

ROOT = Path(__file__).resolve().parents[2]

CA_PEM = """-----BEGIN CERTIFICATE-----
MIIBNjCB3aADAgECAhRNNXhd8G0GjH0Hr7XopbMP/dLpgzAKBggqhkjOPQQDAjAQ
MQ4wDAYDVQQDDAVNMzBDQTAgFw0wMDAxMDEwMDAwMDBaGA8yMTIwMDEwMTAwMDAw
MFowEDEOMAwGA1UEAwwFTTMwQ0EwWTATBgcqhkjOPQIBBggqhkjOPQMBBwNCAARq
KlkErryHxXLQQwVewyBXsSV0f5QFrIREUfaQTbCNtda+/dI2maYuCmidjP+knivS
bkEwG/VqvxPEK7a4h2mJoxMwETAPBgNVHRMBAf8EBTADAQH/MAoGCCqGSM49BAMC
A0gAMEUCIGGFk8RpQwPbbNH3IpnRQvabHaQqTx6P8I32ItNZ5ZJoAiEA0gSYPnas
E9Y1wj8yKsqYTQ30x/8tBALXQ1vQqZZMW/k=
-----END CERTIFICATE-----
"""

LEAF_PEM = """-----BEGIN CERTIFICATE-----
MIIBczCCARmgAwIBAgIUEAWdTL6ca8SZeOs5/YZqZsnTRXwwCgYIKoZIzj0EAwIw
EDEOMAwGA1UEAwwFTTMwQ0EwIBcNMDEwMTAxMDAwMDAwWhgPMjExOTAxMDEwMDAw
MDBaMBQxEjAQBgNVBAMMCWxvY2FsaG9zdDBZMBMGByqGSM49AgEGCCqGSM49AwEH
A0IABDXM8xpARkdwEfeFOmHnOM/MxYf68KYnblfmvga9s6kSUpegCTbi4pvcHsCx
6TRgY9p13lBQWqRRYm8V4zXYAHSjSzBJMAwGA1UdEwEB/wQCMAAwGgYDVR0RBBMw
EYIJbG9jYWxob3N0hwR/AAABMB0GA1UdJQQWMBQGCCsGAQUFBwMBBggrBgEFBQcD
AjAKBggqhkjOPQQDAgNIADBFAiEAigN1pX58eLfSFRxrIO17UP1ACvB4qJW20/UG
/GnmfF8CIHO4JmysS6GYJmSl/5EXr/ahwKuobwpoZVzZIr60/HQi
-----END CERTIFICATE-----
"""

KEY_PEM = """-----BEGIN PRIVATE KEY-----
MIGHAgEAMBMGByqGSM49AgEGCCqGSM49AwEHBG0wawIBAQQgsMPvujVCtu4U4Oc0
T7pl7pORNd9oRN/1tQVGrewdVSmhRANCAAQ1zPMaQEZHcBH3hTph5zjPzMWH+vCm
J25X5r4GvbOpElKXoAk24uKb3B7Asek0YGPadd5QUFqkUWJvFeM12AB0
-----END PRIVATE KEY-----
"""


class LoopbackTlsServer:
    def __init__(self, cert_path: Path, key_path: Path) -> None:
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        self.ctx.load_cert_chain(str(cert_path), str(key_path))
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.sock.settimeout(0.2)
        self.port = self.sock.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                with self.ctx.wrap_socket(conn, server_side=True):
                    pass
            except (ssl.SSLError, OSError):
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)


def main() -> int:
    kova = os.environ.get("KOVA_BIN", "kova")
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        ca_path = tmp_path / "ca.pem"
        leaf_path = tmp_path / "leaf.pem"
        key_path = tmp_path / "key.pem"
        ca_path.write_text(CA_PEM, encoding="ascii")
        leaf_path.write_text(LEAF_PEM, encoding="ascii")
        key_path.write_text(KEY_PEM, encoding="ascii")

        srv = LoopbackTlsServer(leaf_path, key_path)
        srv.start()
        try:
            env = dict(os.environ)
            env.setdefault("KOVA_SOURCE_ROOT", str(ROOT))
            env.setdefault("KOVA_STD_DIR", str(ROOT / "std"))
            env["KEEL_TLS_TEST_INVALID_HOST"] = "127.0.0.1"
            env["KEEL_TLS_TEST_INVALID_PORT"] = str(srv.port)
            env["KEEL_TLS_TEST_VALID_HOST"] = "127.0.0.1"
            env["KEEL_TLS_TEST_VALID_PORT"] = str(srv.port)
            env["KEEL_TLS_TEST_VALID_CA"] = str(ca_path)
            cmd = [kova, "test", "--verify-llvm", "--sanitize=mem", "tests/tls/s6_tls_backend_matrix_test.kova"]
            return subprocess.run(cmd, cwd=str(ROOT), env=env, check=False).returncode
        finally:
            srv.stop()


if __name__ == "__main__":
    raise SystemExit(main())
