"""Run the Keel code action server over stdio."""

import argparse
import json
import math
import re
import sys

from .engine import canonical_json
from .server import Session


MAX_HEADER = 8192
MAX_MESSAGE = 64 * 1024 * 1024


class FramingError(ValueError):
    """A stdio message boundary could not be determined."""


def read_framed(stream):
    length = None
    remaining = MAX_HEADER
    while True:
        line = stream.readline(remaining + 1)
        if not line and remaining == MAX_HEADER:
            return None
        if not line.endswith(b"\n") or len(line) > remaining:
            raise FramingError
        remaining -= len(line)
        line = line.rstrip(b"\r\n")
        if not line:
            break
        name, colon, value = line.partition(b":")
        if not colon or not re.fullmatch(rb"[A-Za-z0-9-]+", name):
            raise FramingError
        if name.lower() == b"content-length":
            value = value.strip(b" \t")
            if length is not None or not re.fullmatch(rb"[0-9]{1,8}", value):
                raise FramingError
            length = int(value)
            if length > MAX_MESSAGE:
                raise FramingError
    if length is None:
        raise FramingError
    content = stream.read(length)
    if len(content) != length:
        raise FramingError
    return content


def read_line(stream):
    while True:
        line = stream.readline(MAX_MESSAGE + 1)
        if not line:
            return None
        if len(line) > MAX_MESSAGE:
            raise FramingError
        if line.strip():
            return line


def strict_json(payload):
    def object_pairs(pairs):
        result = {}
        for name, value in pairs:
            if name in result:
                raise ValueError("duplicate JSON property")
            result[name] = value
        return result

    def finite_number(text):
        number = float(text)
        if not math.isfinite(number):
            raise ValueError("invalid JSON number")
        return number

    result = json.loads(payload.decode("utf-8"), object_pairs_hook=object_pairs,
                        parse_float=finite_number, parse_constant=finite_number)
    remaining = [(result, 1)]
    while remaining:
        value, depth = remaining.pop()
        if depth > 100:
            raise ValueError("JSON nesting limit exceeded")
        if isinstance(value, (dict, list)):
            items = value.values() if isinstance(value, dict) else value
            remaining.extend((item, depth + 1) for item in items if isinstance(item, (dict, list)))
    return result


def serve(input_stream, output_stream, jsonl=False):
    session = Session()
    read = read_line if jsonl else read_framed

    def write(value):
        payload = canonical_json(value).encode("ascii")
        if jsonl:
            output_stream.write(payload + b"\n")
        else:
            output_stream.write(f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii"))
            output_stream.write(payload)
        output_stream.flush()

    while not session.exit:
        try:
            payload = read(input_stream)
        except FramingError:
            write(session.error(None, -32700, "Invalid message framing"))
            return 1
        if payload is None:
            break
        try:
            message = strict_json(payload)
        except (ValueError, RecursionError):
            write(session.error(None, -32700, "Parse error"))
            continue
        response = session.dispatch(message)
        if response is not None:
            write(response)
    return 0 if session.shutdown else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jsonl", action="store_true", help="read and write one JSON-RPC message per line")
    options = parser.parse_args()
    return serve(sys.stdin.buffer, sys.stdout.buffer, options.jsonl)


if __name__ == "__main__":
    sys.exit(main())
