#!/usr/bin/env python3
"""Black-box migration of tests/test_obs_agent_stream.cpp.

The C++ suite drives the in-process AgentStreamSink/JsonValue API. The public
Stage-1 compiler does not expose those C++ types or a descriptor-writing
command, so this migration drives the reachable JSONL protocol layer
(obs_agent_quote, obs_agent_record, obs_agent_emit, obs_agent_drain) and
captures exact bytes on stdout.

Uncovered assertions (no public black-box observable):
* callback/negative-descriptor sink.enabled()
* borrowed descriptor ownership and EOF after sink destruction
* EPIPE errno and SIGPIPE default-behavior setup
"""

import argparse
import os
from pathlib import Path
import subprocess
import shutil
import tempfile
import unittest

from compiler_sidecar import stage_distribution_compiler

ROOT = Path(__file__).resolve().parents[2]
STAGE1 = ROOT / "compiler"
# The acceptance preset writes build/macos-arm64-release/kova beside the
# runtime archives.  Honor KOVA and other preset directories when present.
DEFAULT_COMPILER = next(
    (path for path in (
        Path(os.environ["KOVA"]) if os.environ.get("KOVA") else None,
        ROOT / "build" / "macos-arm64-release" / "kova",
        ROOT / "build" / "macos-arm64-debug" / "kova",
        ROOT / "build" / "kova",
    ) if path is not None and path.is_file()),
    ROOT / "build" / "macos-arm64-release" / "kova",
)

# Exact bytes for "quote=\" slash=\\ newline=\n control=\x01 \xc3\xa9\xff".
ESCAPED = (
    b'quote=\\" slash=\\\\ newline=\\n control=\\u0001 '
    b"\xc3\xa9\xef\xbf\xbd"
)
QUOTED = b'"' + ESCAPED + b'"'
CALLBACK_RECORD = (
    b'{"event":"build\\n","fields":[42,true,null,{"text":' + QUOTED + b"}]}\n"
)
BUILD_RECORD = b'{"event":"build"}\n'
START_RECORD = b'{"event":"start"}\n'
DONE_RECORD = b'{"event":"done"}\n'

UNCOVERED = (
    "callback and negative-descriptor sink.enabled()",
    "borrowed descriptor ownership and EOF after sink destruction",
    "EPIPE errno and SIGPIPE default behavior",
)

