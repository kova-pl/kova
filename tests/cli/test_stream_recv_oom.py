"""Run deterministic receive allocation failures with the optional TLS exchange enabled."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


class StreamReceiveTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("openssl"), "TLS fixture needs openssl")
    def test_recv_bytes_preserves_oom_and_pending_data(self):
        compiler = os.environ.get("KOVA", ROOT / "build/kova")
        with tempfile.TemporaryDirectory() as directory:
            cert = Path(directory) / "localhost.pem"
            key = Path(directory) / "key.pem"
            config = Path(directory) / "openssl.cnf"
            config.write_text(
                "[req]\nprompt=no\ndistinguished_name=dn\nx509_extensions=ext\n"
                "[dn]\nCN=localhost\n[ext]\nsubjectAltName=DNS:localhost\n"
            )
            subprocess.run(
                ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                 "-days", "1", "-config", config, "-keyout", key, "-out", cert],
                check=True, capture_output=True, timeout=240,
            )
            result = subprocess.run(
                [compiler, "run", "tests/fixtures/stream_recv_oom.kova"], cwd=ROOT,
                env=dict(os.environ, KEEL_ECO_TLS_CA=str(cert),
                         KEEL_ECO_TLS_CERT=str(cert), KEEL_ECO_TLS_KEY=str(key)),
                capture_output=True, text=True, timeout=290,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(result.stdout.count("TCP OOM retry preserved pending bytes"), 2)
            self.assertIn("TLS OOM retry preserved pending bytes", result.stdout)
            self.assertIn("TLS handshake and binary exchange passed", result.stdout)
