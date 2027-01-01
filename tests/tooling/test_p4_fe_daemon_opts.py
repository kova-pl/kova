"""Direct stage1 regression probes. Set KOVA_BIN to the compiler under test."""

import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


def golden(parts):
    framed = b"".join(str(len(p)).encode() + b":" + p + b"\n" for p in parts)
    return hashlib.sha256(framed).hexdigest()


class FrontendDaemonTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="kova-p4-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.env = dict(os.environ, KEEL_SOURCE_ROOT=str(ROOT), KEEL_INSTALLED_ROOT=str(ROOT),
                        KOVA_STD_DIR=str(ROOT / "std"), KOVA_DAEMON="0", KEEL_NO_CACHE="1")

    def probe(self, source):
        src = self.root / "probe.kova"
        src.write_text(source, encoding="utf8")
        binary = self.root / "probe"
        for cmd in ([KOVA, "build", src, "-o", binary], [binary]):
            result = subprocess.run(cmd, cwd=ROOT, env=self.env, text=True,
                                    capture_output=True, timeout=240)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_flight_digest(self):
        # Compile the private production encoder without linking the daemon entry point.
        file = (ROOT / "compiler/daemon_singleflight.kova").read_text()
        encoder = file[file.index("fn flight_digest("):file.index("pub fn flight_key(")]
        self.assertEqual(file.count("return flight_digest(parts)"), 2)
        digest = hashlib.sha256(b"package app\n").hexdigest()
        header = [b"compiler", b"linux", b"arm64"]
        suffix = ["é:\n".encode(), b""]
        fallback = [b"daemon-singleflight-fallback", *header, b".", digest.encode(), *suffix]
        normal = [b"daemon-singleflight-v2", *header]
        for i in range(1000):
            normal.extend([f"src/file{i}.kova".encode(), digest.encode()])
        self.probe(f'''package probe
import stage1.runtime_abi.{{str_len, i64_text, keel_monotonic_now_ns}}
import stage1.storage.vec.{{DomainVec}}
import std.crypto.{{sha256_hex}}
import std.fmt.{{Buf}}

{encoder}
// Take the fastest sample to limit scheduler noise on shared builders.
fn elapsed(parts: DomainVec[String]) -> i64 {{
    let mut best: i64 = 9223372036854775807
    for trial in 0..5 {{
        let start = unsafe {{ keel_monotonic_now_ns() }}
        if flight_digest(parts) == "" {{ return 0 }}
        let ns = unsafe {{ keel_monotonic_now_ns() }} - start
        if ns < best {{ best = ns }}
    }}
    return best
}}

fn main() -> i64 {{
    let parts = DomainVec[String].new()
    defer parts.drop()
    for tag in ["daemon-singleflight-v2", "daemon-singleflight-fallback"] {{
        parts.clear()
        parts.push(tag)
        for p in ["compiler", "linux", "arm64"] {{ parts.push(p) }}
        if tag == "daemon-singleflight-v2" {{
            let mut small: i64 = 0
            for i in 0..1000 {{
                if i == 250 {{ small = elapsed(parts) }}
                parts.push("src/file" + i64_text(i) + ".kova")
                parts.push("{digest}")
            }}
            // 4x input, with room for allocator variance below quadratic growth.
            if small <= 0 || elapsed(parts) > 10 * small {{ return 2 }}
        }} else {{
            parts.push(".")
            parts.push("{digest}")
        }}
        parts.push("é:\\n")
        parts.push("")
        let expected = if parts.len() > 1000 {{ "{golden(normal + suffix)}" }} else {{ "{golden(fallback)}" }}
        if flight_digest(parts) != expected {{ return 1 }}
    }}
    return 0
}}
''')


if __name__ == "__main__":
    unittest.main()