PROBE = r'''package agent_stream_probe

import obs_agent_stream
import std.collections.{Vec}
import std.internal.rt.{keel_buf_new, keel_buf_push_byte, keel_buf_push_str, keel_buf_as_str, keel_buf_free}
import std.text.{byte_len, byte_slice}

extern "C" fn keel_argv(idx: i64) -> String

fn escaped_quote() -> String {
    let buffer = unsafe { keel_buf_new() }
    unsafe { keel_buf_push_str(buffer, "quote=\" slash=\\ newline=") }
    unsafe { keel_buf_push_byte(buffer, 10) }
    unsafe { keel_buf_push_str(buffer, " control=") }
    unsafe { keel_buf_push_byte(buffer, 1) }
    unsafe { keel_buf_push_str(buffer, " é") }
    unsafe { keel_buf_push_byte(buffer, 255) }
    let quoted = obs_agent_quote(unsafe { keel_buf_as_str(buffer) })
    unsafe { keel_buf_free(buffer) }
    return quoted
}

fn capture(line: String) -> i64 {
    print_str("CALL:" + line)
    return byte_len(line)
}

fn chunked(line: String) -> i64 {
    let amount = if byte_len(line) < 7 { byte_len(line) } else { 7 }
    print_str(byte_slice(line, 0, amount))
    return amount
}

fn reject(line: String) -> i64 {
    return -1
}

fn main() -> i64 {
    let mode = unsafe { keel_argv(1) }
    if mode == "escape" {
        let paths = Vec[String].new()
        defer paths.drop()
        let quoted = escaped_quote()
        let fields = "{\"fields\":[42,true,null,{\"text\":" + quoted + "}]}"
        let Some(record) = obs_agent_record("build\n", fields, paths.as_slice()) else { print_str("RECORD-FAILED\n"); return 5 }
        print_str("QUOTE:" + quoted + "\n")
        print_str("RECORD:" + record)
        print_str("ESCAPE-COMPLETE\n")
        return 0
    }
    if mode == "callback" {
        let paths = Vec[String].new()
        defer paths.drop()
        let quoted = escaped_quote()
        let fields = "{\"fields\":[42,true,null,{\"text\":" + quoted + "}]}"
        let mut stream = obs_agent_stream(65536, 16, 16, 1000, 0)
        assert_msg(obs_agent_emit(mut stream, "build\n", fields, paths.as_slice(), 0), "callback emit must succeed")
        assert_eq(obs_agent_drain(mut stream, capture), true)
        assert_eq(obs_agent_pending(mut stream), 0)
        print_str("CALLBACK-COMPLETE\n")
        return 0
    }
    if mode == "disabled" {
        let paths = Vec[String].new()
        defer paths.drop()
        let mut stream = obs_agent_stream(65536, 0, 4, 1000, 0)
        assert_eq(obs_agent_emit(mut stream, "build", "{}", paths.as_slice(), 0), false)
        print_str("DISABLED-PENDING:")
        print_i64(obs_agent_pending(mut stream))
        assert_eq(obs_agent_drain(mut stream, capture), true)
        assert_eq(obs_agent_pending(mut stream), 0)
        print_str("DISABLED-COMPLETE\n")
        return 0
    }
    if mode == "descriptor" {
        let paths = Vec[String].new()
        defer paths.drop()
        let mut stream = obs_agent_stream(65536, 16, 16, 1000, 0)
        assert_msg(obs_agent_emit(mut stream, "start", "{}", paths.as_slice(), 0), "start emit must succeed")
        assert_msg(obs_agent_emit(mut stream, "done", "{}", paths.as_slice(), 0), "done emit must succeed")
        assert_eq(obs_agent_drain(mut stream, chunked), true)
        assert_eq(obs_agent_pending(mut stream), 0)
        print_str("DESCRIPTOR-COMPLETE\n")
        return 0
    }
    if mode == "broken" {
        let paths = Vec[String].new()
        defer paths.drop()
        let mut stream = obs_agent_stream(65536, 16, 16, 1000, 0)
        assert_msg(obs_agent_emit(mut stream, "build", "{}", paths.as_slice(), 0), "broken emit must succeed")
        assert_eq(obs_agent_drain(mut stream, reject), false)
        print_str("BROKEN-PENDING:")
        print_i64(obs_agent_pending(mut stream))
        assert_eq(obs_agent_drain(mut stream, capture), true)
        print_str("BROKEN-AFTER:")
        print_i64(obs_agent_pending(mut stream))
        print_str("BROKEN-COMPLETE\n")
        return 0
    }
    print_str("UNKNOWN-MODE\n")
    return 2
}
'''


def transcript(result):
    return (
        f"{result.args} exited {result.returncode}\n"
        f"stdout={result.stdout!r}\n"
        f"stderr={result.stderr!r}"
    )


