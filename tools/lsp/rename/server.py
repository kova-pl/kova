#!/usr/bin/env python3
"""Keel/Kovar semantic rename over JSON-RPC stdio."""

import json
import sys

if __name__ == "__main__":
    sys.dont_write_bytecode = True

from engine import Rename, Workspace
from source import InvalidParams, Source, file_path


MAX_FRAME = 64 * 1024 * 1024
MAX_HEADER = 8192


class FramingError(ValueError):
    pass


def read_message(stream):
    while True:
        line = stream.readline(MAX_FRAME + 1)
        if not line or line.strip():
            break
    if not line:
        return None
    first = line.lower()
    if not first.startswith((b"content-length:", b"content-type:")):
        if len(line) > MAX_FRAME:
            raise FramingError("message exceeds the size limit")
        return line, False
    length = None
    total = 0
    while line not in (b"\r\n", b"\n"):
        total += len(line)
        key, colon, value = line.partition(b":")
        if not colon or total > MAX_HEADER:
            raise FramingError("invalid Content-Length frame header")
        if key.lower() == b"content-length":
            value = value.strip()
            if length is not None or not value.isdigit() or len(value) > 10:
                raise FramingError("invalid Content-Length")
            length = int(value)
        line = stream.readline(MAX_HEADER + 1)
    if length is None or length > MAX_FRAME:
        raise FramingError("missing or out-of-range Content-Length")
    payload = stream.read(length)
    if len(payload) != length:
        raise FramingError("incomplete Content-Length frame")
    return payload, True


