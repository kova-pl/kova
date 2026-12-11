"""Replay the LSP fixtures and apply selected edits to compiler test inputs."""

import json
from pathlib import Path
import re
import subprocess
import sys


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
SERVER = [sys.executable, "-B", "-m", "tools.lsp.actions"]
HEADER = re.compile(rb"Content-Length: ([0-9]+)\r\n\r\n")


def frame(body):
    return b"Content-Length: %d\r\n\r\n" % len(body) + body


def framed_messages(output):
    offset = 0
    while offset < len(output):
        header = HEADER.match(output, offset)
        if header is None:
            raise AssertionError(f"invalid response framing at byte {offset}")
        end = header.end() + int(header[1])
        if end > len(output):
            raise AssertionError("truncated response")
        yield json.loads(output[header.end():end])
        offset = end


def run_server(transport, data):
    command = SERVER + (["--jsonl"] if transport == "jsonl" else [])
    completed = subprocess.run(command, cwd=ROOT, input=data, capture_output=True, timeout=30)
    if completed.stderr:
        raise AssertionError(completed.stderr.decode("utf-8"))
    return completed


def replay(requests, transport):
    payloads = requests.read_bytes().splitlines()
    if transport == "jsonl":
        # Include a blank line to exercise transcript whitespace handling.
        wire = b"\n" + b"\n".join(payloads) + b"\n"
    else:
        wire = b"".join(map(frame, payloads))
    completed = run_server(transport, wire)
    completed.check_returncode()
    if transport == "jsonl":
        actual = [json.loads(line) for line in completed.stdout.splitlines()]
    else:
        actual = list(framed_messages(completed.stdout))

    expected_path = requests.with_name(requests.name.replace(".requests.", ".responses."))
    expected = [json.loads(line) for line in expected_path.read_bytes().splitlines()]
    for index, (want, got) in enumerate(zip(expected, actual), 1):
        if got != want:
            raise AssertionError(
                f"{requests.name} ({transport}), response {index}\n"
                f"expected {json.dumps(want, ensure_ascii=False, sort_keys=True)}\n"
                f"got      {json.dumps(got, ensure_ascii=False, sort_keys=True)}"
            )
    if len(actual) != len(expected):
        raise AssertionError(
            f"{requests.name} ({transport}): expected {len(expected)} responses, got {len(actual)}"
        )
    return {message["id"]: message["result"] for message in actual if "result" in message}


def check_invalid_frames():
    for wire in (b"Content-Length: 9\r\n\r\n{}", b"Content-Length: invalid\r\n\r\n",
                 b"Content-Length: 1\r\nContent-Length: 1\r\n\r\n{}"):
        completed = run_server("framed", wire)
        replies = list(framed_messages(completed.stdout))
        assert completed.returncode == 1
        assert replies == [{"jsonrpc": "2.0", "id": None,
                            "error": {"code": -32700, "message": "Invalid message framing"}}]


def apply_edits(source, edits):
    line_starts = [0] + [match.end() for match in re.finditer(r"\r\n|\r|\n", source)]

    def offset(position):
        number = position["line"]
        start = line_starts[number]
        end = line_starts[number + 1] if number + 1 < len(line_starts) else len(source)
        line = source[start:end].rstrip("\r\n").encode("utf-16-le")
        width = 2 * position["character"]
        assert width <= len(line)
        return start + len(line[:width].decode("utf-16-le"))

    ranges = sorted((offset(edit["range"]["start"]), offset(edit["range"]["end"]), edit["newText"])
                    for edit in edits)
    for (_, previous_end, _), (start, _, _) in zip(ranges, ranges[1:]):
        assert previous_end <= start, "overlapping edits"
    for start, end, replacement in reversed(ranges):
        source = source[:start] + replacement + source[end:]
    return source


def opened_texts(transcript):
    texts = {}
    for line in transcript.read_bytes().splitlines():
        request = json.loads(line)
        if request["method"] == "textDocument/didOpen":
            document = request["params"]["textDocument"]
            texts.setdefault(document["uri"], document["text"])
    return texts


def compiler_inputs(scratch, transcript, responses):
    texts = opened_texts(transcript)
    uri = "file:///workspace/fixture.kova"
    source = texts[uri]
    edits = []
    for action in responses["document-wide"] + responses["extract"]:
        edits.extend(action["edit"]["changes"][uri])
    edited = apply_edits(source, edits)
    assert "let _unused = 7\n" in edited
    assert "let extracted = 1 + 2\n    let result: i64 = extracted\n" in edited
    assert "import std.math\n" in edited and "import std.time" not in edited
    (scratch / "edited.kova").write_text(edited, encoding="utf-8")

    organization, = (action for action in responses["all-kinds"]
                     if action["kind"] == "source.organizeImports")
    organized = apply_edits(source, organization["edit"]["changes"][uri])
    assert organized == (HERE / "fixture.kova").read_text(encoding="utf-8")

    for response, filename in (("repair", "repair.kova"), ("missing-punctuation", "missing.kova")):
        uri = "file:///workspace/" + filename
        edits = [edit for action in responses[response] for edit in action["edit"]["changes"][uri]]
        (scratch / filename).write_text(apply_edits(texts[uri], edits), encoding="utf-8")


def check_unicode_edits(responses, transcript):
    initial = next(iter(opened_texts(transcript).values()))
    before = responses["resolve-before-change"]["edit"]["documentChanges"]
    after = responses["resolve-after-change"]["edit"]["documentChanges"]
    assert apply_edits(initial, before[0]["edits"]) == initial.replace("let idle", "let _idle")
    changed = initial.replace("é😀", "中").replace("idle = 1", "idle = 2")
    assert apply_edits(changed, after[0]["edits"]) == changed.replace("let idle", "let _idle")


def check_shadowing_edits(scratch, transcript, responses):
    uri = "file:///workspace/shadowing.kova"
    source = opened_texts(transcript)[uri]
    edits = [edit for key in ("make-outer-mutable", "stage0-typo")
             for action in responses[key] for edit in action["edit"]["changes"][uri]]
    repaired = apply_edits(source, edits)
    assert repaired == source.replace("let count = 1", "let mut count = 1").replace("coutn", "count")
    (scratch / "shadowing.kova").write_text(repaired, encoding="utf-8")


def main(scratch):
    directory = HERE / "transcripts"
    for requests in sorted(directory.glob("*.requests.jsonl")):
        for transport in ("framed", "jsonl"):
            responses = replay(requests, transport)
        if requests.name == "actions.requests.jsonl":
            compiler_inputs(scratch, requests, responses)
        if requests.name == "regressions.requests.jsonl":
            check_shadowing_edits(scratch, requests, responses)
        if requests.name == "resolve.requests.jsonl":
            check_unicode_edits(responses, requests)
        print(f"passed {requests.name} in both transports")
    check_invalid_frames()


if __name__ == "__main__":
    main(Path(sys.argv[1]))
