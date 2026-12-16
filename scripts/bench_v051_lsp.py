"""Measure round-trip time from each unsaved edit through its semantic replies."""
from __future__ import annotations

import json
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from bench_v051_build import environment, limit_expired, peak_mib, wait_usage

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests/lsp"))
from test_snapshot_lifecycle import frame  # noqa: E402


def receive(stream):
    header = stream.readline()
    if not header.startswith(b"Content-Length: ") or stream.readline() != b"\r\n":
        raise ValueError(f"invalid LSP header {header!r}")
    return json.loads(stream.read(int(header.split(b":", 1)[1])))


def rpc(proc, messages, request, versions=()):
    start = time.perf_counter_ns()
    proc.stdin.write(messages)
    proc.stdin.flush()
    published = []
    while True:
        message = receive(proc.stdout)
        if message.get("id") == request:
            elapsed = (time.perf_counter_ns() - start) / 1e6
            if tuple(published) != versions or "error" in message:
                raise ValueError((request, published, message))
            return message["result"], elapsed
        if message.get("method") != "textDocument/publishDiagnostics":
            raise ValueError(message)
        params = message["params"]
        published.append(params["version"])
        if params["diagnostics"]:
            raise ValueError(params)


def sample(compiler, root, directory, edits, jobs):
    directory.mkdir()
    path = directory / "draft.kova"
    document = {"uri": path.as_uri()}
    env = environment(root, directory, jobs)
    edits_ms, resident_mib = [], {}
    with tempfile.TemporaryFile() as errors, subprocess.Popen(
        [compiler, "lsp"], cwd=directory, env=env, stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=errors,
    ) as proc:
        previous = signal.signal(signal.SIGALRM, limit_expired)
        signal.alarm(240)
        try:
            rpc(proc, frame("initialize", {}, 1), 1)
            initial = frame("initialized", {}) + frame("textDocument/didOpen", {"textDocument": {
                **document, "version": 1, "languageId": "kova", "text": "fn main() -> i64 { 42 }\n",
            }})
            hover = {"textDocument": document, "position": {"line": 1, "character": 20}}
            for version in range(2, edits + 3):
                name = f"fn{version:05d}"
                text = f"fn {name}() -> i64 {{ 42 }}\nfn main() -> i64 {{ {name}() }}\n"
                change = frame("textDocument/didChange", {
                    "textDocument": {**document, "version": version},
                    "contentChanges": [{"text": text}],
                })
                request = frame("textDocument/hover", hover, version)
                if version == 2:
                    # First hover warms the resident analyzer. Discard this duration.
                    result, _ = rpc(proc, initial + change + request, version, (1, 2))
                else:
                    result, elapsed = rpc(proc, change + request, version, (version,))
                    edits_ms.append(elapsed)
                if name not in result["contents"]["value"]:
                    raise ValueError(f"stale hover for version {version}: {result}")
                if version in (2, edits // 2 + 2, edits + 2):
                    rss = subprocess.check_output(["ps", "-o", "rss=", "-p", str(proc.pid)], timeout=5)
                    resident_mib[version - 2] = int(rss) / 1024
            end = edits + 3
            rpc(proc, frame("shutdown", request_id=end), end)
            proc.stdin.write(frame("exit"))
            proc.stdin.close()
            usage = wait_usage(proc)
            if proc.returncode or path.exists():
                raise RuntimeError(f"LSP exit {proc.returncode}, unsaved overlay on disk: {path.exists()}")
        except BaseException:
            if proc.returncode is None:
                proc.kill()
            errors.seek(0)
            print(errors.read()[-1500:].decode(errors="replace"), file=sys.stderr)
            raise
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)
    return dict(edits_ms=edits_ms, resident_mib=resident_mib, peak_rss_mib=peak_mib(usage))
