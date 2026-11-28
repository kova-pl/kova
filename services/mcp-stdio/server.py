#!/usr/bin/env python3
"""Standalone stdio MCP binding for the Kovar compiler-query contract.

The process speaks newline-delimited JSON-RPC 2.0 on stdin/stdout.  It also
accepts LSP-style ``Content-Length`` frames for clients that prefer them.
Standard output is reserved exclusively for JSON-RPC records.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, BinaryIO

from engine import (
    OPERATIONS,
    SCHEMA_NAME,
    CompilerQueryEngine,
    OperationRecord,
    contract_dir_from_environment,
    load_json,
    select_schema_definitions,
)


SERVER_NAME = "keel-mcp-stdio"
SERVER_VERSION = "0.5.0"
IMPLEMENTATION_VERSION = "keel-mcp-stdio/0.5.0"
DEFAULT_PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS = (
    "2024-11-05",
    "2025-03-26",
    "2025-06-18",
    "2025-11-25",
)
MAX_FRAME_BYTES = 64 * 1024 * 1024
MAX_HEADER_BYTES = 16 * 1024
_REQUEST_ID_RE = re.compile(r"^req:[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_CANCELLATION_TOKEN_RE = re.compile(r"^ct:[0-9a-f]{32}$")


class FrameError(Exception):
    """A malformed or truncated stdio frame."""


class JsonRpcFault(Exception):
    """A JSON-RPC protocol error that must be reported on stdout."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON object key: {key}")
        result[key] = value
    return result


def _decode_json(raw: bytes) -> Any:
    def reject_constant(value: str) -> None:
        raise ValueError(f"non-finite JSON number: {value}")

    try:
        text = raw.decode("utf-8")
        return json.loads(
            text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=reject_constant,
        )
    except (UnicodeError, json.JSONDecodeError, ValueError) as error:
        raise FrameError(f"invalid JSON: {error}") from error


class StdioFrameReader:
    """Read newline or Content-Length framed messages from a binary stream."""

    def __init__(self, stream: BinaryIO) -> None:
        self.stream = stream

    def read_frame(self) -> bytes | None:
        while True:
            line = self.stream.readline(MAX_FRAME_BYTES + 1)
            if not line:
                return None
            if len(line) > MAX_FRAME_BYTES and not line.endswith(b"\n"):
                self._drain_line()
                raise FrameError("stdio frame exceeds the maximum size")
            if not line.endswith(b"\n") and len(line) >= MAX_FRAME_BYTES:
                self._drain_line()
                raise FrameError("stdio frame exceeds the maximum size")
            stripped = line.rstrip(b"\r\n")
            if not stripped.strip():
                continue
            if stripped.lower().startswith(b"content-length:"):
                return self._read_content_length_frame(stripped)
            return stripped

    def _read_content_length_frame(self, first_header: bytes) -> bytes:
        headers = [first_header]
        used = len(first_header) + 2
        while True:
            line = self.stream.readline(MAX_HEADER_BYTES + 1)
            if not line:
                raise FrameError("truncated Content-Length headers")
            used += len(line)
            if len(line) > MAX_HEADER_BYTES or used > MAX_HEADER_BYTES:
                self._drain_headers()
                raise FrameError("Content-Length headers are too large")
            if line in (b"\r\n", b"\n"):
                break
            headers.append(line.rstrip(b"\r\n"))

        lengths: list[str] = []
        for header in headers:
            if b":" not in header:
                raise FrameError("malformed stdio header")
            name, value = header.split(b":", 1)
            if name.strip().lower() == b"content-length":
                try:
                    lengths.append(value.strip().decode("ascii", "strict"))
                except UnicodeDecodeError as error:
                    raise FrameError("invalid Content-Length header") from error
        if len(lengths) != 1:
            raise FrameError("expected exactly one Content-Length header")
        try:
            length = int(lengths[0], 10)
        except ValueError as error:
            raise FrameError("invalid Content-Length header") from error
        if length < 0 or length > MAX_FRAME_BYTES:
            raise FrameError("Content-Length is outside the supported range")
        chunks: list[bytes] = []
        remaining = length
        while remaining:
            chunk = self.stream.read(remaining)
            if not chunk:
                raise FrameError("truncated Content-Length body")
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _drain_line(self) -> None:
        while True:
            chunk = self.stream.readline(MAX_HEADER_BYTES)
            if not chunk or chunk.endswith(b"\n"):
                return

    def _drain_headers(self) -> None:
        while True:
            line = self.stream.readline(MAX_HEADER_BYTES)
            if not line or line in (b"\r\n", b"\n"):
                return


