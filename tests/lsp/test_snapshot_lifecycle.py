#!/usr/bin/env python3
"""Exercise semantic LSP requests across unsaved document versions.

Run: python3 tests/lsp/test_snapshot_lifecycle.py /path/to/kova [--versions 250]
"""
import argparse
import json
import subprocess
import tempfile
from io import BytesIO
from pathlib import Path


def frame(method, params=None, request_id=None):
    message = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        message["params"] = params
    if request_id is not None:
        message["id"] = request_id
    body = json.dumps(message, ensure_ascii=False).encode("utf-8")
    return f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body


def replies(data):
    stream = BytesIO(data)
    result = []
    while header := stream.readline():
        assert header.startswith(b"Content-Length: "), header
        length = int(header.split(b":", 1)[1])
        assert stream.readline() == b"\r\n"
        body = stream.read(length)
        assert len(body) == length, "truncated LSP response"
        result.append(json.loads(body))
    return result


def check_new_import(kova):
    """A previously unresolved import can appear without an overlay edit."""
    import threading

    with tempfile.TemporaryDirectory(prefix="kova-lsp-import-") as directory:
        root = Path(directory).resolve()
        path = root / "main.kova"
        source = "import leaf.{value}\nfn main() -> i64 { return value() }\n"
        path.write_text(source)
        doc = {"uri": path.as_uri()}
        with subprocess.Popen([str(kova), "lsp"], cwd=root, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE) as server:
            timer = threading.Timer(30, server.kill)
            timer.start()
            try:
                def request(messages):
                    server.stdin.write(b"".join(messages))
                    server.stdin.flush()
                    header = server.stdout.readline()
                    assert header.startswith(b"Content-Length: "), header
                    assert server.stdout.readline() == b"\r\n"
                    return json.loads(server.stdout.read(int(header.split(b":")[1])))

                request([frame("initialize", {}, 1)])
                before = request([frame("initialized", {}), frame("textDocument/didOpen", {
                    "textDocument": {**doc, "version": 1, "languageId": "kova", "text": source},
                })])
                assert any(d["code"] == "E0151" for d in before["params"]["diagnostics"]), before
                leaf = root / "leaf.kova"
                leaf.write_text("package leaf\npub fn value() -> i64 { return 42 }\n")
                after = request([frame("textDocument/definition", {
                    "textDocument": doc, "position": {"line": 1, "character": 27},
                }, 2)])
                assert after["result"] and after["result"]["uri"] == leaf.as_uri(), after
                request([frame("shutdown", request_id=3)])
                server.communicate(frame("exit"), timeout=10)
                assert server.returncode == 0
            finally:
                timer.cancel()
                if server.poll() is None:
                    server.kill()


def run(kova, versions=8):
    check_new_import(kova)
    with tempfile.TemporaryDirectory(prefix="kova-lsp-snapshot-") as directory:
        path = Path(directory) / "unsaved file.kova"
        document = {"uri": path.as_uri()}
        messages = [frame("initialize", {}, 1), frame("initialized", {})]
        messages.append(frame("textDocument/didOpen", {"textDocument": {
            **document, "version": 1, "languageId": "kova",
            "text": "fn main() -> i64 { missing }\n",
        }}))
        expected = []
        for version in range(2, versions + 2):
            name = "alpha" if version % 2 == 0 else "bravo"
            other = "bravo" if name == "alpha" else "alpha"
            source = f"fn {name}() -> i64 {{ 42 }}\nfn main() -> i64 {{ {name}() }}\n"
            messages.append(frame("textDocument/didChange", {
                "textDocument": {**document, "version": version},
                "contentChanges": [{"text": source}],
            }))
            if version == 2:
                # Stdio reads at most 4 KiB at once. Assembling this one
                # notification therefore crosses the 8 MiB scratch budget
                # with an incomplete frame AND an unsaved overlay still live.
                # Subsequent requests must see both the URI and document text.
                messages.append(frame("$/scratch", {"padding": "x" * (512 * 1024)}))
            position = {"line": 1, "character": 20}
            for method in ("hover", "documentSymbol", "completion", "definition"):
                request_id = 10 + len(expected)
                params = {"textDocument": document}
                if method != "documentSymbol":
                    params["position"] = position
                messages.append(frame("textDocument/" + method, params, request_id))
                expected.append((request_id, method, name, other, version))
        shutdown = len(expected) + 10
        messages += [frame("shutdown", request_id=shutdown), frame("exit")]
        process = subprocess.run([str(kova), "lsp"], input=b"".join(messages),
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180)
        assert process.returncode == 0, (process.returncode, process.stderr.decode(errors="replace"))
        result = replies(process.stdout)
        assert not path.exists(), "server wrote the unsaved document to disk"
        published = [m["params"] for m in result if m.get("method") == "textDocument/publishDiagnostics"]
        assert [p["version"] for p in published] == list(range(1, versions + 2)), published
        assert any(d.get("code") == "E0201" for d in published[0]["diagnostics"]), published[0]
        for item in published[1:]:
            assert item["diagnostics"] == [], item
        by_id = {m["id"]: m for m in result if "id" in m}
        assert len(expected) == 4 * versions
        for request_id, method, name, other, version in expected:
            response = by_id[request_id]
            assert "error" not in response, (version, method, response)
            payload = response["result"]
            if method == "hover":
                assert name in payload["contents"]["value"], (version, payload)
            elif method == "documentSymbol":
                names = [symbol["name"] for symbol in payload]
                assert name in names and other not in names, (version, names)
            elif method == "completion":
                labels = [item["label"] for item in payload]
                assert name in labels and other not in labels, (version, labels)
            else:
                assert payload["uri"] == document["uri"] and payload["range"]["start"]["line"] == 0, (version, payload)
        assert by_id[shutdown]["result"] is None
    print(f"PASS: {len(expected)} semantic requests, {len(published)} diagnostic versions, unsaved overlays")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("--versions", type=int, default=8)
    args = parser.parse_args()
    if args.versions < 1:
        parser.error("--versions must be positive")
    run(args.compiler.resolve(), args.versions)