class AgentStreamTests(unittest.TestCase):
    compiler = DEFAULT_COMPILER

    @classmethod
    def setUpClass(cls):
        directory = tempfile.TemporaryDirectory(
            prefix="keel-agent-stream-", ignore_cleanup_errors=(os.name == "nt")
        )
        cls.addClassCleanup(directory.cleanup)
        cls.work = Path(directory.name).resolve()
        cls.env = dict(os.environ)
        for name in (
            "KEEL_CGU_COUNT", "KEEL_CORO_MODE", "KEEL_SANITIZE_MEM",
            "KEEL_FRONTEND_CACHE", "KEEL_GLOBAL_CACHE_DIR", "KEEL_CACHE_DIR",
        ):
            cls.env.pop(name, None)
        cls.env.update(
            KEEL_CACHE_DIR=str(cls.work / "cache"),
            KEEL_GLOBAL_CACHE_DIR=str(cls.work / "global-cache"),
            KEEL_FRONTEND_CACHE="0",
            TMPDIR=str(cls.work),
            TMP=str(cls.work),
            TEMP=str(cls.work),
        )
        # This white-box probe imports compiler internals. Stage it inside a
        # canonical distribution, as the shared Stage-1 harness does.
        for tree in ("std", "core", "runtime", "x"):
            shutil.copytree(ROOT / tree, cls.work / tree)
        sources = cls.work / "compiler"
        sources.mkdir()
        cls.env.update(KEEL_SOURCE_ROOT=str(cls.work), KEEL_INSTALLED_ROOT=str(cls.work),
                       KEEL_STD_DIR=str(cls.work / "std"), KOVA_STD_DIR=str(cls.work / "std"))
        for name in ("obs_agent_stream.kova", "runtime_abi.kova"):
            (sources / name).write_bytes((STAGE1 / name).read_bytes())
        cls.source = sources / "main.kova"
        cls.source.write_text(PROBE, encoding="utf-8")
        cls.binary = cls.work / ("probe" + cls.compiler.suffix)
        compiler = stage_distribution_compiler(cls.compiler, cls.work)
        for directory in (cls.compiler.parent, cls.compiler.parent.parent):
            response = directory / "keel_backend_libs.rsp"
            if response.is_file():
                cls.env.setdefault("KEEL_BACKEND_RSP", str(response))
                break
        result = subprocess.run(
            [compiler, "build", cls.source, "-o", cls.binary],
            cwd=cls.work, env=cls.env, capture_output=True, timeout=300,
        )
        if result.returncode:
            raise AssertionError(transcript(result))

    def run_probe(self, mode, *, status=0):
        result = subprocess.run(
            [self.binary, mode],
            cwd=self.work, env=self.env, capture_output=True, timeout=30,
        )
        self.assertEqual(result.returncode, status, transcript(result))
        if os.name == "nt":
            result.stdout = result.stdout.replace(b"\r\n", b"\n")
        return result

    def test_callback_stream(self):
        escape = self.run_probe("escape")
        self.assertEqual(
            escape.stdout,
            b"QUOTE:" + QUOTED + b"\nRECORD:" + CALLBACK_RECORD + b"ESCAPE-COMPLETE\n",
            transcript(escape),
        )
        self.assertEqual(escape.stderr, b"", transcript(escape))

        callback = self.run_probe("callback")
        self.assertEqual(
            callback.stdout,
            b"CALL:" + CALLBACK_RECORD + b"CALLBACK-COMPLETE\n",
            transcript(callback),
        )
        self.assertEqual(callback.stderr, b"", transcript(callback))

        disabled = self.run_probe("disabled")
        self.assertEqual(
            disabled.stdout,
            b"DISABLED-PENDING:0\nDISABLED-COMPLETE\n",
            transcript(disabled),
        )
        self.assertEqual(disabled.stderr, b"", transcript(disabled))

    def test_descriptor_stream(self):
        descriptor = self.run_probe("descriptor")
        self.assertEqual(
            descriptor.stdout,
            START_RECORD + DONE_RECORD + b"DESCRIPTOR-COMPLETE\n",
            transcript(descriptor),
        )
        self.assertEqual(descriptor.stderr, b"", transcript(descriptor))

    def test_unknown_command_is_rejected(self):
        result = self.run_probe("unknown", status=2)
        self.assertEqual(result.stdout, b"UNKNOWN-MODE\n", transcript(result))
        self.assertEqual(result.stderr, b"", transcript(result))

    def test_broken_write_retains_record(self):
        broken = self.run_probe("broken")
        pending = str(len(BUILD_RECORD)).encode("ascii")
        self.assertEqual(
            broken.stdout,
            b"BROKEN-PENDING:" + pending + b"\n"
            b"CALL:" + BUILD_RECORD + b"BROKEN-AFTER:0\n"
            b"BROKEN-COMPLETE\n",
            transcript(broken),
        )
        self.assertEqual(broken.stderr, b"", transcript(broken))

    @unittest.skip(
        "No public black-box observable: " + "; ".join(UNCOVERED) + "."
    )
    def test_uncovered_descriptor_contract(self):
        self.assertEqual(UNCOVERED, ())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "compiler", type=Path, nargs="?", default=DEFAULT_COMPILER,
        help="public Stage-1 kova",
    )
    args = parser.parse_args()
    if not args.compiler.is_file() or not os.access(args.compiler, os.X_OK):
        parser.error(f"missing compiler executable: {args.compiler}")
    AgentStreamTests.compiler = args.compiler.resolve()
    unittest.main(argv=[os.path.basename(__file__)], verbosity=2)
