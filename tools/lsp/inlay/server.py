#!/usr/bin/env python3
"""Standalone Keel inlay-hint LSP server and transcript driver."""

import argparse
import json
import os
import re
import shutil
import sys
from dataclasses import dataclass, fields
from pathlib import Path
from urllib.parse import unquote

sys.dont_write_bytecode = True

from compiler import AnalysisError, disk_stamp, snapshot
from engine import Options, hints
from source import Source, Tokens, position, range_positions, utf16_length


URI = re.compile(r"file://(?:localhost)?(/(?:[A-Za-z0-9._~!$&'()*+,;=:@/-]|%[0-9A-Fa-f]{2})*)")
MAX_MESSAGE = 64 * 1024 * 1024
MAX_HEADERS = 8192


class RpcError(Exception):
    def __init__(self, code, message):
        self.code = code
        self.message = message


def object_value(value, name):
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object")
    return value


def string_value(value, name):
    if not isinstance(value, str) or "\0" in value:
        raise ValueError(f"{name} must be a Unicode string without NULs")
    try:
        value.encode("utf-8")
    except UnicodeError as error:
        raise ValueError(f"{name} must be a Unicode string without NULs") from error
    return value


def file_path(value):
    uri = string_value(value, "uri")
    match = URI.fullmatch(uri)
    if not match:
        raise ValueError("uri must be a local file URI with valid percent escapes")
    try:
        decoded = unquote(match[1], errors="strict")
        if any(ord(char) < 32 or ord(char) == 127 for char in decoded):
            raise ValueError
        if os.name == "nt" and re.match(r"^/[A-Za-z]:/", decoded):
            decoded = decoded[1:]
        return Path(decoded).resolve()
    except (OSError, RuntimeError, ValueError) as error:
        raise ValueError("uri must name a valid local path") from error


def version(document):
    value = document.get("version")
    if type(value) is not int or not -(2**31) <= value < 2**31:
        raise ValueError("version must be an integer")
    return value


def document_id(params):
    document = object_value(params.get("textDocument"), "textDocument")
    path = file_path(document.get("uri"))
    try:
        if path == path.parent or path.is_dir():
            raise ValueError("document uri must name a file")
    except OSError as error:
        raise ValueError("document uri must name a valid local path") from error
    return path, document


@dataclass
class CachedHints:
    revision: int
    items: list
    dependencies: dict


@dataclass
class Document:
    source: Source
    version: int
    analysis: CachedHints | None = None