def _valid_jsonrpc_id(value: Any) -> bool:
    if value is None or isinstance(value, str):
        return True
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _rpc_key(value: Any) -> tuple[str, Any] | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        return ("str", value)
    if isinstance(value, int):
        return ("int", value)
    if isinstance(value, float):
        return ("float", value)
    if value is None:
        return ("null", None)
    return None


class McpServer:
    """JSON-RPC dispatcher and MCP tool binding."""

    def __init__(
        self,
        contract_dir: Path,
        *,
        cancel_window_ms: int = 100,
        max_workers: int = 8,
        log_level: str = "error",
    ) -> None:
        self.contract_dir = contract_dir
        self.log_level = log_level
        self.engine = CompilerQueryEngine(
            contract_dir,
            cancel_window_ms=cancel_window_ms,
            logger=self._log,
        )
        self.manifest = load_json(
            contract_dir / "schema" / "mcp-tools.v1.json"
        )
        if self.manifest.get("schema") != "kovar.compiler-query.mcp-tools.v1":
            raise RuntimeError("invalid MCP tool catalog schema marker")
        tools = self.manifest.get("tools")
        if not isinstance(tools, list) or [
            tool.get("name") for tool in tools if isinstance(tool, dict)
        ] != list(OPERATIONS):
            raise RuntimeError("MCP tool catalog must contain the seven v1 operations")
        self.tool_by_name = {tool["name"]: tool for tool in tools}
        self.tool_names = frozenset(self.tool_by_name)
        input_defs = select_schema_definitions(
            self.engine.schema,
            ["request_envelope"],
        )
        self.tool_entries = [
            self._tool_entry(tool, input_defs) for tool in tools
        ]
        self.executor = ThreadPoolExecutor(
            max_workers=max(1, max_workers),
            thread_name_prefix="keel-mcp",
        )
        self.output_lock = threading.Lock()
        self.rpc_lock = threading.Lock()
        self.rpc_to_query_request: dict[tuple[str, Any], str] = {}
        self.unknown_tool_counter = 0
        self.initialize_received = False
        self.initialized = False
        self.closed = False
        self.shutdown_complete = False
        self.exit_requested = False
        self.out_stream: BinaryIO | None = None

    # -- logging -----------------------------------------------------------

    def _log(self, message: str) -> None:
        if self.log_level == "debug":
            print(f"{SERVER_NAME}: {message}", file=sys.stderr, flush=True)

    def _log_exception(self, message: str) -> None:
        print(f"{SERVER_NAME}: {message}", file=sys.stderr, flush=True)
        traceback.print_exc(file=sys.stderr)
        sys.stderr.flush()

    # -- MCP descriptions --------------------------------------------------

    def _tool_entry(
        self,
        tool: dict[str, Any],
        input_defs: dict[str, Any],
    ) -> dict[str, Any]:
        name = tool["name"]
        input_schema = {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "$id": f"https://kovar.dev/mcp-tools/v1/{name}.input.schema.json",
            "title": f"compiler-query {name} request",
            "type": "object",
            "$defs": input_defs,
            "allOf": [
                {"$ref": "#/$defs/request_envelope"},
                {
                    "type": "object",
                    "properties": {"op": {"const": name}},
                    "required": ["op"],
                },
            ],
        }
        return {
            "name": name,
            "summary": tool["summary"],
            "description": tool["summary"],
            "request_schema": tool["request_schema"],
            "result_schema": tool["result_schema"],
            "cancellable": tool["cancellable"],
            "idempotent": tool["idempotent"],
            "inputSchema": input_schema,
            "annotations": {
                "title": f"compiler-query {name}",
                "readOnlyHint": name in {"diagnostics", "hover_or_symbols"},
                "idempotentHint": tool["idempotent"],
                "openWorldHint": False,
            },
        }

    def _initialize_result(self, params: dict[str, Any]) -> dict[str, Any]:
        requested = params.get("protocolVersion")
        protocol_version = (
            requested
            if isinstance(requested, str)
            and requested in SUPPORTED_PROTOCOL_VERSIONS
            else DEFAULT_PROTOCOL_VERSION
        )
        compiler_query = {
            "schema": SCHEMA_NAME,
            "schema_major": 1,
            "schema_minor": 0,
            "operations": list(OPERATIONS),
            "implementation_version": IMPLEMENTATION_VERSION,
            "tool_names": list(OPERATIONS),
        }
        return {
            "protocolVersion": protocol_version,
            "capabilities": {
                "tools": {"listChanged": False},
                "experimental": {"kovar.compiler-query": compiler_query},
            },
            "serverInfo": {
                "name": SERVER_NAME,
                "version": SERVER_VERSION,
            },
            "instructions": (
                "Kovar compiler-query v1. Pass a complete "
                "kovar.compiler-query.v1 request envelope as each tool's "
                "arguments object; each tool result is the matching result "
                "envelope."
            ),
            "compilerQuery": compiler_query,
            "schema": SCHEMA_NAME,
            "schema_major": 1,
            "schema_minor": 0,
            "operations": list(OPERATIONS),
            "implementation_version": IMPLEMENTATION_VERSION,
        }

    def _tools_list_result(self) -> dict[str, Any]:
        return {
            "tools": copy.deepcopy(self.tool_entries),
            "schema": self.manifest["schema"],
            "protocol": self.manifest["protocol"],
            "envelope_schema": self.manifest["envelope_schema"],
            "error_codes": copy.deepcopy(self.manifest["error_codes"]),
            "toolCatalog": copy.deepcopy(self.manifest),
        }

    # -- JSON-RPC responses ------------------------------------------------

    @staticmethod
    def _success(request_id: Any, result: Any) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    @staticmethod
    def _rpc_error(
        request_id: Any,
        code: int,
        message: str,
        data: Any = None,
    ) -> dict[str, Any]:
        error: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            error["data"] = data
        return {"jsonrpc": "2.0", "id": request_id, "error": error}

    # -- dispatch ----------------------------------------------------------

    def handle_message(
        self,
        message: Any,
        *,
        async_mode: bool,
    ) -> dict[str, Any] | None:
        if not isinstance(message, dict):
            return self._rpc_error(None, -32600, "Invalid Request")
        request_id = message.get("id")
        has_id = "id" in message
        if has_id and not _valid_jsonrpc_id(request_id):
            return self._rpc_error(None, -32600, "Invalid Request")
        if message.get("jsonrpc") != "2.0":
            return self._rpc_error(None, -32600, "Invalid Request")
        method = message.get("method")
        if not isinstance(method, str):
            return self._rpc_error(None, -32600, "Invalid Request")
        params = message.get("params", {})
        if params is None:
            params = {}
        if not isinstance(params, dict):
            if has_id:
                return self._rpc_error(request_id, -32602, "Invalid params")
            return None

        try:
            if method == "initialize":
                if not has_id:
                    return None
                self.initialize_received = True
                return self._success(request_id, self._initialize_result(params))
            if method == "notifications/initialized":
                if self.initialize_received:
                    self.initialized = True
                else:
                    self._log(
                        "ignoring notifications/initialized before initialize"
                    )
                return self._success(request_id, {}) if has_id else None
            if method == "ping":
                return self._success(request_id, {}) if has_id else None
            if method in {"tools/list", "tools/call"} and not self.initialized:
                if not has_id:
                    if method == "tools/call":
                        self._log("ignoring tools/call without a JSON-RPC id")
                    return None
                raise JsonRpcFault(-32002, "Server not initialized")
            if method == "tools/list":
                if not has_id:
                    return None
                return self._success(request_id, self._tools_list_result())
            if method == "tools/call":
                if not has_id:
                    self._log("ignoring tools/call without a JSON-RPC id")
                    return None
                return self._handle_tools_call(
                    request_id,
                    params,
                    async_mode=async_mode,
                )
            if method == "notifications/cancelled":
                self._handle_cancelled_notification(params)
                return self._success(request_id, {}) if has_id else None
            if method == "shutdown":
                return self._success(request_id, None) if has_id else None
            if method == "exit":
                self.exit_requested = True
                return None
            raise JsonRpcFault(-32601, "Method not found")
        except JsonRpcFault as error:
            if not has_id:
                return None
            return self._rpc_error(
                request_id,
                error.code,
                error.message,
                error.data,
            )
        except Exception as error:  # pragma: no cover - defensive boundary
            self._log_exception(f"unhandled JSON-RPC method error: {error}")
            if not has_id:
                return None
            return self._rpc_error(request_id, -32603, "Internal error")

    def _handle_tools_call(
        self,
        request_id: Any,
        params: dict[str, Any],
        *,
        async_mode: bool,
    ) -> dict[str, Any] | None:
        name = params.get("name")
        arguments = params.get("arguments", {})
        if not isinstance(name, str) or not name:
            raise JsonRpcFault(-32602, "Invalid params", "tool name")
        if not isinstance(arguments, dict):
            raise JsonRpcFault(-32602, "Invalid params", "tool arguments")

        if name not in self.tool_names:
            request = self._unknown_tool_request(name, arguments)
            result = self.engine.run_tool_call(request, delay_ms=0)
            return self._success(request_id, result)

        request = copy.deepcopy(arguments)
        if "op" not in request:
            request["op"] = name
        elif request.get("op") != name:
            requested_op = request.get("op")
            if (
                isinstance(requested_op, str)
                and requested_op not in self.tool_names
            ):
                result = self.engine.run_tool_call(request, delay_ms=0)
                return self._success(request_id, result)
            safe_request = copy.deepcopy(request)
            safe_request["op"] = name
            result = self.engine.request_error(
                safe_request,
                "E_INVALID_REQUEST",
                {"reason": "tool name does not match request op"},
            )
            return self._success(request_id, result)

        if async_mode and name != "cancel":
            outcome = self.engine.submit(request)
            if outcome.immediate is not None:
                return self._success(request_id, outcome.immediate)
            assert outcome.record is not None
            query_request_id = (
                request.get("request_id")
                if isinstance(request.get("request_id"), str)
                else None
            )
            key = _rpc_key(request_id)
            if key is not None and query_request_id is not None:
                with self.rpc_lock:
                    self.rpc_to_query_request[key] = query_request_id
            self.executor.submit(
                self._run_async_tool,
                request_id,
                key,
                outcome.record,
            )
            return None

        result = self.engine.run_tool_call(request, delay_ms=0)
        return self._success(request_id, result)

    def _run_async_tool(
        self,
        request_id: Any,
        rpc_key_value: tuple[str, Any] | None,
        record: OperationRecord,
    ) -> None:
        try:
            try:
                result = self.engine.run(record)
            except Exception as error:  # pragma: no cover - defensive boundary
                self._log_exception(f"tool execution failed: {error}")
                result = self.engine.internal_error(record.request)
                with self.engine.lock:
                    record.result = copy.deepcopy(result)
                    if record.state != "cancelled":
                        record.state = "completed"
        finally:
            if rpc_key_value is not None:
                with self.rpc_lock:
                    self.rpc_to_query_request.pop(rpc_key_value, None)
        if not self.closed:
            self._send(self._success(request_id, result))

    def _unknown_tool_request(
        self,
        name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        request_id = arguments.get("request_id")
        if not isinstance(request_id, str) or _REQUEST_ID_RE.fullmatch(
            request_id
        ) is None:
            self.unknown_tool_counter += 1
            request_id = f"req:unknown-tool-{self.unknown_tool_counter}"
        token = arguments.get("cancellation_token")
        if not isinstance(token, str) or _CANCELLATION_TOKEN_RE.fullmatch(
            token
        ) is None:
            token = "ct:00000000000000000000000000000000"
        payload = arguments.get("payload")
        if not isinstance(payload, dict):
            payload = {}
        return {
            "schema": SCHEMA_NAME,
            "schema_major": 1,
            "schema_minor": 0,
            "kind": "request",
            "request_id": request_id,
            "cancellation_token": token,
            "op": name,
            "payload": payload,
        }

    # -- cancellation notifications ---------------------------------------

    def _handle_cancelled_notification(self, params: dict[str, Any]) -> None:
        explicit_target = params.get("target_request_id")
        request_id = params.get("requestId")
        if explicit_target is None and request_id is None:
            self._log("notifications/cancelled is missing requestId")
            return

        token = None
        for key in (
            "target_cancellation_token",
            "cancellationToken",
            "cancellation_token",
        ):
            value = params.get(key)
            if value is not None:
                token = value
                break
        if token is not None and not isinstance(token, str):
            self._log("notifications/cancelled has an invalid cancellation token")
            return
        if (
            isinstance(token, str)
            and _CANCELLATION_TOKEN_RE.fullmatch(token) is None
        ):
            self._log("notifications/cancelled has an invalid cancellation token")
            return

        mapped = None
        if request_id is not None:
            key = _rpc_key(request_id)
            if key is not None:
                with self.rpc_lock:
                    mapped = self.rpc_to_query_request.get(key)

        if explicit_target is not None:
            target = explicit_target
            allow_tokenless = False
        elif mapped is not None:
            target = mapped
            allow_tokenless = True
        elif (
            isinstance(request_id, str)
            and _REQUEST_ID_RE.fullmatch(request_id) is not None
            and token is not None
        ):
            target = request_id
            allow_tokenless = False
        else:
            self._log(
                "notifications/cancelled requires a live JSON-RPC mapping "
                "or an authenticated compiler-query request id"
            )
            return

        if not isinstance(target, str) or not target:
            self._log("notifications/cancelled has an invalid request id")
            return
        if not allow_tokenless and token is None:
            self._log(
                "notifications/cancelled requires a cancellation token for "
                "compiler-query request ids"
            )
            return
        mode = params.get("mode", "preemptive")
        if mode not in {"cooperative", "preemptive"}:
            self._log("notifications/cancelled has an invalid mode")
            mode = "preemptive"
        self.engine.notify_cancelled(
            target,
            token,
            mode,
            allow_tokenless=allow_tokenless,
        )

    # -- transport loop ----------------------------------------------------

    def serve(self, in_stream: BinaryIO, out_stream: BinaryIO) -> int:
        self.out_stream = out_stream
        reader = StdioFrameReader(in_stream)
        try:
            while not self.exit_requested:
                try:
                    raw = reader.read_frame()
                except FrameError as error:
                    self._log(f"stdio frame error: {error}")
                    if not self._send(
                        self._rpc_error(None, -32700, "Parse error")
                    ):
                        break
                    continue
                if raw is None:
                    break
                try:
                    message = _decode_json(raw)
                except FrameError as error:
                    self._log(f"JSON parse error: {error}")
                    if not self._send(
                        self._rpc_error(None, -32700, "Parse error")
                    ):
                        break
                    continue

                if isinstance(message, list):
                    response = self._handle_batch(message)
                    if response is not None and not self._send(response):
                        break
                else:
                    response = self.handle_message(message, async_mode=True)
                    if response is not None and not self._send(response):
                        break
        finally:
            self.close()
        return 0

    def _handle_batch(self, batch: list[Any]) -> list[dict[str, Any]] | None:
        if not batch:
            return self._rpc_error(None, -32600, "Invalid Request")
        responses = []
        for message in batch:
            response = self.handle_message(message, async_mode=False)
            if response is not None:
                responses.append(response)
        return responses or None

    def _send(self, message: Any) -> bool:
        if self.closed or self.out_stream is None:
            return False
        try:
            data = json.dumps(
                message,
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            ).encode("utf-8") + b"\n"
        except (TypeError, ValueError) as error:
            self._log_exception(f"cannot serialize JSON-RPC response: {error}")
            return False
        try:
            with self.output_lock:
                self.out_stream.write(data)
                self.out_stream.flush()
            return True
        except (BrokenPipeError, OSError):
            self.closed = True
            return False

    def close(self) -> None:
        if self.shutdown_complete:
            return
        self.shutdown_complete = True
        self.executor.shutdown(wait=True, cancel_futures=False)
        self.closed = True


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Standalone stdio MCP server for Kovar compiler-query v1.",
    )
    parser.add_argument(
        "--contract-dir",
        type=Path,
        default=None,
        help="compiler-query contract directory",
    )
    parser.add_argument(
        "--cancel-window-ms",
        type=int,
        default=None,
        help="mock in-flight window used to linearize cancellation",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=None,
        help="maximum concurrent tool calls",
    )
    parser.add_argument(
        "--log-level",
        choices=("error", "debug"),
        default=os.environ.get("KEEL_MCP_LOG_LEVEL", "error"),
        help="stderr logging level",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"{SERVER_NAME} {SERVER_VERSION}",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    contract_dir = (
        args.contract_dir.expanduser().resolve()
        if args.contract_dir is not None
        else contract_dir_from_environment()
    )
    cancel_window_ms = (
        args.cancel_window_ms
        if args.cancel_window_ms is not None
        else int(os.environ.get("KEEL_MCP_CANCEL_WINDOW_MS", "100"))
    )
    workers = (
        args.workers
        if args.workers is not None
        else int(os.environ.get("KEEL_MCP_WORKERS", "8"))
    )
    try:
        server = McpServer(
            contract_dir,
            cancel_window_ms=cancel_window_ms,
            max_workers=workers,
            log_level=args.log_level,
        )
    except Exception as error:
        print(f"{SERVER_NAME}: startup failed: {error}", file=sys.stderr)
        return 2
    return server.serve(sys.stdin.buffer, sys.stdout.buffer)


if __name__ == "__main__":
    raise SystemExit(main())