def send(stream, message, framed):
    payload = json.dumps(message, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("ascii")
    if framed:
        stream.write(f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii") + payload)
    else:
        stream.write(payload + b"\n")
    stream.flush()


def error_response(request_id, code, message):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def object_value(value, field):
    if not isinstance(value, dict):
        raise InvalidParams(f"{field} must be an object")
    return value


def source_value(text):
    if not isinstance(text, str) or "\0" in text:
        raise InvalidParams("text must be a string without NUL bytes")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError as error:
        raise InvalidParams("text must contain valid Unicode") from error
    return Source(text)


def document_version(document):
    version = document.get("version")
    if type(version) is not int:
        raise InvalidParams("document version must be an integer")
    return version


class Server:
    def __init__(self):
        self.initialized = False
        self.shutdown = False
        self.roots = set()
        self.documents = {}
        self.allow_file_rename = False

    def initialize(self, params):
        if self.initialized:
            raise InvalidParams("server was already initialized")
        folders = params.get("workspaceFolders")
        roots = set()
        if folders is not None:
            if not isinstance(folders, list):
                raise InvalidParams("workspaceFolders must be an array or null")
            roots.update(file_path(object_value(folder, "workspace folder").get("uri")) for folder in folders)
        if params.get("rootUri") is not None:
            roots.add(file_path(params["rootUri"]))
        if any(not root.is_dir() for root in roots):
            raise InvalidParams("workspace roots must be existing directories")
        capabilities = object_value(params.get("capabilities", {}), "capabilities")
        workspace = object_value(capabilities.get("workspace", {}), "workspace capabilities")
        workspace_edit = object_value(workspace.get("workspaceEdit", {}), "workspaceEdit capabilities")
        operations = workspace_edit.get("resourceOperations", [])
        if not isinstance(operations, list):
            raise InvalidParams("resourceOperations must be an array")
        self.allow_file_rename = workspace_edit.get("documentChanges") is True and "rename" in operations
        self.roots = roots
        self.initialized = True
        return {"capabilities": {"positionEncoding": "utf-16",
                                 "textDocumentSync": {"openClose": True, "change": 2},
                                 "renameProvider": {"prepareProvider": True}},
                "serverInfo": {"name": "keel-rename"}}

    def change(self, path, document, params):
        version = document_version(document)
        current = self.documents.get(path)
        if current is None or version <= current[0]:
            raise InvalidParams("didChange requires an open document and a newer version")
        changes = params.get("contentChanges")
        if not isinstance(changes, list) or not changes:
            raise InvalidParams("contentChanges must be a nonempty array")
        source = current[1]
        for change in changes:
            change = object_value(change, "content change")
            replacement = source_value(change.get("text"))
            if "range" in change:
                span = object_value(change["range"], "change range")
                start, end = source.offset(span.get("start")), source.offset(span.get("end"))
                if end < start:
                    raise InvalidParams("change range ends before it starts")
                source = Source(source.text[:start] + replacement.text + source.text[end:])
            else:
                source = replacement
        self.documents[path] = (version, source)

    def request(self, method, params):
        document = object_value(params.get("textDocument"), "textDocument")
        path = file_path(document.get("uri"))
        if method == "textDocument/didOpen":
            self.documents[path] = (document_version(document), source_value(document.get("text")))
        elif method == "textDocument/didChange":
            self.change(path, document, params)
        elif method == "textDocument/didClose":
            self.documents.pop(path, None)
        else:
            workspace = Workspace(self.roots, {path: value[1] for path, value in self.documents.items()})
            rename = Rename(workspace, path, params.get("position"))
            if method == "textDocument/prepareRename":
                return rename.prepare()
            result = rename.rename(params.get("newName"), self.allow_file_rename)
            for change in result.get("documentChanges", ()):
                if "textDocument" in change:
                    opened = self.documents.get(file_path(change["textDocument"]["uri"]))
                    if opened:
                        change["textDocument"]["version"] = opened[0]
            return result
        return None

    def dispatch(self, message):
        if (not isinstance(message, dict) or message.get("jsonrpc") != "2.0"
                or not isinstance(message.get("method"), str) or not message["method"]
                or type(message.get("id")) not in (int, str, type(None))):
            return error_response(None, -32600, "Invalid Request"), False
        method, request_id = message["method"], message.get("id")
        request = "id" in message
        if method == "exit" and not request:
            return None, True
        notifications = {"textDocument/didOpen", "textDocument/didChange", "textDocument/didClose"}
        requests = {"textDocument/prepareRename", "textDocument/rename"}
        try:
            if method == "initialize" and request and not self.shutdown:
                result = self.initialize(object_value(message.get("params", {}), "params"))
            elif not self.initialized:
                return (error_response(request_id, -32002, "Server not initialized") if request else None), False
            elif self.shutdown:
                return (error_response(request_id, -32600, "Server is shut down") if request else None), False
            elif method == "shutdown" and request:
                self.shutdown = True
                result = None
            elif method in (requests if request else notifications):
                result = self.request(method, object_value(message.get("params"), "params"))
            else:
                return (error_response(request_id, -32601, "Method not found") if request else None), False
        except InvalidParams as error:
            return (error_response(request_id, -32602, str(error)) if request else None), False
        except RecursionError:
            return (error_response(request_id, -32602, "source or parameters are nested too deeply") if request else None), False
        except (OSError, RuntimeError) as error:
            return (error_response(request_id, -32603, f"source analysis failed: {error}") if request else None), False
        return ({"jsonrpc": "2.0", "id": request_id, "result": result} if request else None), False


def invalid_constant(value):
    raise ValueError(f"invalid JSON constant {value}")


def run(stdin, stdout):
    server = Server()
    while True:
        try:
            frame = read_message(stdin)
        except FramingError as error:
            send(stdout, error_response(None, -32700, str(error)), True)
            break
        if frame is None:
            break
        payload, framed = frame
        try:
            message = json.loads(payload.decode("utf-8"), parse_constant=invalid_constant)
        except (ValueError, RecursionError):
            send(stdout, error_response(None, -32700, "Parse error"), framed)
            continue
        reply, done = server.dispatch(message)
        if reply is not None:
            send(stdout, reply, framed)
        if done:
            break
    return 0 if server.shutdown else 1


if __name__ == "__main__":
    raise SystemExit(run(sys.stdin.buffer, sys.stdout.buffer))