class Server:
    def __init__(self, compiler):
        self.compiler = compiler
        self.options = Options()
        self.workspace = None
        self.defer_tooltip = False
        self.documents = {}
        self.initialized = False
        self.shutdown = False
        self.exit = False
        self.revision = 0

    def initialize(self, raw_params):
        params = object_value(raw_params, "params")
        options = params.get("initializationOptions")
        options = {} if options is None else object_value(options, "initializationOptions")
        settings = {key.name: options[key.name] for key in fields(Options) if key.name in options}
        if any(type(value) is not bool for value in settings.values()):
            raise ValueError("inlay hint options must be booleans")

        capabilities = object_value(params.get("capabilities", {}), "capabilities")
        text_document = object_value(capabilities.get("textDocument", {}), "textDocument capabilities")
        inlay = object_value(text_document.get("inlayHint", {}), "inlayHint capabilities")
        resolve = object_value(inlay.get("resolveSupport", {}), "inlayHint resolveSupport")
        properties = resolve.get("properties", [])
        if not isinstance(properties, list) or any(not isinstance(prop, str) for prop in properties):
            raise ValueError("resolveSupport properties must be an array of strings")

        workspace = file_path(params["rootUri"]) if params.get("rootUri") is not None else None
        if params.get("workspaceFolders") is not None:
            folders = params["workspaceFolders"]
            if not isinstance(folders, list):
                raise ValueError("workspaceFolders must be an array")
            paths = [file_path(object_value(folder, "workspace folder").get("uri")) for folder in folders]
            if workspace is None and paths:
                workspace = paths[0]

        self.workspace = workspace
        self.defer_tooltip = "tooltip" in properties
        self.options = Options(**settings)
        self.initialized = True
        return {
            "capabilities": {
                "positionEncoding": "utf-16",
                "textDocumentSync": {"openClose": True, "change": 2},
                "inlayHintProvider": {"resolveProvider": True},
            },
            "serverInfo": {"name": "keel-inlay"},
        }

    def update(self, path, document):
        if document is None:
            del self.documents[path]
        else:
            self.documents[path] = document
        self.revision += 1
        # Another open buffer can supply declarations for this document.
        for opened in self.documents.values():
            opened.analysis = None

    def cached_hints(self, document):
        cached = document.analysis
        if cached is not None and any(disk_stamp(path) != stamp for path, stamp in cached.dependencies.items()):
            self.revision += 1
            document.analysis = None
        return document.analysis

    def notification(self, method, raw_params):
        if method not in ("textDocument/didOpen", "textDocument/didChange", "textDocument/didClose"):
            return
        params = object_value(raw_params, "params")
        path, document = document_id(params)
        current = self.documents.get(path)
        if method == "textDocument/didOpen":
            if current is not None:
                raise ValueError("document is already open")
            if "languageId" in document:
                string_value(document["languageId"], "languageId")
            self.update(path, Document(Source(string_value(document.get("text"), "text")), version(document)))
        elif method == "textDocument/didClose":
            if current is not None:
                self.update(path, None)
        elif current is not None:
            new_version = version(document)
            if new_version <= current.version:
                return
            changes = params.get("contentChanges")
            if not isinstance(changes, list) or not changes:
                raise ValueError("contentChanges must be a nonempty array")
            source = current.source
            for change in changes:
                object_value(change, "content change")
                text = string_value(change.get("text"), "text")
                if "range" in change:
                    start, end = source.offsets(range_positions(change["range"]))
                    length = change.get("rangeLength")
                    if "rangeLength" in change and (
                        type(length) is not int or length != utf16_length(source.text[start:end])
                    ):
                        raise ValueError("rangeLength does not match the changed text")
                    text = source.text[:start] + text + source.text[end:]
                source = Source(text)
            self.update(path, Document(source, new_version))

    def render(self, path, source, hint, revision):
        line, character = source.point(hint.offset)
        item = {
            "position": {"line": line, "character": character},
            "label": hint.label,
            "kind": hint.kind,
            "paddingLeft": hint.padding_left,
            "paddingRight": hint.padding_right,
            "data": {"uri": path.as_uri(), "revision": revision},
        }
        if not self.defer_tooltip:
            item["tooltip"] = hint.tooltip
        return item

    def inlay_hints(self, raw_params):
        params = object_value(raw_params, "params")
        path, _ = document_id(params)
        points = range_positions(params.get("range"))
        document = self.documents.get(path)
        if document is None:
            return []
        start, end = document.source.offsets(points)
        if start == end:
            return []
        cached = self.cached_hints(document)
        if cached is None:
            tokens = Tokens(document.source.text)
            overlays = {opened: buffer.source.text for opened, buffer in self.documents.items()}
            report, functions, dependencies = snapshot(self.compiler, path, self.workspace, overlays, tokens)
            cached = CachedHints(self.revision, hints(tokens, report, functions, self.options), dependencies)
            document.analysis = cached
        return [self.render(path, document.source, hint, cached.revision)
                for hint in cached.items if start <= hint.offset < end]

    def resolve_hint(self, raw_params):
        item = object_value(raw_params, "inlay hint")
        point = position(item.get("position"))
        label = string_value(item.get("label"), "label")
        kind = item.get("kind")
        if not label or type(kind) is not int or kind not in (1, 2):
            raise ValueError("hint must have a nonempty label and a valid kind")
        for name in ("paddingLeft", "paddingRight"):
            if name in item and type(item[name]) is not bool:
                raise ValueError(f"{name} must be a boolean")
        data = object_value(item.get("data"), "inlay hint data")
        path = file_path(data.get("uri"))
        revision = data.get("revision")
        if type(revision) is not int or revision < 1:
            raise ValueError("hint revision must be a positive integer")
        document = self.documents.get(path)
        cached = self.cached_hints(document) if document else None
        if cached is None or revision != cached.revision:
            raise RpcError(-32801, "Document changed since the hint was computed")
        offset = document.source.offset(point)
        for hint in cached.items:
            if hint.key() == (offset, kind, label):
                return {**item, "tooltip": hint.tooltip}
        raise ValueError("hint was not produced for this document")

    def dispatch(self, message):
        if (not isinstance(message, dict) or message.get("jsonrpc") != "2.0"
                or not isinstance(message.get("method"), str) or not message["method"]
                or type(message.get("id")) not in (type(None), str, int)):
            return error(None, -32600, "Invalid Request")

        method = message["method"]
        request = "id" in message
        identifier = message.get("id")
        params = message.get("params")
        if method == "exit" and not request:
            self.exit = True
            return None

        try:
            if method == "initialize" and request and not self.initialized:
                result = self.initialize(params)
            elif not self.initialized:
                raise RpcError(-32002, "Server not initialized")
            elif self.shutdown:
                raise RpcError(-32600, "Server shut down")
            elif not request:
                self.notification(method, params)
                return None
            elif method == "shutdown":
                if params is not None and params != {}:
                    raise ValueError("shutdown takes no parameters")
                self.shutdown = True
                result = None
            elif method == "textDocument/inlayHint":
                result = self.inlay_hints(params)
            elif method == "inlayHint/resolve":
                result = self.resolve_hint(params)
            else:
                raise RpcError(-32601, "Method not found")
        except ValueError as issue:
            return error(identifier, -32602, str(issue)) if request else None
        except RpcError as issue:
            return error(identifier, issue.code, issue.message) if request else None
        except AnalysisError as issue:
            return error(identifier, -32603, str(issue)) if request else None
        return {"jsonrpc": "2.0", "id": identifier, "result": result}


