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


def barrier(key):
    # Unknown methods are answered directly by the coordinator. Its response
    # fences earlier input without waiting for either worker to drain.
    return frame("test/revisionBarrier", request_id=key)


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

    def run_session(self, exercise):
        with tempfile.TemporaryDirectory(prefix="d4-lsp-") as workspace:
            root = Path(workspace).resolve()
            with subprocess.Popen([str(KOVA), "lsp"], cwd=root, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  env={**os.environ, "KOVA_LSP_REPLAY": "0"}) as proc:
                reader = threading.Thread(target=read_frames, args=(proc.stdout, self.incoming),
                                          daemon=True)
                reader.start()
                timer = threading.Timer(90, proc.kill)
                timer.start()
                try:
                    exercise(proc, root)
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
        self.expected = {}
        self.pending = {}

    def send(self, proc, *frames):
        start = time.monotonic()
        proc.stdin.write(b"".join(frames))
        proc.stdin.flush()
        return start

    def fence(self, key):
        while key not in self.seen:
            _, msg = self.receive()
            if "id" in msg:
                self.assertEqual(msg["id"], key)
                self.assertEqual(msg["error"]["code"], -32601)
        self.expected.update(self.pending)
        self.pending.clear()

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
            codes = tuple(d["code"] for d in params["diagnostics"])
            # Before the barrier the previous revision can still be on the
            # wire. Afterwards only the newly acknowledged state is legal.
            self.assertIn((version, codes), (self.expected.get(uri), self.pending.get(uri)), params)
            self.latest[uri] = version
        return when, msg

    def test_importer_freshness(self):
        self.run_session(self.exercise_importer)

    def test_importer_freshness_without_capabilities(self):
        self.run_session(lambda proc, root: self.exercise_importer(proc, root, False))

    def exercise_importer(self, proc, root, capabilities=True):
        dep = (root / "helper.kova").as_uri()
        app = (root / "main.kova").as_uri()
        good = "package helper\npub fn val() -> i64 { return 42 }\n"
        bad = 'package helper\npub fn val() -> String { return "oops" }\n'
        src = "package app\nimport helper\nfn main() -> i64 { return val() }\n"
        # Keep analysis of the unchanged importer in flight across the edit.
        src += "".join(f"fn work{i}() -> i64 {{ return {i} }}\n" for i in range(400))
        params = {"rootUri": root.as_uri()}
        if capabilities:
            params["capabilities"] = {}
        self.send(proc, frame("initialize", params, 1))
        self.assertEqual(self.receive()[1]["id"], 1)
        self.expected = {dep: (1, ()), app: (1, ())}
        self.send(proc, frame("initialized"), opened(dep, good), opened(app, src))
        while len(self.latest) < 2:
            self.receive()

        for version in range(2, 14):
            broken = version % 2 == 0
            self.pending = {dep: (version, ()), app: (1, ("E0202",) if broken else ())}
            self.send(proc, change(dep, version, bad if broken else good), barrier(version))
            self.fence(version)
            # Race the next edit against a background importer on some turns.
            # On full turns require fresh publications from both documents.
            waiting = {dep} if version % 4 in (0, 3) else {dep, app}
            while waiting:
                _, msg = self.receive()
                waiting.discard(msg["params"]["uri"])
        self.send(proc, frame("shutdown", request_id=999))
        while 999 not in self.seen:
            self.receive()
        self.send(proc, frame("exit"))

    def test_background_burst(self):
        self.run_session(self.exercise)

    def exercise(self, proc, root):
        def send(*frames):
            return self.send(proc, *frames)

        active = (root / "main.kova").as_uri()
        self.edited = (root / "edited.kova").as_uri()
        query = {"textDocument": {"uri": active}, "position": {"line": 1, "character": 21}}
        source = "fn answer() -> i64 { 42 }\nfn main() -> i64 { answer() }\n"
        send(frame("initialize", {"capabilities": {}, "rootUri": root.as_uri()}, 1))
        self.assertEqual(self.receive()[1]["id"], 1)
        self.expected = {active: (1, ()), self.edited: (1, ())}
        send(frame("initialized"), opened(active, source), opened(self.edited, "package edited\n"))
        while self.edited not in self.latest:
            self.receive()

        # The expensive first change can already be executing when the
        # replacements arrive. Every intermediate source is broken.
        broken = "package edited\n" + "".join(
            f"fn slow{i}() -> i64 {{ missing }}\n" for i in range(600))
        self.pending[self.edited] = (20, ())
        send(change(self.edited, 2, broken),
             *(change(self.edited, i, "package edited\nfn f() -> i64 { missing }\n")
               for i in range(3, 20)),
             change(self.edited, 20, "package edited\nfn fixed() -> i64 { 42 }\n"), barrier("fixed"))
        self.fence("fixed")

        files = [(root / f"lib{i}.kova").as_uri() for i in range(16)]
        sources = [f"package lib{i}\n" + "".join(
            f"pub fn f{j}() -> i64 {{ {j} }}\n" for j in range(32)) for i in range(len(files))]
        self.expected.update({uri: (1, ()) for uri in files})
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

        # Drain setup, then measure only between each batch's revision
        # barrier and its final interactive reply. Never pause for analysis.
        while any(self.latest.get(uri) != version for uri, (version, _) in self.expected.items()):
            self.receive()
        progress = set()
        background_uris = set()
        elapsed = []
        # Four foreground dispatches per turn used to consume the shared
        # scheduler's background slot while the analysis worker was busy.
        methods = ("hover", "definition", "completion", "documentSymbol")
        versions = [1] * len(files)
        for batch in range(144):
            changes = []
            changed = set()
            for index in range(batch % 4, len(files), 4):
                versions[index] += 1
                changed.add(files[index])
                self.pending[files[index]] = (versions[index], ())
                changes.append(change(files[index], versions[index],
                                      sources[index] + f"// edit {batch} λ\n"))
            requests = {10 + len(methods) * batch + n: name for n, name in enumerate(methods)}
            marker = f"batch-{batch}"
            start = send(*changes, barrier(marker),
                         *(frame("textDocument/" + name, query, key)
                           for key, name in requests.items()))
            self.fence(marker)
            while requests:
                when, msg = self.receive()
                if "id" not in msg:
                    uri = msg["params"]["uri"]
                    if uri not in changed:
                        progress.add(batch)
                        background_uris.add(uri)
                    continue
                name = requests.pop(msg["id"])
                elapsed.append(when - start)
                result = msg["result"]
                if name == "hover":
                    self.assertIn("answer", result["contents"]["value"])
                elif name == "definition":
                    self.assertEqual(result["uri"], active)
                    self.assertEqual(result["range"]["start"]["line"], 0)
                elif name == "completion":
                    self.assertIn("answer", [entry["label"] for entry in result])
                else:
                    self.assertIn("answer", [entry["name"] for entry in result])
            if (batch + 1) % 24 == 0:
                window = f"batches {batch - 23}..{batch}"
                self.assertGreaterEqual(len(progress), 3, f"background starvation in {window}")
                self.assertGreaterEqual(len(background_uris), 3, f"sweep stalled in {window}")
                progress.clear()
                background_uris.clear()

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
