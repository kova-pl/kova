#!/usr/bin/env python3
"""End-to-end tests for the standalone compiler-query MCP server."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
import traceback
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable, Iterator
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[3]
CONTRACT = ROOT / "contracts" / "compiler-query"
SCHEMA_PATH = CONTRACT / "schema" / "compiler-query.v1.schema.json"
TOOLS_PATH = CONTRACT / "schema" / "mcp-tools.v1.json"
SCENARIO_DIR = CONTRACT / "fixtures" / "scenarios"
SERVER = ROOT / "services" / "mcp-stdio" / "server.py"


def _load_reference():
    spec = importlib.util.spec_from_file_location(
        "compiler_query_contract_verify",
        CONTRACT / "verify.py",
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load compiler-query verify.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _load_engine():
    spec = importlib.util.spec_from_file_location(
        "keel_mcp_engine_under_test",
        ROOT / "services" / "mcp-stdio" / "engine.py",
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load mcp-stdio engine.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _load_server():
    spec = importlib.util.spec_from_file_location(
        "keel_mcp_server_under_test", SERVER
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load mcp-stdio server.py")
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {"engine": engine_module}):
        spec.loader.exec_module(module)
    return module


reference = _load_reference()
engine_module = _load_engine()
VALIDATOR = reference.SchemaValidator(reference.load_json(SCHEMA_PATH))
TOOL_MANIFEST = reference.load_json(TOOLS_PATH)


def fixture(name: str) -> dict[str, Any]:
    return reference.load_json(SCENARIO_DIR / f"{name}.json")


SCENARIOS = {
    path.stem: reference.load_json(path)
    for path in sorted(SCENARIO_DIR.glob("*.json"))
}


def token(number: int) -> str:
    return f"ct:{number:032x}"


def request(
    op: str,
    request_id: str,
    token_number: int,
    payload: dict[str, Any],
) -> dict[str, Any]:
    return {
        "schema": "kovar.compiler-query.v1",
        "schema_major": 1,
        "schema_minor": 0,
        "kind": "request",
        "request_id": request_id,
        "cancellation_token": token(token_number),
        "op": op,
        "payload": payload,
    }


def base_open_request(
    request_id: str = "req:test-open",
    token_number: int = 1,
    workspace_revision: int = 41,
) -> dict[str, Any]:
    return request(
        "open_snapshot",
        request_id,
        token_number,
        {
            "workspace_id": "ws-demo",
            "workspace_revision": workspace_revision,
            "target": {
                "triple": "aarch64-apple-darwin",
                "pointer_width": 64,
            },
            "options": {"profile": "debug", "features": ["preview"]},
        },
    )


def validate_result(result: Any) -> None:
    try:
        VALIDATOR.validate_def(result, "result_envelope", "$.result")
    except reference.CheckFailure as error:
        raise AssertionError(f"invalid compiler-query result: {error}") from error


def assert_equal(expected: Any, actual: Any) -> None:
    try:
        reference.compare_values(expected, actual)
    except reference.CheckFailure as error:
        raise AssertionError(str(error)) from error


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON object key: {key}")
        result[key] = value
    return result


class McpProcess:
    """Small independent JSON-RPC stdio client with asynchronous replies."""

    def __init__(
        self,
        *,
        cancel_window_ms: int = 0,
        extra_env: dict[str, str] | None = None,
    ) -> None:
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["KEEL_MCP_CANCEL_WINDOW_MS"] = str(cancel_window_ms)
        if extra_env:
            env.update(extra_env)
        self.process = subprocess.Popen(
            [sys.executable, "-B", str(SERVER)],
            cwd=ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            bufsize=0,
        )
        self.condition = threading.Condition()
        self.messages: list[Any] = []
        self.consumed: set[int] = set()
        self.raw_lines: list[bytes] = []
        self.invariant_errors: list[bytes] = []
        self.eof = False
        self.next_id = 1
        self.closed = False
        self.exit_code: int | None = None
        self.stderr = b""
        self.raw_stdout = b""
        self.reader = threading.Thread(
            target=self._read_responses,
            name="mcp-test-reader",
            daemon=True,
        )
        self.reader.start()

    def _read_responses(self) -> None:
        assert self.process.stdout is not None
        while True:
            line = self.process.stdout.readline()
            if not line:
                break
            with self.condition:
                self.raw_lines.append(line)
            try:
                message = json.loads(
                    line.decode("utf-8"),
                    object_pairs_hook=_reject_duplicate_keys,
                )
            except (UnicodeError, json.JSONDecodeError, ValueError):
                with self.condition:
                    self.invariant_errors.append(line)
                    self.condition.notify_all()
                continue
            with self.condition:
                self.messages.append(message)
                self.condition.notify_all()
        with self.condition:
            self.eof = True
            self.condition.notify_all()

    def send(self, message: Any) -> None:
        assert self.process.stdin is not None
        data = json.dumps(
            message,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8") + b"\n"
        self.send_raw(data)

    def send_raw(self, data: bytes) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(data)
        self.process.stdin.flush()

    def send_content_length(self, message: Any) -> None:
        body = json.dumps(
            message,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
        frame = (
            f"Content-Length: {len(body)}\r\n"
            "Content-Type: application/json\r\n\r\n"
        ).encode("ascii") + body
        self.send_raw(frame)

    def request_async(
        self,
        method: str,
        params: dict[str, Any],
        *,
        request_id: Any = None,
    ) -> Any:
        if request_id is None:
            request_id = self.next_id
            self.next_id += 1
        self.send(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
                "params": params,
            }
        )
        return request_id

    def request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        request_id = self.request_async(method, params)
        return self.wait_id(request_id, timeout=timeout)

    @staticmethod
    def _id_key(value: Any) -> tuple[str, Any]:
        if isinstance(value, bool):
            return ("bool", value)
        if isinstance(value, int):
            return ("int", value)
        if isinstance(value, str):
            return ("str", value)
        if value is None:
            return ("null", None)
        return ("other", repr(value))

    def wait_for(
        self,
        predicate: Callable[[Any], bool],
        *,
        timeout: float = 10.0,
    ) -> Any:
        deadline = time.monotonic() + timeout
        with self.condition:
            while True:
                if self.invariant_errors:
                    raise AssertionError(
                        "server wrote a non-JSON-RPC stdout line: "
                        f"{self.invariant_errors[0]!r}"
                    )
                for index, message in enumerate(self.messages):
                    if index in self.consumed:
                        continue
                    if predicate(message):
                        self.consumed.add(index)
                        return message
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("timed out waiting for a JSON-RPC response")
                if self.eof:
                    raise EOFError(
                        "MCP server closed stdout before the expected response"
                    )
                self.condition.wait(min(remaining, 0.1))

    def wait_id(self, request_id: Any, *, timeout: float = 10.0) -> dict[str, Any]:
        key = self._id_key(request_id)
        message = self.wait_for(
            lambda item: isinstance(item, dict)
            and "id" in item
            and self._id_key(item.get("id")) == key,
            timeout=timeout,
        )
        assert isinstance(message, dict)
        return message

    def wait_any_response(self, *, timeout: float = 10.0) -> Any:
        return self.wait_for(
            lambda item: isinstance(item, list)
            or (
                isinstance(item, dict)
                and "id" in item
                and ("result" in item or "error" in item)
            ),
            timeout=timeout,
        )

    def assert_no_new_message(self, delay: float = 0.15) -> None:
        with self.condition:
            before = len(self.messages)
            self.condition.wait(delay)
            if len(self.messages) != before:
                raise AssertionError(
                    "server emitted an unexpected message: "
                    f"{self.messages[before]!r}"
                )
            if self.invariant_errors:
                raise AssertionError("server polluted stdout")

    def initialize(self) -> dict[str, Any]:
        response = self.request(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "keel-v3-164-tests", "version": "1"},
            },
        )
        if "error" in response:
            raise AssertionError(f"initialize failed: {response['error']}")
        self.send(
            {
                "jsonrpc": "2.0",
                "method": "notifications/initialized",
                "params": {},
            }
        )
        return response["result"]

    def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        response = self.request(
            "tools/call",
            {"name": name, "arguments": arguments},
            timeout=timeout,
        )
        if "error" in response:
            raise AssertionError(
                f"tools/call {name!r} returned JSON-RPC error {response['error']}"
            )
        result = response["result"]
        validate_result(result)
        return result

    def close(self) -> tuple[int, bytes]:
        if self.closed:
            assert self.exit_code is not None
            return self.exit_code, self.stderr
        self.closed = True
        if self.process.stdin is not None:
            try:
                self.process.stdin.close()
            except (BrokenPipeError, OSError):
                pass
        try:
            self.exit_code = self.process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.exit_code = self.process.wait(timeout=2)
            raise AssertionError("MCP server did not exit after clean EOF")
        self.reader.join(timeout=2)
        if self.reader.is_alive():
            raise AssertionError("MCP stdout reader did not reach EOF")
        assert self.process.stderr is not None
        self.stderr = self.process.stderr.read()
        with self.condition:
            self.raw_stdout = b"".join(self.raw_lines)
        return self.exit_code, self.stderr

    def assert_clean_stdout(self) -> None:
        lines = self.raw_stdout.splitlines(keepends=True)
        for index, line in enumerate(lines):
            if not line.endswith(b"\n"):
                raise AssertionError(f"stdout line {index} is not newline terminated")
            if not line.strip():
                raise AssertionError(f"stdout line {index} is blank")
            try:
                message = json.loads(
                    line.decode("utf-8"),
                    object_pairs_hook=_reject_duplicate_keys,
                )
            except (UnicodeError, json.JSONDecodeError, ValueError) as error:
                raise AssertionError(
                    f"stdout line {index} is not JSON: {line!r}: {error}"
                ) from error
            records = message if isinstance(message, list) else [message]
            if not records:
                raise AssertionError(f"stdout line {index} contains an empty batch")
            for record in records:
                if not isinstance(record, dict) or record.get("jsonrpc") != "2.0":
                    raise AssertionError(
                        f"stdout line {index} is not a JSON-RPC 2.0 record: "
                        f"{record!r}"
                    )


def start_client(
    *,
    cancel_window_ms: int = 0,
    extra_env: dict[str, str] | None = None,
) -> McpProcess:
    return McpProcess(
        cancel_window_ms=cancel_window_ms,
        extra_env=extra_env,
    )


def finish(client: McpProcess) -> bytes:
    exit_code, stderr = client.close()
    if exit_code != 0:
        raise AssertionError(
            f"MCP server exited with {exit_code}; stderr={stderr.decode(errors='replace')}"
        )
    client.assert_clean_stdout()
    return stderr


def expect_jsonrpc_error(response: dict[str, Any], code: int) -> None:
    if "error" not in response:
        raise AssertionError(f"expected JSON-RPC error, got {response!r}")
    if response["error"].get("code") != code:
        raise AssertionError(
            f"expected JSON-RPC error code {code}, got {response['error']!r}"
        )


def scenario_calls(name: str) -> list[dict[str, Any]]:
    return [
        step
        for step in SCENARIOS[name]["steps"]
        if step["kind"] == "call"
    ]


def first_sample_requests() -> dict[str, dict[str, Any]]:
    samples: dict[str, dict[str, Any]] = {}
    for scenario in SCENARIOS.values():
        for step in scenario["steps"]:
            if step["kind"] == "call":
                samples.setdefault(step["request"]["op"], step["request"])
    return samples


def track_state(
    result: dict[str, Any],
    state: dict[str, Any],
) -> None:
    if result.get("status") != "ok":
        return
    op = result["op"]
    payload = result["payload"]
    if op == "open_snapshot":
        snapshot = payload["snapshot"]
        state["snapshots"].add(snapshot["snapshot_id"])
        state["workspace_revision"] = snapshot["workspace_revision"]
        state["head_revision"] = snapshot["revision"]
        state["head_snapshot_id"] = snapshot["snapshot_id"]
    elif op == "update_overlay":
        snapshot = payload["snapshot"]
        state["snapshots"].add(snapshot["snapshot_id"])
        state["head_revision"] = snapshot["revision"]
        state["head_snapshot_id"] = snapshot["snapshot_id"]
    elif op == "check" and payload["published"]:
        state["published_revision"] = result["published_revision"]
        state["published_snapshot_id"] = result["snapshot_id"]
    elif op == "diagnostics" and payload["is_current"]:
        state["published_revision"] = result["published_revision"]
        state["published_snapshot_id"] = result["snapshot_id"]


def check_scenario_assertions(
    step: dict[str, Any],
    state: dict[str, Any],
) -> None:
    mapping = {
        "workspace_revision": state.get("workspace_revision"),
        "head_revision": state.get("head_revision"),
        "head_snapshot_id": state.get("head_snapshot_id"),
        "published_revision": state.get("published_revision"),
        "published_snapshot_id": state.get("published_snapshot_id"),
        "snapshot_count": len(state["snapshots"]),
    }
    for key, expected in step.items():
        if key in {"kind", "request_states"}:
            continue
        actual = mapping.get(key)
        if actual != expected:
            raise AssertionError(
                f"scenario assertion {key}: expected {expected!r}, got {actual!r}"
            )
    if "request_states" in step:
        raise AssertionError(
            "sequential scenario replay cannot assert deferred request states"
        )


TESTS: list[Callable[[], None]] = []


def test(function: Callable[[], None]) -> Callable[[], None]:
    TESTS.append(function)
    return function


@test
def test_catalog_matches_contract_and_initializes() -> None:
    client = start_client()
    try:
        initialized = client.initialize()
        assert initialized["protocolVersion"] == "2025-06-18"
        assert initialized["schema"] == "kovar.compiler-query.v1"
        assert initialized["schema_major"] == 1
        assert initialized["schema_minor"] == 0
        assert initialized["operations"] == list(reference.OPS)
        assert initialized["implementation_version"]
        assert initialized["serverInfo"]["name"] == "keel-mcp-stdio"
        assert initialized["capabilities"]["tools"] == {"listChanged": False}

        ping = client.request("ping", {})
        assert ping.get("result") == {}

        client.assert_no_new_message(0.05)
        listing = client.request("tools/list", {})
        if "error" in listing:
            raise AssertionError(f"tools/list failed: {listing['error']}")
        catalog = listing["result"]
        assert catalog["toolCatalog"] == TOOL_MANIFEST
        assert catalog["schema"] == TOOL_MANIFEST["schema"]
        assert catalog["protocol"] == TOOL_MANIFEST["protocol"]
        assert catalog["envelope_schema"] == TOOL_MANIFEST["envelope_schema"]
        assert catalog["error_codes"] == TOOL_MANIFEST["error_codes"]
        assert [tool["name"] for tool in catalog["tools"]] == list(reference.OPS)
        assert len(catalog["tools"]) == 7

        contract_fields = (
            "name",
            "summary",
            "request_schema",
            "result_schema",
            "cancellable",
            "idempotent",
        )
        projections = []
        samples = first_sample_requests()
        for tool in catalog["tools"]:
            projection = {key: tool[key] for key in contract_fields}
            VALIDATOR.validate_def(projection, "tool_descriptor", "$.tool")
            projections.append(projection)
            assert tool["description"] == tool["summary"]
            assert tool["inputSchema"]["type"] == "object"
            if tool["name"] not in samples:
                raise AssertionError(f"no fixture sample for {tool['name']}")
            input_validator = reference.SchemaValidator(tool["inputSchema"])
            input_validator.validate(
                samples[tool["name"]],
                tool["inputSchema"],
                "$.arguments",
            )
        assert projections == TOOL_MANIFEST["tools"]
    finally:
        finish(client)


@test
def test_initialization_gates_tool_dispatch() -> None:
    client = start_client()
    try:
        preinit_request = base_open_request("req:preinit-open", 0x601)
        preinit_call = client.request_async(
            "tools/call",
            {"name": "open_snapshot", "arguments": preinit_request},
        )
        expect_jsonrpc_error(client.wait_id(preinit_call), -32002)

        preinit_list = client.request_async("tools/list", {})
        expect_jsonrpc_error(client.wait_id(preinit_list), -32002)

        client.initialize()
        opened = client.call_tool("open_snapshot", preinit_request)
        assert opened["status"] == "ok"
        assert opened["revision"] == 41
    finally:
        finish(client)


@test
def test_all_seven_tools_end_to_end() -> None:
    scenario = SCENARIOS["seven_op_happy_path"]
    calls = scenario["steps"][:8]
    client = start_client()
    called: set[str] = set()
    try:
        client.initialize()
        for step in calls:
            request_object = step["request"]
            result = client.call_tool(request_object["op"], request_object)
            assert_equal(step["expect"], result)
            called.add(request_object["op"])

        cancel_request = request(
            "cancel",
            "req:all-seven-cancel",
            0x30,
            {
                "target_request_id": "req:test-1",
                "target_cancellation_token": token(7),
                "mode": "cooperative",
            },
        )
        cancel_result = client.call_tool("cancel", cancel_request)
        assert cancel_result["status"] == "ok"
        assert cancel_result["payload"] == {
            "target_request_id": "req:test-1",
            "state": "too_late",
            "mode": "cooperative",
        }
        called.add("cancel")
        assert called == set(reference.OPS)
    finally:
        finish(client)


@test
def test_fixture_scenarios_replay_exactly() -> None:
    replayable = (
        "check_modes",
        "protocol_errors",
        "snapshot_isolation",
        "test_resolution",
        "workspace_reopen_monotonic",
        "seven_op_happy_path",
    )
    for name in replayable:
        client = start_client()
        state = {
            "snapshots": set(),
            "workspace_revision": 41,
            "head_revision": None,
            "head_snapshot_id": None,
            "published_revision": None,
            "published_snapshot_id": None,
        }
        replayed = 0
        try:
            client.initialize()
            for step in SCENARIOS[name]["steps"]:
                if step["kind"] == "defer":
                    break
                if step["kind"] == "deliver":
                    raise AssertionError(
                        f"{name}: deliver before defer in sequential replay"
                    )
                if step["kind"] == "call":
                    request_object = step["request"]
                    result = client.call_tool(
                        request_object["op"],
                        request_object,
                    )
                    assert_equal(step["expect"], result)
                    track_state(result, state)
                    replayed += 1
                elif step["kind"] == "assert":
                    check_scenario_assertions(step, state)
        finally:
            finish(client)
        print(f"  scenario {name}: {replayed} exact calls", flush=True)


@test
def test_cancellation_and_publication_linearization() -> None:
    client = start_client(cancel_window_ms=400)
    try:
        client.initialize()
        opened = client.call_tool("open_snapshot", base_open_request())
        snapshot_id = opened["snapshot_id"]
        assert opened["revision"] == 41

        def assert_notification_cannot_bypass_token(
            query_id: str,
            token_number: int,
            notification: dict[str, Any],
            cancel_id: str,
        ) -> None:
            check = request(
                "check",
                query_id,
                token_number,
                {
                    "snapshot_id": snapshot_id,
                    "revision": 41,
                    "mode": "full",
                    "publish": True,
                },
            )
            rpc_id = client.request_async(
                "tools/call",
                {"name": "check", "arguments": check},
            )
            client.send(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/cancelled",
                    "params": notification,
                }
            )
            cancel_call = request(
                "cancel",
                cancel_id,
                token_number + 1,
                {
                    "target_request_id": query_id,
                    "target_cancellation_token": token(token_number),
                    "mode": "preemptive",
                },
            )
            cancel_result = client.call_tool("cancel", cancel_call)
            assert cancel_result["payload"]["state"] == "cancelled"
            target_result = client.wait_id(rpc_id)["result"]
            validate_result(target_result)
            assert target_result["error"]["code"] == "E_CANCELLED"

        assert_notification_cannot_bypass_token(
            "req:notify-missing-token",
            0x120,
            {"target_request_id": "req:notify-missing-token"},
            "req:cancel-missing-token",
        )
        assert_notification_cannot_bypass_token(
            "req:notify-empty-token",
            0x122,
            {
                "target_request_id": "req:notify-empty-token",
                "target_cancellation_token": "",
            },
            "req:cancel-empty-token",
        )
        assert_notification_cannot_bypass_token(
            "req:notify-direct-id",
            0x124,
            {"requestId": "req:notify-direct-id"},
            "req:cancel-direct-id",
        )

        # MCP-standard notification uses the JSON-RPC request id.
        cancelled_check = request(
            "check",
            "req:notify-cancel-check",
            0x101,
            {
                "snapshot_id": snapshot_id,
                "revision": 41,
                "mode": "full",
                "publish": True,
            },
        )
        rpc_id = client.request_async(
            "tools/call",
            {"name": "check", "arguments": cancelled_check},
        )
        client.send(
            {
                "jsonrpc": "2.0",
                "method": "notifications/cancelled",
                "params": {
                    "requestId": rpc_id,
                    "reason": "cooperative pre-commit test",
                },
            }
        )
        response = client.wait_id(rpc_id)
        result = response["result"]
        validate_result(result)
        assert result["status"] == "error"
        assert result["error"]["code"] == "E_CANCELLED"
        assert result["published_revision"] is None

        unpublished = request(
            "diagnostics",
            "req:after-cancel-diag",
            0x102,
            {"snapshot_id": snapshot_id, "revision": 41},
        )
        diagnostics = client.call_tool("diagnostics", unpublished)
        assert diagnostics["error"]["code"] == "E_DIAGNOSTICS_NOT_PUBLISHED"

        # Contract-shaped notification names the compiler request ID and token.
        contract_cancelled_check = request(
            "check",
            "req:contract-notify-check",
            0x116,
            {
                "snapshot_id": snapshot_id,
                "revision": 41,
                "mode": "full",
                "publish": True,
            },
        )
        rpc_id = client.request_async(
            "tools/call",
            {"name": "check", "arguments": contract_cancelled_check},
        )
        client.send(
            {
                "jsonrpc": "2.0",
                "method": "notifications/cancelled",
                "params": {
                    "target_request_id": "req:contract-notify-check",
                    "target_cancellation_token": token(0x116),
                    "mode": "cooperative",
                },
            }
        )
        contract_cancel_result = client.wait_id(rpc_id)["result"]
        validate_result(contract_cancel_result)
        assert contract_cancel_result["error"]["code"] == "E_CANCELLED"

        # Cancel tool, preemptive mode, and idempotent repeat.
        cancelled_check_2 = request(
            "check",
            "req:tool-cancel-check",
            0x103,
            {
                "snapshot_id": snapshot_id,
                "revision": 41,
                "mode": "full",
                "publish": True,
            },
        )
        rpc_id = client.request_async(
            "tools/call",
            {"name": "check", "arguments": cancelled_check_2},
        )
        cancel_call = request(
            "cancel",
            "req:tool-cancel",
            0x104,
            {
                "target_request_id": "req:tool-cancel-check",
                "target_cancellation_token": token(0x103),
                "mode": "preemptive",
            },
        )
        cancel_result = client.call_tool("cancel", cancel_call)
        assert cancel_result["payload"]["state"] == "cancelled"
        target_result = client.wait_id(rpc_id)["result"]
        validate_result(target_result)
        assert target_result["error"]["code"] == "E_CANCELLED"

        repeated = deepcopy(cancel_call)
        repeated["request_id"] = "req:tool-cancel-again"
        repeated["cancellation_token"] = token(0x105)
        repeated_result = client.call_tool("cancel", repeated)
        assert repeated_result["payload"]["state"] == "already_cancelled"

        # Token mismatch has no effect on the target.
        hover = request(
            "hover_or_symbols",
            "req:mismatch-hover",
            0x106,
            {
                "snapshot_id": snapshot_id,
                "revision": 41,
                "query": {
                    "kind": "hover",
                    "position": {
                        "file": "src/main.kova",
                        "line": 4,
                        "column": 9,
                    },
                },
            },
        )
        rpc_id = client.request_async(
            "tools/call",
            {"name": "hover_or_symbols", "arguments": hover},
        )
        mismatch = request(
            "cancel",
            "req:mismatch-cancel",
            0x107,
            {
                "target_request_id": "req:mismatch-hover",
                "target_cancellation_token": token(0x999),
                "mode": "cooperative",
            },
        )
        mismatch_result = client.call_tool("cancel", mismatch)
        assert mismatch_result["status"] == "error"
        assert mismatch_result["error"]["code"] == "E_CANCEL_TOKEN_MISMATCH"
        hover_result = client.wait_id(rpc_id)["result"]
        validate_result(hover_result)
        assert hover_result["status"] == "ok"

        # Non-cancellable operations report not_cancellable, including self.
        self_cancel = request(
            "cancel",
            "req:self-cancel",
            0x108,
            {
                "target_request_id": "req:self-cancel",
                "target_cancellation_token": token(0x108),
                "mode": "cooperative",
            },
        )
        self_result = client.call_tool("cancel", self_cancel)
        assert self_result["payload"]["state"] == "not_cancellable"

        diagnostics_again = request(
            "diagnostics",
            "req:not-cancellable-diag",
            0x109,
            {"snapshot_id": snapshot_id, "revision": 41},
        )
        client.call_tool("diagnostics", diagnostics_again)
        diagnostic_cancel = request(
            "cancel",
            "req:not-cancellable-cancel",
            0x10A,
            {
                "target_request_id": "req:not-cancellable-diag",
                "target_cancellation_token": token(0x109),
                "mode": "cooperative",
            },
        )
        diagnostic_cancel_result = client.call_tool(
            "cancel",
            diagnostic_cancel,
        )
        assert diagnostic_cancel_result["payload"]["state"] == "not_cancellable"

        completed_cancel = request(
            "cancel",
            "req:too-late-cancel",
            0x10B,
            {
                "target_request_id": "req:test-open",
                "target_cancellation_token": token(1),
                "mode": "cooperative",
            },
        )
        completed_result = client.call_tool("cancel", completed_cancel)
        assert completed_result["payload"]["state"] == "too_late"

        unknown_cancel = request(
            "cancel",
            "req:not-found-cancel",
            0x10C,
            {
                "target_request_id": "req:missing-target",
                "target_cancellation_token": token(0x10D),
                "mode": "cooperative",
            },
        )
        unknown_result = client.call_tool("cancel", unknown_cancel)
        assert unknown_result["payload"]["state"] == "not_found"

        # Cancelling an overlay before commit must leave head and sources intact.
        overlay = deepcopy(scenario_calls("snapshot_isolation")[2]["request"])
        overlay["request_id"] = "req:cancelled-overlay"
        overlay["cancellation_token"] = token(0x10E)
        rpc_id = client.request_async(
            "tools/call",
            {"name": "update_overlay", "arguments": overlay},
        )
        overlay_cancel = request(
            "cancel",
            "req:cancel-overlay",
            0x10F,
            {
                "target_request_id": "req:cancelled-overlay",
                "target_cancellation_token": token(0x10E),
                "mode": "preemptive",
            },
        )
        overlay_cancel_result = client.call_tool("cancel", overlay_cancel)
        assert overlay_cancel_result["payload"]["state"] == "cancelled"
        overlay_result = client.wait_id(rpc_id)["result"]
        validate_result(overlay_result)
        assert overlay_result["error"]["code"] == "E_CANCELLED"

        overlay_ok = deepcopy(overlay)
        overlay_ok["request_id"] = "req:overlay-after-cancel"
        overlay_ok["cancellation_token"] = token(0x110)
        overlay_ok_result = client.call_tool("update_overlay", overlay_ok)
        assert overlay_ok_result["status"] == "ok"
        assert overlay_ok_result["revision"] == 42
        assert overlay_ok_result["snapshot_id"].startswith("snp:")

        # Cancelling a root before commit must not consume a logical revision.
        cancelled_open = base_open_request(
            "req:cancelled-open",
            0x111,
            workspace_revision=43,
        )
        rpc_id = client.request_async(
            "tools/call",
            {"name": "open_snapshot", "arguments": cancelled_open},
        )
        open_cancel = request(
            "cancel",
            "req:cancel-open",
            0x112,
            {
                "target_request_id": "req:cancelled-open",
                "target_cancellation_token": token(0x111),
                "mode": "preemptive",
            },
        )
        open_cancel_result = client.call_tool("cancel", open_cancel)
        assert open_cancel_result["payload"]["state"] == "cancelled"
        open_result = client.wait_id(rpc_id)["result"]
        validate_result(open_result)
        assert open_result["error"]["code"] == "E_CANCELLED"

        open_after_cancel = base_open_request(
            "req:open-after-cancel",
            0x113,
            workspace_revision=41,
        )
        open_after_result = client.call_tool(
            "open_snapshot",
            open_after_cancel,
        )
        assert open_after_result["revision"] == 43

        # Publication never moves backwards.
        clean_check = request(
            "check",
            "req:publish-clean",
            0x114,
            {
                "snapshot_id": overlay_ok_result["snapshot_id"],
                "revision": 42,
                "mode": "full",
                "publish": True,
            },
        )
        clean_check_result = client.call_tool("check", clean_check)
        assert clean_check_result["published_revision"] == 42
        assert clean_check_result["payload"]["published"] is True

        stale_check = request(
            "check",
            "req:publish-stale",
            0x115,
            {
                "snapshot_id": snapshot_id,
                "revision": 41,
                "mode": "full",
                "publish": True,
            },
        )
        stale_check_result = client.call_tool("check", stale_check)
        assert stale_check_result["published_revision"] == 42
        assert stale_check_result["payload"]["published"] is False
    finally:
        finish(client)


@test
def test_cancellation_wins_during_check_computation() -> None:
    class SlowCheckEngine(engine_module.CompilerQueryEngine):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.check_started = threading.Event()
            self.check_release = threading.Event()

        def _diagnostics_for_files(
            self,
            snapshot: dict[str, Any],
            files: dict[str, str],
            mode: str,
        ) -> list[dict[str, Any]]:
            self.check_started.set()
            if not self.check_release.wait(5):
                raise RuntimeError("test did not release slow check")
            return super()._diagnostics_for_files(snapshot, files, mode)

    engine = SlowCheckEngine(CONTRACT, cancel_window_ms=0)
    opened = engine.run_tool_call(
        base_open_request("req:race-open", 0x130),
        delay_ms=0,
    )
    assert opened["status"] == "ok"

    check = request(
        "check",
        "req:race-check",
        0x131,
        {
            "snapshot_id": opened["snapshot_id"],
            "revision": 41,
            "mode": "full",
            "publish": True,
        },
    )
    submitted = engine.submit(check)
    assert submitted.record is not None
    outcomes: list[dict[str, Any]] = []
    errors: list[BaseException] = []

    def run_check() -> None:
        try:
            outcomes.append(engine.run(submitted.record, delay_ms=0))
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=run_check, name="slow-check", daemon=True)
    thread.start()
    try:
        assert engine.check_started.wait(3)
        acknowledgement = engine.cancel(
            check["request_id"],
            check["cancellation_token"],
            "preemptive",
        )
        assert acknowledgement == "cancelled"
    finally:
        engine.check_release.set()
        thread.join(timeout=5)

    assert not thread.is_alive()
    assert errors == []
    assert len(outcomes) == 1
    result = outcomes[0]
    validate_result(result)
    assert result["status"] == "error"
    assert result["error"]["code"] == "E_CANCELLED"
    assert engine.published_revision is None
    assert engine.state()["head_snapshot_id"] == opened["snapshot_id"]


@contextmanager
def paused_computation(
    engine: engine_module.CompilerQueryEngine,
    call: dict[str, Any],
    method: str,
) -> Iterator[
    tuple[engine_module.OperationRecord, Future[dict[str, Any]], ThreadPoolExecutor]
]:
    record = engine.submit(call).record
    assert record is not None
    started = threading.Event()
    release = threading.Event()
    compute = getattr(engine, method)

    def pause_once(*args: Any, **kwargs: Any) -> Any:
        if not started.is_set():
            started.set()
            assert release.wait(10), "test did not release the computation"
        return compute(*args, **kwargs)

    with (
        patch.object(engine, method, pause_once),
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        running = pool.submit(engine.run, record, delay_ms=0)
        try:
            assert started.wait(3), f"{call['op']} did not reach {method}"
            assert record.state == "running"
            yield record, running, pool
        finally:
            release.set()


def assert_cancelled_during_computation(
    engine: engine_module.CompilerQueryEngine,
    call: dict[str, Any],
    method: str,
) -> None:
    before = engine.state()
    cancel = request(
        "cancel",
        "req:cancel-during-computation",
        0x140,
        {
            "target_request_id": call["request_id"],
            "target_cancellation_token": call["cancellation_token"],
            "mode": "preemptive",
        },
    )
    with paused_computation(engine, call, method) as (record, running, pool):
        acknowledgement = pool.submit(engine.run_tool_call, cancel).result(timeout=3)
        validate_result(acknowledgement)
        assert acknowledgement["payload"]["state"] == "cancelled"
        assert record.state == "cancelled"
        assert not running.done()

    result = running.result()
    validate_result(result)
    assert result["status"] == "error"
    assert result["error"]["code"] == "E_CANCELLED"
    assert result["payload"] is None
    assert record.state == "cancelled"
    assert_equal(result, engine.run_tool_call(call))
    assert engine.state() == before


@test
def test_cancellation_wins_during_open_snapshot_computation() -> None:
    engine = engine_module.CompilerQueryEngine(CONTRACT, cancel_window_ms=0)
    assert engine.run_tool_call(base_open_request())["status"] == "ok"
    call = base_open_request("req:race-open", 0x141, workspace_revision=42)
    assert_cancelled_during_computation(engine, call, "_make_snapshot")


@test
def test_cancellation_wins_when_open_snapshot_hashing_raises() -> None:
    server = _load_server().McpServer(CONTRACT, cancel_window_ms=0)
    started = threading.Event()
    release = threading.Event()
    reply: Future[dict[str, Any]] = Future()
    call = base_open_request("req:race-open-hash", 0x143, workspace_revision=42)
    params = {"name": "open_snapshot", "arguments": call}
    cancel = request(
        "cancel",
        "req:cancel-open-hash",
        0x144,
        {
            "target_request_id": call["request_id"],
            "target_cancellation_token": call["cancellation_token"],
            "mode": "preemptive",
        },
    )

    def fail_hash(_data: bytes) -> str:
        started.set()
        assert release.wait(10), "test did not release hashing"
        raise RuntimeError("injected hash failure")

    try:
        assert server.engine.run_tool_call(base_open_request())["status"] == "ok"
        before = server.engine.state()
        with (
            patch.object(engine_module, "sha256_bytes", fail_hash),
            patch.object(server, "_send", reply.set_result),
            patch.object(server, "_log_exception") as log_exception,
        ):
            assert server._handle_tools_call(1, params, async_mode=True) is None
            assert started.wait(3), "open_snapshot did not reach hashing"
            ack = server._handle_tools_call(
                2, {"name": "cancel", "arguments": cancel}, async_mode=True
            )
            assert ack["result"]["payload"]["state"] == "cancelled"
            release.set()
            result = reply.result(timeout=5)["result"]
            log_exception.assert_called_once_with(
                "tool execution failed: injected hash failure"
            )

        validate_result(result)
        assert result["error"]["code"] == "E_CANCELLED"
        replay = server._handle_tools_call(3, params, async_mode=True)
        assert_equal(result, replay["result"])
        assert server.engine.state() == before
    finally:
        release.set()
        server.close()


@test
def test_cancellation_wins_during_update_overlay_computation() -> None:
    engine = engine_module.CompilerQueryEngine(CONTRACT, cancel_window_ms=0)
    opened, overlay, *_ = scenario_calls("seven_op_happy_path")
    assert_equal(opened["expect"], engine.run_tool_call(opened["request"]))
    assert_cancelled_during_computation(engine, overlay["request"], "_make_snapshot")


@test
def test_cancellation_wins_during_hover_or_symbols_computation() -> None:
    steps = scenario_calls("seven_op_happy_path")
    for query in steps[4:6]:
        engine = engine_module.CompilerQueryEngine(CONTRACT, cancel_window_ms=0)
        for step in steps[:2]:
            assert_equal(step["expect"], engine.run_tool_call(step["request"]))
        assert_cancelled_during_computation(
            engine, query["request"], "_variant_for_text"
        )


@test
def test_cancellation_wins_during_run_test_computation() -> None:
    engine = engine_module.CompilerQueryEngine(CONTRACT, cancel_window_ms=0)
    steps = scenario_calls("seven_op_happy_path")
    for step in steps[:2]:
        assert_equal(step["expect"], engine.run_tool_call(step["request"]))
    assert_cancelled_during_computation(engine, steps[7]["request"], "_variant_for_text")


@test
def test_concurrent_open_rechecks_workspace_and_logical_revisions() -> None:
    for competing_revision in (41, 42):
        engine = engine_module.CompilerQueryEngine(CONTRACT, cancel_window_ms=0)
        call = base_open_request("req:race-open", 0x141, workspace_revision=41)
        competing = base_open_request("req:other-open", 0x142, competing_revision)
        with paused_computation(engine, call, "_make_snapshot") as (_, running, pool):
            first = pool.submit(engine.run_tool_call, competing).result(timeout=3)
            assert first["status"] == "ok"
            assert first["revision"] == competing_revision

        result = running.result()
        validate_result(result)
        state = engine.state()
        if competing_revision == 41:
            assert result["status"] == "ok"
            assert result["revision"] == 42
            assert state["head_snapshot_id"] == result["snapshot_id"]
            assert state["snapshot_count"] == 2
        else:
            assert result["error"]["code"] == "E_STALE_REVISION"
            assert result["error"]["details"]["head_snapshot_id"] == first["snapshot_id"]
            assert state["head_snapshot_id"] == first["snapshot_id"]
            assert state["snapshot_count"] == 1
        assert state["workspace_revision"] == competing_revision


@test
def test_concurrent_overlay_rechecks_head_before_commit() -> None:
    engine = engine_module.CompilerQueryEngine(CONTRACT, cancel_window_ms=0)
    opened, overlay, *_ = scenario_calls("seven_op_happy_path")
    assert_equal(opened["expect"], engine.run_tool_call(opened["request"]))
    call = overlay["request"]
    competing = base_open_request("req:other-open", 0x142)
    with paused_computation(engine, call, "_make_snapshot") as (_, running, pool):
        head = pool.submit(engine.run_tool_call, competing).result(timeout=3)
        assert head["status"] == "ok"
        assert head["revision"] == 42

    result = running.result()
    validate_result(result)
    assert result["error"]["code"] == "E_STALE_REVISION"
    assert result["error"]["details"]["head_snapshot_id"] == head["snapshot_id"]
    assert engine.state()["head_snapshot_id"] == head["snapshot_id"]
    assert engine.state()["snapshot_count"] == 2


@test
def test_protocol_errors_framing_and_clean_stdout() -> None:
    client = start_client()
    try:
        client.send_raw(b"{ this is not json\n")
        parse_error = client.wait_any_response()
        expect_jsonrpc_error(parse_error, -32700)
        assert parse_error["id"] is None

        initialized = client.initialize()
        assert initialized["schema_major"] == 1

        unknown_method = client.request("does/not/exist", {})
        expect_jsonrpc_error(unknown_method, -32601)

        bad_id = client.next_id
        client.next_id += 1
        client.send({"jsonrpc": "1.0", "id": bad_id, "method": "ping"})
        bad_jsonrpc = client.wait_any_response()
        expect_jsonrpc_error(bad_jsonrpc, -32600)
        assert bad_jsonrpc["id"] is None

        missing_name = client.request_async(
            "tools/call",
            {"arguments": {}},
        )
        expect_jsonrpc_error(client.wait_id(missing_name), -32602)

        invalid_arguments = client.request_async(
            "tools/call",
            {"name": "ping", "arguments": []},
        )
        expect_jsonrpc_error(client.wait_id(invalid_arguments), -32602)

        ping_id = client.next_id
        client.next_id += 1
        client.send_content_length(
            {"jsonrpc": "2.0", "id": ping_id, "method": "ping", "params": {}}
        )
        assert client.wait_id(ping_id)["result"] == {}

        client.send_raw(b"Content-Length: nope\r\n\r\n")
        expect_jsonrpc_error(client.wait_any_response(), -32700)
        ping_after_bad_frame = client.request("ping", {})
        assert ping_after_bad_frame["result"] == {}

        client.send_raw(b"Content-Length: \xff\r\n\r\n")
        expect_jsonrpc_error(client.wait_any_response(), -32700)
        ping_after_non_ascii_header = client.request("ping", {})
        assert ping_after_non_ascii_header["result"] == {}

        first_open = base_open_request("req:duplicate-open", 0x201)
        first_result = client.call_tool("open_snapshot", first_open)
        duplicate_result = client.call_tool("open_snapshot", first_open)
        assert_equal(first_result, duplicate_result)

        different_open = base_open_request("req:duplicate-open", 0x201, 42)
        duplicate_error = client.call_tool("open_snapshot", different_open)
        assert duplicate_error["status"] == "error"
        assert duplicate_error["error"]["code"] == "E_DUPLICATE_REQUEST"

        unsupported = deepcopy(scenario_calls("protocol_errors")[0]["request"])
        unsupported["request_id"] = "req:unsupported-v2"
        unsupported["cancellation_token"] = token(0x202)
        unsupported_result = client.call_tool("open_snapshot", unsupported)
        assert unsupported_result["status"] == "error"
        assert unsupported_result["error"]["code"] == "E_UNSUPPORTED_VERSION"

        unknown_request = deepcopy(scenario_calls("protocol_errors")[-1]["request"])
        unknown_request["request_id"] = "req:mcp-unknown"
        unknown_request["cancellation_token"] = token(0x203)
        unknown_result = client.call_tool(
            unknown_request["op"],
            unknown_request,
        )
        assert unknown_result["status"] == "error"
        assert unknown_result["error"]["code"] == "E_UNKNOWN_OP"
        assert unknown_result["op"] == unknown_request["op"]
        assert unknown_result["snapshot_id"] is None
        assert unknown_result["revision"] is None
        assert unknown_result["published_revision"] is None
        for _ in range(2):
            anonymous_unknown = client.call_tool("still_unknown", {})
            assert anonymous_unknown["status"] == "error"
            assert anonymous_unknown["error"]["code"] == "E_UNKNOWN_OP"
            assert anonymous_unknown["op"] == "still_unknown"
        unknown_via_known_tool = deepcopy(first_open)
        unknown_via_known_tool["request_id"] = "req:unknown-via-known"
        unknown_via_known_tool["cancellation_token"] = token(0x206)
        unknown_via_known_tool["op"] = "frobnicate_again"
        unknown_via_known_result = client.call_tool(
            "open_snapshot",
            unknown_via_known_tool,
        )
        assert unknown_via_known_result["error"]["code"] == "E_UNKNOWN_OP"
        assert unknown_via_known_result["op"] == "frobnicate_again"

        mismatch_request = deepcopy(first_open)
        mismatch_request["request_id"] = "req:tool-mismatch"
        mismatch_request["cancellation_token"] = token(0x204)
        mismatch_request["op"] = "check"
        mismatch_result = client.call_tool("open_snapshot", mismatch_request)
        assert mismatch_result["status"] == "error"
        assert mismatch_result["error"]["code"] == "E_INVALID_REQUEST"
        assert mismatch_result["op"] == "open_snapshot"

        malformed_op = deepcopy(first_open)
        malformed_op["request_id"] = "req:malformed-op"
        malformed_op["cancellation_token"] = token(0x205)
        malformed_op["op"] = 42
        malformed_result = client.call_tool("open_snapshot", malformed_op)
        assert malformed_result["status"] == "error"
        assert malformed_result["error"]["code"] == "E_INVALID_REQUEST"
        assert malformed_result["op"] == "open_snapshot"

        client.send_raw(
            b'{"jsonrpc":"2.0","id":1,"id":2,"method":"ping","params":{}}\n'
        )
        expect_jsonrpc_error(client.wait_any_response(), -32700)
        client.send_raw(
            b'{"jsonrpc":"2.0","id":3,"method":"ping","params":{"x":NaN}}\n'
        )
        expect_jsonrpc_error(client.wait_any_response(), -32700)

        client.send(
            {
                "jsonrpc": "2.0",
                "method": "notifications/cancelled",
                "params": {"requestId": "req:not-in-flight"},
            }
        )
        client.assert_no_new_message(0.05)

        batch_ping_id = client.next_id
        client.next_id += 1
        batch = json.dumps(
            [
                {
                    "jsonrpc": "2.0",
                    "id": batch_ping_id,
                    "method": "ping",
                    "params": {},
                },
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/initialized",
                    "params": {},
                },
            ],
            separators=(",", ":"),
        ).encode("utf-8") + b"\n"
        client.send_raw(batch)
        batch_response = client.wait_for(lambda item: isinstance(item, list))
        assert len(batch_response) == 1
        assert batch_response[0]["id"] == batch_ping_id
        assert batch_response[0]["result"] == {}
    finally:
        finish(client)


@test
def test_limits_replay_types_and_unknown_duplicate_errors() -> None:
    client = start_client()
    try:
        client.initialize()
        opened = client.call_tool(
            "open_snapshot",
            base_open_request("req:limit-open", 0x207),
        )
        snapshot_id = opened["snapshot_id"]

        oversized_overlay = request(
            "update_overlay",
            "req:limit-overlay",
            0x208,
            {
                "snapshot_id": snapshot_id,
                "expected_revision": 41,
                "mutations": [
                    {"path": f"src/limit_{index}.kova", "delete": True}
                    for index in range(4097)
                ],
            },
        )
        oversized_result = client.call_tool(
            "update_overlay",
            oversized_overlay,
        )
        assert oversized_result["status"] == "error"
        assert oversized_result["error"]["code"] == "E_LIMIT_EXCEEDED"
        assert oversized_result["error"]["details"]["resource"] == (
            "overlay_mutations"
        )

        valid_overlay = request(
            "update_overlay",
            "req:limit-valid-overlay",
            0x209,
            {
                "snapshot_id": snapshot_id,
                "expected_revision": 41,
                "mutations": [
                    {
                        "path": "src/limit_ok.kova",
                        "text": "",
                        "text_sha256": reference.text_digest(""),
                    }
                ],
            },
        )
        valid_result = client.call_tool("update_overlay", valid_overlay)
        assert valid_result["status"] == "ok"
        assert valid_result["revision"] == 42

        replay_check = request(
            "check",
            "req:replay-type-check",
            0x20A,
            {
                "snapshot_id": valid_result["snapshot_id"],
                "revision": 42,
                "mode": "full",
                "publish": True,
            },
        )
        replay_result = client.call_tool("check", replay_check)
        assert replay_result["status"] == "ok"

        changed_payload = deepcopy(replay_check)
        changed_payload["payload"]["publish"] = 1
        duplicate_replay = client.call_tool("check", changed_payload)
        assert duplicate_replay["status"] == "error"
        assert duplicate_replay["error"]["code"] == "E_DUPLICATE_REQUEST"

        unknown_arguments = {
            "request_id": "req:unknown-tool-duplicate",
            "cancellation_token": token(0x20B),
        }
        unknown_result = client.call_tool("frobnicate_mcp", unknown_arguments)
        assert unknown_result["status"] == "error"
        assert unknown_result["error"]["code"] == "E_UNKNOWN_OP"
        assert unknown_result["op"] == "frobnicate_mcp"

        changed_token = deepcopy(unknown_arguments)
        changed_token["cancellation_token"] = token(0x20C)
        duplicate_unknown = client.call_tool(
            "frobnicate_mcp",
            changed_token,
        )
        assert duplicate_unknown["status"] == "error"
        assert duplicate_unknown["error"]["code"] == "E_DUPLICATE_REQUEST"
        assert duplicate_unknown["op"] in reference.OPS
    finally:
        finish(client)


@test
def test_clean_eof_drains_in_flight_work() -> None:
    client = start_client(cancel_window_ms=200)
    try:
        client.initialize()
        opened = client.call_tool("open_snapshot", base_open_request())
        check = request(
            "check",
            "req:eof-check",
            0x301,
            {
                "snapshot_id": opened["snapshot_id"],
                "revision": opened["revision"],
                "mode": "full",
                "publish": True,
            },
        )
        rpc_id = client.request_async(
            "tools/call",
            {"name": "check", "arguments": check},
        )
    finally:
        start = time.monotonic()
        exit_code, stderr = client.close()
        if exit_code != 0:
            raise AssertionError(
                f"MCP server exited with {exit_code}; "
                f"stderr={stderr.decode(errors='replace')}"
            )
        client.assert_clean_stdout()
        elapsed = time.monotonic() - start
    assert elapsed < 4.0
    drained = [
        message
        for message in client.messages
        if isinstance(message, dict) and message.get("id") == rpc_id
    ]
    assert len(drained) == 1
    result = drained[0]["result"]
    validate_result(result)
    assert result["status"] == "ok"
    assert result["payload"]["published"] is True
    assert result["published_revision"] == 41


@test
def test_snapshot_monotonic_reopen_and_overlay_chain() -> None:
    client = start_client()
    try:
        client.initialize()
        first = client.call_tool(
            "open_snapshot",
            base_open_request("req:mono-open-1", 0x401),
        )
        assert first["revision"] == 41
        second = client.call_tool(
            "open_snapshot",
            base_open_request("req:mono-open-2", 0x402),
        )
        assert second["revision"] == 42
        assert second["payload"]["snapshot"]["parent_snapshot_id"] is None

        overlay = deepcopy(scenario_calls("snapshot_isolation")[2]["request"])
        overlay["payload"]["snapshot_id"] = second["snapshot_id"]
        overlay["payload"]["expected_revision"] = 42
        overlay["request_id"] = "req:mono-overlay"
        overlay["cancellation_token"] = token(0x403)
        third = client.call_tool("update_overlay", overlay)
        assert third["revision"] == 43
        snapshot = third["payload"]["snapshot"]
        assert snapshot["overlay_revision"] == 1
        assert snapshot["parent_snapshot_id"] == second["snapshot_id"]

        stale_open = base_open_request("req:mono-stale-open", 0x404, 40)
        stale_open_result = client.call_tool("open_snapshot", stale_open)
        assert stale_open_result["error"]["code"] == "E_STALE_REVISION"

        stale_overlay = deepcopy(overlay)
        stale_overlay["request_id"] = "req:mono-stale-overlay"
        stale_overlay["cancellation_token"] = token(0x405)
        stale_overlay["payload"]["snapshot_id"] = first["snapshot_id"]
        stale_overlay["payload"]["expected_revision"] = 41
        stale_overlay_result = client.call_tool(
            "update_overlay",
            stale_overlay,
        )
        assert stale_overlay_result["error"]["code"] == "E_STALE_REVISION"

        fourth = client.call_tool(
            "open_snapshot",
            base_open_request("req:mono-open-3", 0x406, 43),
        )
        assert fourth["revision"] == 44
    finally:
        finish(client)


@test
def test_revision_overflow_does_not_commit_a_new_head() -> None:
    max_revision = VALIDATOR.root["$defs"]["revision"]["maximum"]
    client = start_client()
    try:
        client.initialize()
        opened = client.call_tool(
            "open_snapshot",
            base_open_request(
                "req:overflow-open",
                0x407,
                workspace_revision=max_revision,
            ),
        )
        assert opened["revision"] == max_revision

        reopened = client.call_tool(
            "open_snapshot",
            base_open_request(
                "req:overflow-reopen",
                0x408,
                workspace_revision=max_revision,
            ),
        )
        assert reopened["status"] == "error"
        assert reopened["error"]["code"] == "E_LIMIT_EXCEEDED"
        assert reopened["error"]["details"]["resource"] == "revision"

        overlay = request(
            "update_overlay",
            "req:overflow-overlay",
            0x409,
            {
                "snapshot_id": opened["snapshot_id"],
                "expected_revision": max_revision,
                "mutations": [
                    {
                        "path": "src/overflow.kova",
                        "text": "",
                        "text_sha256": reference.text_digest(""),
                    }
                ],
            },
        )
        overlay_result = client.call_tool("update_overlay", overlay)
        assert overlay_result["status"] == "error"
        assert overlay_result["error"]["code"] == "E_LIMIT_EXCEEDED"
        assert overlay_result["error"]["details"]["resource"] == "revision"

        check = request(
            "check",
            "req:overflow-check",
            0x40A,
            {
                "snapshot_id": opened["snapshot_id"],
                "revision": max_revision,
                "mode": "full",
                "publish": True,
            },
        )
        check_result = client.call_tool("check", check)
        assert check_result["status"] == "ok"
        assert check_result["revision"] == max_revision
        assert check_result["published_revision"] == max_revision
    finally:
        finish(client)


@test
def test_run_test_is_pinned_to_snapshot_inventory() -> None:
    client = start_client()
    try:
        client.initialize()
        opened = client.call_tool(
            "open_snapshot",
            base_open_request("req:pinned-open", 0x501),
        )
        timed_out = request(
            "run_test",
            "req:pinned-timeout",
            0x507,
            {
                "snapshot_id": opened["snapshot_id"],
                "revision": 41,
                "test_id": "tests/math_test.kova::adds",
                "seed": 9,
                "timeout_ms": 1,
            },
        )
        timed_out_result = client.call_tool("run_test", timed_out)
        assert timed_out_result["status"] == "ok"
        assert timed_out_result["payload"]["outcome"] == "timed_out"
        assert timed_out_result["payload"]["duration_ms"] == 1
        assert timed_out_result["payload"]["exit_code"] is None
        assert timed_out_result["payload"]["stdout"] == ""

        failing = request(
            "run_test",
            "req:pinned-fail",
            0x502,
            {
                "snapshot_id": opened["snapshot_id"],
                "revision": 41,
                "test_id": "tests/math_test.kova::adds",
                "seed": 9,
                "timeout_ms": 5000,
            },
        )
        failing_result = client.call_tool("run_test", failing)
        assert failing_result["status"] == "ok"
        assert failing_result["payload"]["outcome"] == "failed"
        assert failing_result["payload"]["seed"] == 9
        assert failing_result["payload"]["attempts"] == 1

        overlay = deepcopy(scenario_calls("snapshot_isolation")[2]["request"])
        overlay["request_id"] = "req:pinned-overlay"
        overlay["cancellation_token"] = token(0x503)
        clean = client.call_tool("update_overlay", overlay)
        passing = request(
            "run_test",
            "req:pinned-pass",
            0x504,
            {
                "snapshot_id": clean["snapshot_id"],
                "revision": clean["revision"],
                "test_id": "tests/math_test.kova::adds",
                "seed": 9,
                "timeout_ms": 5000,
            },
        )
        passing_result = client.call_tool("run_test", passing)
        assert passing_result["payload"]["outcome"] == "passed"
        assert passing_result["payload"]["stdout"] == "adds: ok\n"

        delete_test = request(
            "update_overlay",
            "req:pinned-delete",
            0x505,
            {
                "snapshot_id": clean["snapshot_id"],
                "expected_revision": clean["revision"],
                "mutations": [
                    {"path": "tests/math_test.kova", "delete": True}
                ],
            },
        )
        deleted = client.call_tool("update_overlay", delete_test)
        missing = deepcopy(passing)
        missing["request_id"] = "req:pinned-missing"
        missing["cancellation_token"] = token(0x506)
        missing["payload"]["snapshot_id"] = deleted["snapshot_id"]
        missing["payload"]["revision"] = deleted["revision"]
        missing_result = client.call_tool("run_test", missing)
        assert missing_result["status"] == "error"
        assert missing_result["error"]["code"] == "E_TEST_NOT_FOUND"
        assert missing_result["error"]["details"]["reason"] == (
            "test is absent from snapshot"
        )
    finally:
        finish(client)


def main() -> int:
    passed = 0
    failed = 0
    started = time.monotonic()
    for function in TESTS:
        test_started = time.monotonic()
        try:
            function()
        except Exception:
            failed += 1
            print(f"FAIL {function.__name__}", flush=True)
            traceback.print_exc(file=sys.stdout)
            print(flush=True)
        else:
            passed += 1
            elapsed = time.monotonic() - test_started
            print(f"PASS {function.__name__} ({elapsed:.2f}s)", flush=True)
    elapsed = time.monotonic() - started
    print(
        f"SUMMARY {passed} passed, {failed} failed, 0 skipped "
        f"in {elapsed:.2f}s",
        flush=True,
    )
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
