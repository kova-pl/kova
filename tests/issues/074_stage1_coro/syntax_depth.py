"""Generate deep inputs without checking large fixtures into the repository."""

import json
import os
from statistics import median
from pathlib import Path
import subprocess
import sys
import tempfile
import time


def check_worker(compiler, env, entry, inputs):
    # Measure requests on an initialized compiler, excluding process startup.
    with subprocess.Popen([compiler, "check", "--analysis-worker"], env=env,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as worker:
        def request(source):
            worker.stdin.write(json.dumps({"id": 1, "entry": str(entry),
                                           "overlays": {str(entry): source}}) + "\n")
            worker.stdin.flush()
            return json.loads(worker.stdout.readline())

        try:
            assert request("fn main() {}")["ok"]
            for kind in ("expression", "type", "block"):
                samples = []
                for _ in range(5):
                    start = time.perf_counter()
                    result = request(inputs[kind])
                    samples.append((time.perf_counter() - start) * 1000)
                    assert [d["code"] for d in result["diagnostics"]] == ["E0102"], result
                print(f"{kind} worker median: {median(samples):.2f} ms")
                assert median(samples) < 10, (kind, samples)
            assert request("fn main() {}")["ok"]
        finally:
            worker.stdin.close()
            worker.wait(timeout=5)


def check_lsp(compiler, env, uri, source):
    def frame(method, params=None, request_id=None):
        message = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        if request_id is not None:
            message["id"] = request_id
        body = json.dumps(message).encode()
        return f"Content-Length: {len(body)}\r\n\r\n".encode() + body

    session = b"".join([
        frame("initialize", {}, 1), frame("initialized", {}),
        frame("textDocument/didOpen", {"textDocument": {"uri": uri, "version": 1,
                                                        "languageId": "keel", "text": source}}),
        frame("textDocument/didChange", {"textDocument": {"uri": uri, "version": 2},
                                         "contentChanges": [{"text": "fn main() {}"}]}),
        frame("shutdown", request_id=2), frame("exit"),
    ])
    result = subprocess.run([compiler, "lsp"], input=session, env=env,
                            capture_output=True, check=True, timeout=10)
    data = result.stdout
    reports = []
    while data:
        header, data = data.split(b"\r\n\r\n", 1)
        length = int(header.split(b":", 1)[1])
        message = json.loads(data[:length])
        data = data[length:]
        if message.get("method") == "textDocument/publishDiagnostics":
            reports.append([d["code"] for d in message["params"]["diagnostics"]])
    assert reports == [["E0102"], []], reports


def main():
    root = Path(__file__).resolve().parents[3]
    compiler = Path(sys.argv[1] if len(sys.argv) > 1 else root / "build/keelc").resolve()
    env = {**os.environ, "KEEL_STD_DIR": str(root / "std")}
    deep = 10_000
    inputs = {
        "expression": "fn main() { let x = " + "(" * deep + "1" + ")" * deep + " }",
        "type": "fn main() { let x: " + "(" * deep + "i64" + ")" * deep + " = 1 }",
        "block": "fn main() { " + "{" * deep + "println(1)" + "}" * deep + " }",
        "pattern": "fn main() { match 1 { " + "(" * deep + "_" + ")" * deep + " => {} } }",
        "prefix": "fn main() { let x = " + "!" * deep + "true }",
        "type_prefix": "fn main() { let x: " + "*const " * deep + "i64 = 1 }",
        "else_if": "fn main() { if true {} " + "else if false {} " * deep + " }",
        "pattern_guard": "fn main() { match 1 { " + "(" * 300 + "_" + ")" * 300 + " => {} } }",
    }
    within_limit = "fn main() { let x = " + "(" * 200 + "1" + ")" * 200 + " }"
    with tempfile.TemporaryDirectory() as temp:
        for syntax_only in (False, True):
            flags = ["--syntax-only"] if syntax_only else []
            for name, source in {**inputs, "within_limit": within_limit}.items():
                path = Path(temp) / f"{name}.keel"
                path.write_text(source + "\n")
                started = time.perf_counter()
                result = subprocess.run(
                    [compiler, "check", path, "--format=json", *flags],
                    env=env, capture_output=True, text=True, timeout=5,
                )
                elapsed_ms = (time.perf_counter() - started) * 1000
                if name == "within_limit":
                    assert result.returncode == 0, (name, flags, result)
                    continue
                assert result.returncode == 1, (name, flags, result)
                diagnostics = json.loads(result.stdout)["diagnostics"]
                errors = [item for item in diagnostics if item["severity"] == "error"]
                assert [item["code"] for item in errors] == ["E0102"], (name, flags, errors)
                assert "maximum syntax nesting depth (256) exceeded" in errors[0]["message"]
                print(f"{name}{' (syntax only)' if syntax_only else ''}: {elapsed_ms:.1f} ms")
        entry = Path(temp) / "overlay.keel"
        entry.write_text("fn main() {}")
        check_worker(compiler, env, entry, inputs)
        check_lsp(compiler, env, entry.as_uri(), inputs["expression"])


if __name__ == "__main__":
    main()