def error(identifier, code, message):
    return {"jsonrpc": "2.0", "id": identifier, "error": {"code": code, "message": message}}


def read_frame(stream, header):
    size = None
    remaining = MAX_HEADERS
    while header.rstrip(b"\r\n"):
        remaining -= len(header)
        name, colon, value = header.rstrip(b"\r\n").partition(b":")
        if remaining <= 0 or not colon or not re.fullmatch(rb"[A-Za-z0-9-]+", name):
            raise ValueError("invalid frame header")
        if name.lower() == b"content-length":
            value = value.strip()
            if size is not None or not re.fullmatch(rb"[0-9]{1,10}", value):
                raise ValueError("invalid content length")
            size = int(value)
        header = stream.readline(remaining + 1)
        if not header:
            raise ValueError("incomplete frame header")
    if size is None or size > MAX_MESSAGE:
        raise ValueError("missing or oversized content length")
    data = stream.read(size)
    if len(data) != size:
        raise ValueError("truncated frame")
    return data


def invalid_constant(value):
    raise ValueError(f"invalid JSON constant {value}")


def send(output, response, framed):
    payload = json.dumps(response, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("ascii")
    if framed:
        output.write(f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii"))
    output.write(payload if framed else payload + b"\n")
    output.flush()


def serve(server, stream, output, transport):
    framed = transport == "stdio"
    while not server.exit:
        limit = MAX_HEADERS if framed else MAX_MESSAGE
        line = stream.readline(limit + 1)
        if not line:
            break
        if transport == "auto" and not framed:
            framed = line.lower().startswith((b"content-length:", b"content-type:"))
        if not framed and not line.strip():
            continue
        try:
            if len(line) > limit:
                raise ValueError("input line too long")
            data = read_frame(stream, line) if framed else line
        except ValueError:
            send(output, error(None, -32700, "Invalid JSON-RPC framing"), framed)
            return 1
        try:
            message = json.loads(data.decode("utf-8"), parse_constant=invalid_constant)
        except (ValueError, RecursionError):
            response = error(None, -32700, "Parse error")
        else:
            response = server.dispatch(message)
        if response is not None:
            send(output, response, framed)
    return 0 if server.shutdown else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compiler", default=os.environ.get("KEELC"), help="path to a Stage-1 keelc")
    parser.add_argument("--transport", choices=("auto", "stdio", "lines"), default="auto")
    args = parser.parse_args()
    if args.compiler is None:
        local = Path(__file__).resolve().parents[3] / "build" / "keelc"
        reference = Path.home() / "code" / "keel" / "build" / "keelc"
        args.compiler = next(
            (str(path) for path in (local, reference) if os.access(path, os.X_OK)),
            "keelc",
        )
    compiler = shutil.which(args.compiler)
    if compiler is None:
        parser.error(f"Stage-1 compiler not found: {args.compiler}")
    return serve(Server(str(Path(compiler).resolve())), sys.stdin.buffer, sys.stdout.buffer, args.transport)


if __name__ == "__main__":
    sys.exit(main())
