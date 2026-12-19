"""Verify TlsStream.send transmits full UTF-8 byte length including embedded NULs."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


def _compiler() -> str:
    return str(
        Path(
            os.environ.get("KOVA_BIN")
            or os.environ.get("KOVA")
            or (ROOT / "build/kova")
        ).resolve()
    )


class TlsStringSendTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("openssl"), "TLS fixture needs openssl")
    def test_tls_send_preserves_embedded_nul_and_multi_record_bytes(self):
        compiler = _compiler()
        with tempfile.TemporaryDirectory() as directory:
            cert = Path(directory) / "localhost.pem"
            key = Path(directory) / "key.pem"
            config = Path(directory) / "openssl.cnf"
            config.write_text(
                "[req]\nprompt=no\ndistinguished_name=dn\nx509_extensions=ext\n"
                "[dn]\nCN=localhost\n[ext]\nsubjectAltName=DNS:localhost\n",
                encoding="utf-8",
            )
            subprocess.run(
                [
                    "openssl",
                    "req",
                    "-x509",
                    "-newkey",
                    "rsa:2048",
                    "-nodes",
                    "-days",
                    "1",
                    "-config",
                    config,
                    "-keyout",
                    key,
                    "-out",
                    cert,
                ],
                check=True,
                capture_output=True,
                timeout=240,
            )
            result = subprocess.run(
                [compiler, "run", "tests/fixtures/r7_tls_string_send.kova"],
                cwd=ROOT,
                env=dict(
                    os.environ,
                    KEEL_ECO_TLS_CA=str(cert),
                    KEEL_ECO_TLS_CERT=str(cert),
                    KEEL_ECO_TLS_KEY=str(key),
                ),
                capture_output=True,
                text=True,
                timeout=290,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("TLS string send empty ok", result.stdout)
            self.assertIn("TLS string send embedded NUL cases ok", result.stdout)
            self.assertIn("TLS string send multi-record NUL ok", result.stdout)
            self.assertIn("TLS string send suite passed", result.stdout)


if __name__ == "__main__":
    unittest.main()
