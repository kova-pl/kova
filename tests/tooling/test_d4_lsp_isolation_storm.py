"""Exercise the real stdio LSP with concurrent queries and overlay churn."""

import json
import math
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


def frame(method, params=None, request_id=None):
    message = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if request_id is not None:
        message["id"] = request_id
    body = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode()
    return f"Content-Length: {len(body)}\r\n\r\n".encode() + body


def opened(uri, text):
    return frame("textDocument/didOpen", {"textDocument": {
        "uri": uri, "version": 1, "languageId": "kova", "text": text,
    }})


def change(uri, version, text):
    return frame("textDocument/didChange", {
        "textDocument": {"uri": uri, "version": version},
        "contentChanges": [{"text": text}],
    })


def read_frames(stream, messages):
    try:
        while header := stream.readline():
            if not header.startswith(b"Content-Length: ") or stream.readline() != b"\r\n":
                raise AssertionError(f"bad frame header {header!r}")
            size = int(header.split(b":")[1])
            body = stream.read(size)
            if len(body) != size:
                raise AssertionError("short LSP frame")
            messages.put((time.monotonic(), json.loads(body)))
    except Exception as error:
        messages.put(error)
    finally:
        messages.put(None)


class IsolationStorm(unittest.TestCase):
    def test_output_failure_with_stdin_open(self):
        # A read-only fd makes write fail without relying on SIGPIPE.
        with open(__file__, "rb") as sink, subprocess.Popen(
                [str(KOVA), "lsp"], stdin=subprocess.PIPE, stdout=sink,
                stderr=subprocess.PIPE) as proc:
            try:
                proc.stdin.write(frame("initialize", {"capabilities": {}}, 1))
                proc.stdin.flush()
                self.assertEqual(proc.wait(timeout=5), 1)
            finally:
                if proc.poll() is None:
                    proc.kill()

    def test_background_burst(self):
        with tempfile.TemporaryDirectory(prefix="d4-lsp-") as workspace:
            root = Path(workspace).resolve()
            with subprocess.Popen([str(KOVA), "lsp"], cwd=root, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                reader = threading.Thread(target=read_frames, args=(proc.stdout, self.incoming),
                                          daemon=True)
                reader.start()
                timer = threading.Timer(90, proc.kill)
                timer.start()
                try:
                    self.exercise(proc, root)
                    proc.stdin.close()
                    self.assertEqual(proc.wait(timeout=15), 0, proc.stderr.read()[-2000:])
                    reader.join(timeout=5)
                    self.assertIsNone(self.incoming.get(timeout=1), "unexpected trailing frame")
                finally:
                    timer.cancel()
                    if proc.poll() is None:
                        proc.kill()

    def setUp(self):
        self.incoming = queue.Queue()
        self.seen = set()
        self.latest = {}

    def receive(self):
        item = self.incoming.get(timeout=15)
        if isinstance(item, Exception):
            raise item
        self.assertIsNotNone(item, "unexpected EOF")
        when, msg = item
        self.assertEqual(msg["jsonrpc"], "2.0")
        if "id" in msg:
            self.assertNotIn(msg["id"], self.seen, "duplicate response")
            self.seen.add(msg["id"])
        else:
            self.assertEqual(msg["method"], "textDocument/publishDiagnostics")
            params = msg["params"]
            uri, version = params["uri"], params["version"]
            self.assertGreaterEqual(version, self.latest.get(uri, 0))
            if uri == self.edited:
                expected = 20 if uri in self.latest else 1
                self.assertEqual(version, expected, "superseded diagnostic escaped")
                if version == 20:
                    self.assertEqual(params["diagnostics"], [])
            self.latest[uri] = version
        return when, msg

    def exercise(self, proc, root):
        def send(*frames):
            start = time.monotonic()
            proc.stdin.write(b"".join(frames))
            proc.stdin.flush()
            return start

        active = (root / "main.kova").as_uri()
        self.edited = (root / "edited.kova").as_uri()
        query = {"textDocument": {"uri": active}, "position": {"line": 1, "character": 21}}
        source = "fn answer() -> i64 { 42 }\nfn main() -> i64 { answer() }\n"
        send(frame("initialize", {"capabilities": {}, "rootUri": root.as_uri()}, 1))
        self.assertEqual(self.receive()[1]["id"], 1)
        send(frame("initialized"), opened(active, source), opened(self.edited, "package edited\n"))
        while self.edited not in self.latest:
            self.receive()

        # The expensive first change can already be executing when the
        # replacements arrive. Every intermediate source is broken.
        broken = "package edited\n" + "".join(
            f"fn slow{i}() -> i64 {{ missing }}\n" for i in range(600))
        send(change(self.edited, 2, broken),
             *(change(self.edited, i, "package edited\nfn f() -> i64 { missing }\n")
               for i in range(3, 20)),
             change(self.edited, 20, "package edited\nfn fixed() -> i64 { 42 }\n"))

        files = [(root / f"lib{i}.kova").as_uri() for i in range(16)]
        sources = [f"package lib{i}\n" + "".join(
            f"pub fn f{j}() -> i64 {{ {j} }}\n" for j in range(32)) for i in range(len(files))]
        send(*(opened(uri, text) for uri, text in zip(files, sources)))
        # Queue a second request behind the first, then cancel both. A
        # numeric id and a string containing its digits are distinct.
        start = send(frame("workspace/symbol", {"query": "f"}, "7"),
                     frame("workspace/symbol", {"query": "slow"}, 7),
                     frame("$/cancelRequest", {"id": 7}),
                     frame("$/cancelRequest", {"id": "7"}),
                     frame("$/cancelRequest", {"id": 7}))
        pending = {7, "7"}
        while pending:
            when, msg = self.receive()
            if "id" in msg:
                pending.remove(msg["id"])
                self.assertEqual(msg["error"]["code"], -32800)
                self.assertLess(when - start, 0.5)

        # This document is never edited in the next 144 batches. It can
        # only get another publication through a background sweep.
        self.latest.pop(active, None)
        elapsed = []
        methods = ("hover", "definition", "completion")
        versions = [1] * len(files)
        for batch in range(144):
            changes = []
            for index in range(batch % 4, len(files), 4):
                versions[index] += 1
                changes.append(change(files[index], versions[index],
                                      sources[index] + f"// edit {batch} λ\n"))
            requests = {10 + 3 * batch + n: name for n, name in enumerate(methods)}
            start = send(*changes, *(frame("textDocument/" + name, query, key)
                                     for key, name in requests.items()))
            while requests:
                when, msg = self.receive()
                if "id" not in msg:
                    continue
                name = requests.pop(msg["id"])
                elapsed.append(when - start)
                result = msg["result"]
                if name == "hover":
                    self.assertIn("answer", result["contents"]["value"])
                elif name == "definition":
                    self.assertEqual(result["uri"], active)
                    self.assertEqual(result["range"]["start"]["line"], 0)
                else:
                    self.assertIn("answer", [entry["label"] for entry in result])

        self.assertIn(active, self.latest, "unchanged file starved during edits")
        # A scheduler that drops background work cannot satisfy this barrier.
        wanted = dict(zip(files, versions))
        wanted[self.edited] = 20
        deadline = time.monotonic() + 15
        while any(self.latest.get(uri) != version for uri, version in wanted.items()):
            self.assertLess(time.monotonic(), deadline, "background starvation")
            self.receive()
        send(frame("shutdown", request_id=999))
        while 999 not in self.seen:
            _, msg = self.receive()
        self.assertIsNone(msg["result"])
        send(frame("exit"))
        p99 = sorted(elapsed)[math.ceil(len(elapsed) * 0.99) - 1]
        print(f"{len(elapsed)} interactive requests, p99 {1000 * p99:.1f} ms")
        self.assertLess(p99, 0.75)


if __name__ == "__main__":
    if len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
        KOVA = Path(sys.argv.pop(1)).resolve()
    unittest.main()
