"""Direct stage1 regression probes. Set KOVA_BIN to the compiler under test."""

import hashlib
import json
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

    @unittest.skipIf(os.name == "nt", "Unix daemon socket required")
    def test_daemon_metadata_lifetime(self):
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="p4-") as tmp:
            sock = str(Path(tmp) / "daemon.sock")
            env = dict(self.env, KOVA_DAEMON="1", KOVA_DAEMON_STRICT="1",
                       KOVA_DAEMON_SOCK=sock, KEEL_GLOBAL_CACHE_DIR=str(self.root / "cache"))
            src = self.root / "main.kova"
            src.write_text("package app\nfn main() -> i64 { return 0 }\n")

            def invoke(*args):
                run = subprocess.run([KOVA, *args], env=env, cwd=self.root, text=True,
                                     capture_output=True, timeout=240)
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                return run.stdout

            samples = []
            try:
                for i in range(72):
                    invoke("check", src)
                    if i % 8 != 7:
                        continue
                    status = json.loads(invoke("daemon", "status", "--socket", sock, "--json"))
                    self.assertEqual(status["queued"], 0)
                    self.assertEqual(status["tokens_in_use"], 0)
                    self.assertEqual(len(status["workers"]), 1)
                    worker = status["workers"][0]
                    self.assertEqual(Path(worker["workspace"]).resolve(), self.root)
                    rss = int(subprocess.check_output(
                        ["ps", "-o", "rss=", "-p", str(status["pid"])], timeout=10))
                    samples.append((status["pid"], worker["pid"], rss))
                self.assertEqual(len({row[:2] for row in samples}), 1, samples)
                self.assertLess(samples[-1][2] - samples[1][2], 8192, samples)
            finally:
                subprocess.run([KOVA, "daemon", "stop", "--socket", sock], env=env,
                               capture_output=True, timeout=30)

    def test_sparse_and_dense_checkpoints(self):
        file = (ROOT / "compiler/kova_hir_borrow.kova").read_text()
        slots = file[file.index("struct OwnSlots {"):file.index("// Snapshot callback")]
        self.probe("""package probe
import stage1.storage.map.{DomainMap}
import stage1.storage.vec.{DomainVec}
import stage1.hir.cfg_place_state.{own_join, OWN_ALIVE, OWN_MOVED}

""" + slots + """
fn main() -> i64 {
    let data = DomainVec[u8].with_capacity(4096)
    for i in 0..4096 { data.push(OWN_ALIVE) }
    let live = OwnSlots.new(data)
    let entry = live.fork()
    for i in 0..32 {
        live.index_set(4000 - i, OWN_MOVED)
        live.index_set(4000 - i, OWN_MOVED)
    }
    let left = live.fork()
    if live.dirty.len() != 32 || left.values().len() != 32 { return 1 }
    live.merge(entry, false)
    live.index_set(42, OWN_MOVED)
    live.merge(left, true)
    if live.index_get(42) != own_join(OWN_ALIVE, OWN_MOVED) { return 2 }
    if live.index_get(4000) != own_join(OWN_MOVED, OWN_ALIVE) { return 3 }
    for i in 0..2048 { live.index_set(i, OWN_MOVED) }
    if !live.dense() || left.index_get(42) != OWN_ALIVE { return 4 }
    live.merge(left, false)
    if live.index_get(42) != OWN_ALIVE || live.index_get(4000) != OWN_MOVED { return 5 }
    entry.release()
    left.release()
    if !live.dirty.is_empty() || !live.saved.is_empty() { return 6 }
    return 0
}
""")

    def test_branch_and_backedge_diagnostics(self):
        bodies = [
            ("if flag { let _ = take(move x) }", True),
            ("if flag { let _ = take(move x); return 0 }", False),
            ("while flag { if flag { let _ = take(move x); continue }; break }", True),
            ("while flag { if flag { let _ = take(move x); break }; continue }", True),
            ("while flag { let _ = take(move x); x = U { id: 2 }; continue }", False),
        ]
        for body, moved in bodies:
            diagnostics = []
            for padding in (0, 128):
                src = self.root / "branch.kova"
                locals_ = " ".join(f"let pad{i} = {i};" for i in range(padding))
                src.write_text(f"""package app
@unique
struct U {{ id: i64 }}
fn take(move u: U) -> i64 {{ return u.id }}
fn probe(flag: bool) -> i64 {{
    {locals_}
    let mut x = U {{ id: 1 }}
    {body}
    return take(move x)
}}
fn main() -> i64 {{ return 0 }}
""")
                result = subprocess.run([KOVA, "check", src], cwd=self.root, env=self.env,
                                        capture_output=True, text=True, timeout=240)
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode != 0, moved, (body, output))
                self.assertEqual("E0208" in output, moved, (body, output))
                diagnostics.append([line for line in output.splitlines() if "E0208" in line])
            self.assertEqual(*diagnostics)

    def test_identifier_interning(self):
        self.probe("""package probe
import stage1.kova_syntax_arena.{AstArena, syn_to_u32}
import stage1.runtime_abi.{i64_text}

fn main() -> i64 {
    let arena = AstArena.new(0)
    let alias = arena
    for i in 0..1024 {
        if arena.intern_str("field_" + i64_text(i)) != syn_to_u32(i) { return 1 }
    }
    for i in 0..1024 {
        let name = "field_" + i64_text(i)
        let id = alias.intern_str(name)
        if id != syn_to_u32(i) || arena.str_at(id) != name { return 2 }
    }
    if arena.strings.len() != 1024 { return 3 }
    for literal in ["123", "a.b", "abcdefghijklmnopqrstuvwxyz_abcdefghijklmnopqrstuvwxyz_abcdefghijklmnopqrstuvwxyz"] {
        let first = arena.intern_str(literal)
        if arena.intern_str(literal) == first { return 4 }
    }
    return 0
}
""")

    def test_token_columns(self):
        self.probe("""package probe
import stage1.kova_syntax_arena.{SyntaxTokenStream}

fn main() -> i64 {
    let stream = SyntaxTokenStream.new("generated.kova")
    let alias = stream
    stream.push_with_len(-1, "synth", 2147483647, -1, -2147483648, -1)
    alias.push_with_len(2147483648, "x", 4294967295, 2147483648, 5000000000, 3000000000)
    stream.push(5, "é", 7, 8, -2147483649)
    if stream.len() != 3 || alias.kinds.index_get(0) != -1 { return 1 }
    if stream.lines.index_get(0) != 2147483647 || stream.cols.index_get(0) != -1 { return 2 }
    if stream.offsets.index_get(0) != -2147483648 || stream.lengths.index_get(0) != 0 { return 3 }
    if stream.kinds.index_get(1) != 2147483648 || stream.lines.index_get(1) != 4294967295 { return 4 }
    if stream.cols.index_get(1) != 2147483648 || stream.offsets.index_get(1) != 5000000000 { return 5 }
    if stream.lengths.index_get(1) != 3000000000 || alias.lengths.index_get(2) != 2 { return 6 }
    if alias.offsets.index_get(2) != -2147483649 || alias.texts.index_get(2) != "é" { return 7 }
    return 0
}
""")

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
