"""Run the recorded rename requests and assert their responses in both transports."""

from io import BytesIO
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures"
SERVER = HERE.parents[2] / "tools/lsp/rename/server.py"


def substitute(value, files):
    if isinstance(value, str):
        if value.startswith("@TEXT:"):
            return (FIXTURES / value[6:]).read_bytes().decode("utf-8")
        for marker, path in files.items():
            value = value.replace(marker, path.as_uri())
        return value
    if isinstance(value, dict):
        return {substitute(k, files): substitute(v, files) for k, v in value.items()}
    if isinstance(value, list):
        return [substitute(item, files) for item in value]
    return value


def input_messages(path, files):
    for line in path.read_text(encoding="utf-8").splitlines():
        if line == "@MALFORMED@":
            yield b'{"jsonrpc":"2.0",'
        else:
            yield json.dumps(substitute(json.loads(line), files), ensure_ascii=False).encode("utf-8")


def frame(message):
    return f"Content-Length: {len(message)}\r\n\r\n".encode("ascii") + message


def read_framed(data):
    stream = BytesIO(data)
    while header := stream.readline():
        assert header.startswith(b"Content-Length: "), header
        length = int(header.split(b":", 1)[1])
        assert stream.readline() == b"\r\n"
        message = stream.read(length)
        assert len(message) == length
        yield json.loads(message)


def compare(actual, expected):
    assert len(actual) == len(expected), (actual, expected)
    for reply, wanted in zip(actual, expected):
        if "error" in wanted:
            assert reply.keys() == wanted.keys(), reply
            assert reply["error"]["code"] == wanted["error"]["code"], (reply, wanted)
            assert wanted["error"]["message"] in reply["error"]["message"], (reply, wanted)
            wanted["error"]["message"] = reply["error"]["message"]
        assert reply == wanted, (reply, wanted)
        choices = reply.get("result") or {}
        if "changes" in choices:
            assert list(choices["changes"]) == sorted(choices["changes"]), reply
            check_edit_order(choices["changes"].values())
        if "documentChanges" in choices:
            check_edit_order(change["edits"] for change in choices["documentChanges"] if "edits" in change)


def check_edit_order(edit_groups):
    for edits in edit_groups:
        previous = (-1, -1)
        for edit in edits:
            start, end = (tuple(edit["range"][point][key] for key in ("line", "character"))
                          for point in ("start", "end"))
            assert previous <= start < end, edits
            previous = end


def snapshot(root):
    return {path.relative_to(root): (path.read_bytes(), path.stat().st_mode)
            for path in root.rglob("*.kova") if path.is_file()}


def main():
    with TemporaryDirectory(prefix=".rename-transcript-", dir=HERE) as directory:
        sandbox = Path(directory).resolve()
        for folder in ("workspace", "outside", "second"):
            shutil.copytree(FIXTURES / folder, sandbox / folder)
        root = sandbox / "workspace"
        outside = sandbox / "outside"
        second = sandbox / "second"
        (root / "outside.kova").symlink_to(outside / "outside.kova")
        for client in (outside, second):
            (client / "model.kova").symlink_to(root / "model.kova")
        (root / "readonly.kova").chmod(0o444)
        files = {"@ROOT@": root, "@OUTSIDE@": outside, "@SECOND@": second}
        disk_before = snapshot(sandbox)
        for transcript in sorted(FIXTURES.glob("*.requests.jsonl")):
            expected_path = transcript.with_name(transcript.name.replace(".requests.", ".responses."))
            payloads = list(input_messages(transcript, files))
            for framed in (False, True):
                requests = b"".join(frame(p) for p in payloads) if framed else b"\n".join(payloads) + b"\n"
                result = subprocess.run([sys.executable, "-B", str(SERVER)], input=requests,
                                        capture_output=True, timeout=30)
                assert result.returncode == 0 and not result.stderr, (result.returncode, result.stderr)
                replies = list(read_framed(result.stdout)) if framed else list(map(json.loads, result.stdout.splitlines()))
                expected = [json.loads(r) for r in input_messages(expected_path, files)]
                try:
                    compare(replies, expected)
                    assert snapshot(sandbox) == disk_before, "rename changed files on disk"
                except AssertionError as error:
                    raise AssertionError(f"{transcript.name}, framed={framed}: {error}") from error
                print(f"PASS {transcript.stem} ({'Content-Length' if framed else 'JSON lines'})")


if __name__ == "__main__":
    main()
