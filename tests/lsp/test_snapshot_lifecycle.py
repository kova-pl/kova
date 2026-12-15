#!/usr/bin/env python3
"""Exercise 32 semantic LSP requests across unsaved document versions.

Run: python3 tests/lsp/test_snapshot_lifecycle.py /path/to/kova
"""
import json
import subprocess
import sys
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


def run(kova):
    with tempfile.TemporaryDirectory(prefix="kova-lsp-snapshot-") as directory:
        path = Path(directory) / "unsaved file.kova"
        document = {"uri": path.as_uri()}
        messages = [frame("initialize", {}, 1), frame("initialized", {})]
        messages.append(frame("textDocument/didOpen", {"textDocument": {
            **document, "version": 1, "languageId": "kova",
            "text": "fn main() -> i64 { missing }\n",
        }}))
        expected = []
        for version in range(2, 10):
            name = "alpha" if version % 2 == 0 else "bravo"
            other = "bravo" if name == "alpha" else "alpha"
            source = f"fn {name}() -> i64 {{ 42 }}\nfn main() -> i64 {{ {name}() }}\n"
            messages.append(frame("textDocument/didChange", {
                "textDocument": {**document, "version": version},
                "contentChanges": [{"text": source}],
            }))
            position = {"line": 1, "character": 20}
            for method in ("hover", "documentSymbol", "completion", "definition"):
                request_id = 10 + len(expected)
                params = {"textDocument": document}
                if method != "documentSymbol":
                    params["position"] = position
                messages.append(frame("textDocument/" + method, params, request_id))
                expected.append((request_id, method, name, other, version))
        messages += [frame("shutdown", request_id=100), frame("exit")]
        process = subprocess.run([str(kova), "lsp"], input=b"".join(messages),
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180)
        assert process.returncode == 0, (process.returncode, process.stderr.decode(errors="replace"))
        result = replies(process.stdout)
        assert not path.exists(), "server wrote the unsaved document to disk"
        published = [m["params"] for m in result if m.get("method") == "textDocument/publishDiagnostics"]
        assert [p["version"] for p in published] == list(range(1, 10)), published
        assert any(d.get("code") == "E0201" for d in published[0]["diagnostics"]), published[0]
        for item in published[1:]:
            assert item["diagnostics"] == [], item
        by_id = {m["id"]: m for m in result if "id" in m}
        assert len(expected) == 32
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
        assert by_id[100]["result"] is None
    print("PASS: 32 semantic requests, 9 diagnostic versions, unsaved overlays")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(f"usage: {sys.argv[0]} /path/to/kova")
    run(Path(sys.argv[1]).resolve())
