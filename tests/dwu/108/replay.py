"""Replay checked JSON-RPC transcripts over both transports."""

import difflib
import io
import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
SERVER = HERE.parents[2] / "tools" / "lsp" / "inlay" / "server.py"


def expand(value, uri):
    if isinstance(value, str):
        return value.replace("${workspace}", uri).replace("${localhost}", uri.replace("file://", "file://localhost"))
    if isinstance(value, list):
        return [expand(item, uri) for item in value]
    if isinstance(value, dict):
        if "$source" in value:
            return (HERE / value["$source"]).read_bytes().decode("utf-8")
        return {key: expand(item, uri) for key, item in value.items()}
    return value


def input_bytes(records, transport):
    inputs = []
    for record in records:
        if "send" in record:
            payload = json.dumps(record["send"], ensure_ascii=False).encode("utf-8")
        elif "raw" in record:
            payload = record["raw"].encode("utf-8")
        else:
            continue
        if transport == "lines":
            inputs.append(payload + b"\n")
        else:
            inputs.append(
                b"Content-Type: application/vscode-jsonrpc; charset=utf-8\r\n"
                + f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii") + payload
            )
    return b"".join(inputs)


def responses(data, transport):
    if transport == "lines":
        return [json.loads(line) for line in data.splitlines()]
    messages = []
    stream = io.BytesIO(data)
    while (header := stream.readline()):
        name, length = header.rstrip(b"\r\n").split(b": ")
        assert name == b"Content-Length", header
        assert stream.readline() == b"\r\n"
        payload = stream.read(int(length))
        assert len(payload) == int(length), payload
        messages.append(json.loads(payload.decode("utf-8")))
    return messages


def run(compiler, wire, mode):
    return subprocess.run(
        [sys.executable, "-B", SERVER, "--compiler", compiler, "--transport", mode],
        input=wire, capture_output=True, timeout=60,
    )


def check(compiler, fixture, transport, mode):
    with TemporaryDirectory(prefix="keel-inlay-replay-") as workspace:
        root = Path(workspace).resolve()
        records = [expand(json.loads(line), root.as_uri()) for line in fixture.read_text().splitlines()]
        expected = [record["expect"] for record in records if "expect" in record]
        process = run(compiler, input_bytes(records, transport), mode)
        assert process.returncode == 0 and not process.stderr, process
        actual = responses(process.stdout, transport)
        if actual != expected:
            describe = lambda value: json.dumps(value, sort_keys=True, indent=2).splitlines()
            diff = difflib.unified_diff(describe(expected), describe(actual), "expected", "actual", lineterm="")
            raise AssertionError(f"{fixture.name} ({transport}, {mode})\n" + "\n".join(diff))
        assert not list(root.iterdir()), "analysis wrote an open buffer to the workspace"


def main():
    compiler = sys.argv[1]
    fixtures = sorted(HERE.glob("*.jsonl"))
    assert fixtures, "missing transcripts"
    for fixture in fixtures:
        for transport, mode in (("lines", "lines"), ("stdio", "stdio"), ("stdio", "auto"), ("lines", "auto")):
            check(compiler, fixture, transport, mode)
    for wire in (b"Content-Length: 10\r\nContent-Length: 10\r\n\r\n{}", b"Content-Length: 10\r\n\r\n{}"):
        malformed = run(compiler, wire, "stdio")
        assert malformed.returncode == 1 and not malformed.stderr, malformed
        assert responses(malformed.stdout, "stdio") == [{
            "jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Invalid JSON-RPC framing"},
        }]
    print(f"Passed {len(fixtures)} transcripts on both transports and framing error checks.")


if __name__ == "__main__":
    main()
