"""Replay checked JSON-RPC transcripts over both transports."""

import difflib
import io
import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Timer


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


def message_bytes(record, transport):
    payload = (json.dumps(record["send"], ensure_ascii=False) if "send" in record else record["raw"]).encode("utf-8")
    if transport == "lines":
        return payload + b"\n"
    return (b"Content-Type: application/vscode-jsonrpc; charset=utf-8\r\n"
            + f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii") + payload)


def read_response(stream, transport):
    header = stream.readline()
    assert header, "server closed stdout before sending an expected response"
    if transport == "lines":
        return json.loads(header)
    name, length = header.rstrip(b"\r\n").split(b": ")
    assert name == b"Content-Length", header
    assert stream.readline() == b"\r\n"
    payload = stream.read(int(length))
    assert len(payload) == int(length), payload
    return json.loads(payload)


def command(compiler, mode):
    return [sys.executable, "-B", SERVER, "--compiler", compiler, "--transport", mode]


def check(compiler, fixture, transport, mode):
    with TemporaryDirectory(prefix="keel-inlay-replay-") as workspace:
        root = Path(workspace).resolve()
        records = [expand(json.loads(line), root.as_uri()) for line in fixture.read_text().splitlines()]
        expected, actual, written = [], [], {}
        with subprocess.Popen(command(compiler, mode), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as process:
            timeout = Timer(60, process.kill)
            timeout.start()
            try:
                for record in records:
                    if "write" in record:
                        path = root / record["write"]["path"]
                        path.parent.mkdir(parents=True, exist_ok=True)
                        written[path] = record["write"]["text"].encode("utf-8")
                        path.write_bytes(written[path])
                    elif "expect" in record:
                        expected.append(record["expect"])
                        actual.append(read_response(process.stdout, transport))
                    else:
                        process.stdin.write(message_bytes(record, transport))
                        process.stdin.flush()
                process.stdin.close()
                assert not process.stdout.read(), "unexpected response after the end of the transcript"
                stderr = process.stderr.read()
                assert process.wait() == 0 and not stderr, stderr
            finally:
                timeout.cancel()
                if process.poll() is None:
                    process.kill()
        if actual != expected:
            describe = lambda value: json.dumps(value, sort_keys=True, indent=2).splitlines()
            diff = difflib.unified_diff(describe(expected), describe(actual), "expected", "actual", lineterm="")
            raise AssertionError(f"{fixture.name} ({transport}, {mode})\n" + "\n".join(diff))
        files = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
        assert files == written, "analysis changed files in the workspace"


def main():
    compiler = sys.argv[1]
    fixtures = sorted(HERE.glob("*.jsonl"))
    assert fixtures, "missing transcripts"
    for fixture in fixtures:
        for transport, mode in (("lines", "lines"), ("stdio", "stdio"), ("stdio", "auto"), ("lines", "auto")):
            check(compiler, fixture, transport, mode)
    for wire in (b"Content-Length: 10\r\nContent-Length: 10\r\n\r\n{}", b"Content-Length: 10\r\n\r\n{}"):
        malformed = subprocess.run(command(compiler, "stdio"), input=wire, capture_output=True, timeout=60)
        assert malformed.returncode == 1 and not malformed.stderr, malformed
        output = io.BytesIO(malformed.stdout)
        assert read_response(output, "stdio") == {
            "jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Invalid JSON-RPC framing"},
        }
        assert not output.read()
    print(f"Passed {len(fixtures)} transcripts on both transports and framing error checks.")


if __name__ == "__main__":
    main()
