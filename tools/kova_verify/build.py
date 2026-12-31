"""Build kova-verify with a replay identity from the exact compiler inputs."""
import argparse
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile


def build(output):
    source = Path(__file__).resolve().parent
    with tempfile.TemporaryDirectory() as temp:
        snapshot = Path(temp) / "kova_verify"
        snapshot.mkdir()
        for path in source.glob("*.kova"):
            (snapshot / path.name).write_bytes(path.read_bytes())
        identity = ":".join(hashlib.sha256((snapshot / name).read_bytes()).hexdigest()
                            for name in ("broken_lock.kova", "sim_sut_adapter.kova"))
        (snapshot / "replay_identity.kova").write_text(
            'package kova_verify\n\npub fn replay_identity() -> String { return "' + identity + '" }\n')
        subprocess.run([os.getenv("KOVA", "kova"), "build", snapshot, "-o", output],
                       check=True, env=dict(os.environ, KOVA_NO_CACHE="1"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-o", required=True)
    build(parser.parse_args().o)
