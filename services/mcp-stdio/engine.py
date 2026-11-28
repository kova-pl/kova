"""Deterministic compiler-query engine used by the standalone MCP server.

The engine implements the state machine in ``contracts/compiler-query`` using
the normative fixture corpus.  It deliberately has no compiler or daemon
dependency; the only external inputs are the contract schema and fixtures.
"""

from __future__ import annotations

import bisect
import copy
import hashlib
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable


SCHEMA_NAME = "kovar.compiler-query.v1"
PARITY_SCHEMA = "kovar.compiler-query.parity.v1"
CORPUS_SCHEMA = "kovar.compiler-query.corpus.v1"
OPERATIONS = (
    "open_snapshot",
    "update_overlay",
    "check",
    "diagnostics",
    "hover_or_symbols",
    "run_test",
    "cancel",
)
OPERATION_SET = frozenset(OPERATIONS)
CHECK_MODES = frozenset({"full", "syntax", "types"})
CANCELLABLE_OPERATIONS = frozenset(
    {"open_snapshot", "update_overlay", "check", "hover_or_symbols", "run_test"}
)
MAX_SNAPSHOT_FILES = 100000
MAX_OVERLAY_MUTATIONS = 4096
MAX_QUERY_SYMBOLS = 1000
MAX_TEST_TIMEOUT_MS = 600000
SEVERITY_RANK = {"error": 0, "warning": 1, "note": 2, "help": 3}

ERROR_MESSAGES = {
    "E_UNSUPPORTED_VERSION": "unsupported compiler-query schema version",
    "E_UNKNOWN_OP": "unknown compiler-query operation",
    "E_INVALID_REQUEST": "invalid compiler-query request",
    "E_DUPLICATE_REQUEST": "request ID already in use",
    "E_SNAPSHOT_NOT_FOUND": "snapshot not found",
    "E_STALE_REVISION": "stale snapshot revision",
    "E_DIAGNOSTICS_NOT_PUBLISHED": "diagnostics not published for snapshot",
    "E_CANCELLED": "request cancelled",
    "E_CANCEL_TOKEN_MISMATCH": "cancellation token does not match request",
    "E_TEST_NOT_FOUND": "test not found",
    "E_TEST_TIMEOUT": "test timed out",
    "E_LIMIT_EXCEEDED": "request limit exceeded",
    "E_INTERNAL": "internal compiler-query error",
}
RETRYABLE_ERRORS = {
    "E_DIAGNOSTICS_NOT_PUBLISHED": True,
    "E_LIMIT_EXCEEDED": True,
}

_REQUEST_ID_RE = re.compile(r"^req:[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_CANCELLATION_TOKEN_RE = re.compile(r"^ct:[0-9a-f]{32}$")
_PATH_RE = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$")


class EngineError(Exception):
    """A deterministic compiler-query protocol failure."""

    def __init__(
        self,
        code: str,
        *,
        details: dict[str, Any] | None = None,
        snapshot_id: str | None = None,
        revision: int | None = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.details = details
        self.snapshot_id = snapshot_id
        self.revision = revision


def require(condition: object, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON object key: {key}")
        result[key] = value
    return result


def load_json(path: Path) -> Any:
    try:
        return json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=_reject_duplicate_keys,
        )
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as error:
        raise RuntimeError(f"{path}: invalid JSON: {error}") from error


def canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def text_digest(text: str) -> str:
    return "sha256:" + sha256_bytes(text.encode("utf-8"))


def severity_summary(diagnostics: list[dict[str, Any]]) -> dict[str, int]:
    counts = {"errors": 0, "warnings": 0, "notes": 0, "helps": 0}
    names = {
        "error": "errors",
        "warning": "warnings",
        "note": "notes",
        "help": "helps",
    }
    for diagnostic in diagnostics:
        counts[names[diagnostic["severity"]]] += 1
    return counts


def semantic_digest(
    target: dict[str, Any],
    options: dict[str, Any],
    diagnostics: list[dict[str, Any]],
    summary: dict[str, int],
) -> str:
    projection = {
        "schema": PARITY_SCHEMA,
        "target": target,
        "options": options,
        "summary": summary,
        "diagnostics": [
            {key: value for key, value in diagnostic.items() if key != "revision"}
            for diagnostic in diagnostics
        ],
    }
    return "sha256:" + sha256_bytes(canonical_json(projection).encode("utf-8"))


def diagnostic_sort_key(diagnostic: dict[str, Any]) -> tuple[Any, ...]:
    span = diagnostic["span"]
    return (
        span["file"],
        span["start_byte"],
        span["end_byte"],
        SEVERITY_RANK[diagnostic["severity"]],
        diagnostic["code"],
        diagnostic["message"],
    )


def fix_sort_key(fix: dict[str, Any]) -> tuple[Any, ...]:
    span = fix["span"]
    return (span["start_byte"], span["end_byte"], fix["title"], fix["replacement"])


def symbol_sort_key(symbol: dict[str, Any]) -> tuple[Any, ...]:
    span = symbol["span"]
    return (span["file"], span["start_byte"], symbol["name"], symbol["kind"])


def offset_position(text: str, offset: int) -> tuple[int, int]:
    data = text.encode("utf-8")
    require(0 <= offset <= len(data), f"byte offset {offset} is outside the file")
    starts = [0]
    for index, byte in enumerate(data):
        if byte == 0x0A:
            starts.append(index + 1)
    line_index = bisect.bisect_right(starts, offset) - 1
    return line_index + 1, offset - starts[line_index] + 1


def position_offset(text: str, line: int, column: int) -> int:
    data = text.encode("utf-8")
    starts = [0]
    for index, byte in enumerate(data):
        if byte == 0x0A:
            starts.append(index + 1)
    require(1 <= line <= len(starts), f"line {line} is outside the file")
    start = starts[line - 1]
    line_end = starts[line] - 1 if line < len(starts) else len(data)
    require(column >= 1, f"column {column} must be positive")
    offset = start + column - 1
    require(offset <= line_end, f"column {column} is outside line {line}")
    return offset


def make_span(text: str, file: str, start_byte: int, end_byte: int) -> dict[str, Any]:
    data = text.encode("utf-8")
    require(0 <= start_byte <= end_byte <= len(data), f"{file}: invalid byte span")
    start_line, start_column = offset_position(text, start_byte)
    end_line, end_column = offset_position(text, end_byte)
    return {
        "file": file,
        "start_byte": start_byte,
        "end_byte": end_byte,
        "start_line": start_line,
        "start_column": start_column,
        "end_line": end_line,
        "end_column": end_column,
    }


def validate_path(path: str) -> None:
    require(isinstance(path, str) and 1 <= len(path) <= 1024, "source path is invalid")
    require(_PATH_RE.fullmatch(path) is not None, f"invalid source path {path!r}")
    require(
        all(part not in {"", ".", ".."} for part in path.split("/")),
        f"invalid source path {path!r}",
    )
    require("\\" not in path, f"source path must use POSIX separators: {path!r}")


def _json_equal(left: Any, right: Any) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    return left == right


def _json_identical(left: Any, right: Any) -> bool:
    """Compare decoded JSON values without Python's bool/int coercion."""

    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(
            _json_identical(left[key], right[key]) for key in left
        )
    if isinstance(left, list):
        return len(left) == len(right) and all(
            _json_identical(left_item, right_item)
            for left_item, right_item in zip(left, right)
        )
    return left == right


class ValidationError(Exception):
    """Raised by the small JSON Schema subset validator."""

    def __init__(self, path: str, message: str) -> None:
        super().__init__(f"{path}: {message}")
        self.path = path


class SchemaValidator:
    """JSON Schema 2020-12 subset used by the compiler-query contract."""

    def __init__(self, root: dict[str, Any]) -> None:
        self.root = root

    def resolve(self, reference: str) -> Any:
        if not reference.startswith("#/"):
            raise ValidationError("$ref", f"unsupported external reference {reference!r}")
        node: Any = self.root
        for raw in reference[2:].split("/"):
            part = raw.replace("~1", "/").replace("~0", "~")
            if not isinstance(node, dict) or part not in node:
                raise ValidationError("$ref", f"unresolved reference {reference!r}")
            node = node[part]
        return node

    def validate_def(self, value: Any, definition: str, path: str = "$") -> None:
        self.validate(value, {"$ref": f"#/$defs/{definition}"}, path)

    def is_valid(self, value: Any, schema: Any, path: str = "$") -> bool:
        try:
            self.validate(value, schema, path)
            return True
        except ValidationError:
            return False

    def validate(self, value: Any, schema: Any, path: str = "$") -> None:
        if schema is True:
            return
        if schema is False:
            raise ValidationError(path, "schema is false")
        if not isinstance(schema, dict):
            raise ValidationError(path, "invalid schema node")

        if "$ref" in schema:
            self.validate(value, self.resolve(schema["$ref"]), path)
        if "const" in schema and not _json_equal(value, schema["const"]):
            raise ValidationError(path, f"expected constant {schema['const']!r}")
        if "enum" in schema and not any(
            _json_equal(value, item) for item in schema["enum"]
        ):
            raise ValidationError(path, f"value {value!r} is not in the enum")
        if "type" in schema:
            allowed = schema["type"]
            types = allowed if isinstance(allowed, list) else [allowed]
            if not any(self._matches_type(value, name) for name in types):
                raise ValidationError(
                    path,
                    f"expected type {allowed!r}, got {type(value).__name__}",
                )

        if isinstance(value, str):
            if "minLength" in schema and len(value) < schema["minLength"]:
                raise ValidationError(path, "string is too short")
            if "maxLength" in schema and len(value) > schema["maxLength"]:
                raise ValidationError(path, "string is too long")
            if "pattern" in schema and re.search(schema["pattern"], value) is None:
                raise ValidationError(
                    path,
                    f"string does not match {schema['pattern']!r}",
                )

        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if "minimum" in schema and value < schema["minimum"]:
                raise ValidationError(path, f"value is below minimum {schema['minimum']}")
            if "maximum" in schema and value > schema["maximum"]:
                raise ValidationError(path, f"value is above maximum {schema['maximum']}")
            if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
                raise ValidationError(path, "value is not above exclusiveMinimum")
            if "exclusiveMaximum" in schema and value >= schema["exclusiveMaximum"]:
                raise ValidationError(path, "value is not below exclusiveMaximum")

        if isinstance(value, list):
            if "minItems" in schema and len(value) < schema["minItems"]:
                raise ValidationError(path, "array is too short")
            if "maxItems" in schema and len(value) > schema["maxItems"]:
                raise ValidationError(path, "array is too long")
            if schema.get("uniqueItems"):
                seen: set[str] = set()
                for index, item in enumerate(value):
                    encoded = canonical_json(item)
                    if encoded in seen:
                        raise ValidationError(
                            f"{path}[{index}]",
                            "duplicate array item",
                        )
                    seen.add(encoded)
            if "items" in schema:
                for index, item in enumerate(value):
                    self.validate(item, schema["items"], f"{path}[{index}]")

        if isinstance(value, dict):
            for key in schema.get("required", []):
                if key not in value:
                    raise ValidationError(path, f"missing required property {key!r}")
            properties = schema.get("properties", {})
            for key, child_schema in properties.items():
                if key in value:
                    self.validate(value[key], child_schema, f"{path}.{key}")
            if "additionalProperties" in schema:
                extra_schema = schema["additionalProperties"]
                for key, child in value.items():
                    if key in properties:
                        continue
                    if extra_schema is False:
                        raise ValidationError(path, f"unexpected property {key!r}")
                    if isinstance(extra_schema, dict):
                        self.validate(child, extra_schema, f"{path}.{key}")

        if "allOf" in schema:
            for child in schema["allOf"]:
                self.validate(value, child, path)
        if "oneOf" in schema:
            matches = sum(
                1 for child in schema["oneOf"] if self.is_valid(value, child, path)
            )
            if matches != 1:
                raise ValidationError(
                    path,
                    f"expected exactly one oneOf match, got {matches}",
                )
        if "anyOf" in schema and not any(
            self.is_valid(value, child, path) for child in schema["anyOf"]
        ):
            raise ValidationError(path, "no anyOf branch matched")
        if "not" in schema and self.is_valid(value, schema["not"], path):
            raise ValidationError(path, "value matches a forbidden schema")
        if "if" in schema:
            if self.is_valid(value, schema["if"], path):
                if "then" in schema:
                    self.validate(value, schema["then"], path)
            elif "else" in schema:
                self.validate(value, schema["else"], path)

    @staticmethod
    def _matches_type(value: Any, name: str) -> bool:
        if name == "null":
            return value is None
        if name == "object":
            return isinstance(value, dict)
        if name == "array":
            return isinstance(value, list)
        if name == "string":
            return isinstance(value, str)
        if name == "boolean":
            return isinstance(value, bool)
        if name == "integer":
            return isinstance(value, int) and not isinstance(value, bool)
        if name == "number":
            return isinstance(value, (int, float)) and not isinstance(value, bool)
        return False


@dataclass
class Corpus:
    fixtures: Path
    workspace_id: str
    workspace_revision: int
    target: dict[str, Any]
    options: dict[str, Any]
    dependencies: list[dict[str, Any]]
    workspace_texts: dict[str, str]
    variants: dict[str, dict[str, Any]]
    variant_name_by_digest: dict[str, str]
    tests: dict[str, dict[str, Any]]


def load_corpus(contract_dir: Path, validator: SchemaValidator) -> Corpus:
    fixtures = contract_dir / "fixtures"
    document = load_json(fixtures / "corpus" / "demo.json")
    if document.get("schema") != CORPUS_SCHEMA:
        raise RuntimeError("corpus schema marker is invalid")
    workspace = document.get("workspace")
    if not isinstance(workspace, dict):
        raise RuntimeError("corpus workspace is missing")

    workspace_id = workspace.get("workspace_id")
    workspace_revision = workspace.get("workspace_revision")
    target = workspace.get("target")
    options = workspace.get("options")
    dependencies = workspace.get("dependencies", [])
    files = workspace.get("files")
    require(isinstance(workspace_id, str), "corpus workspace_id is invalid")
    require(
        isinstance(workspace_revision, int) and not isinstance(workspace_revision, bool),
        "corpus workspace_revision is invalid",
    )
    require(isinstance(files, dict) and bool(files), "corpus files are missing")
    require(isinstance(dependencies, list), "corpus dependencies are invalid")
    validator.validate_def(workspace_id, "workspace_id", "$.workspace.workspace_id")
    validator.validate_def(
        workspace_revision,
        "revision",
        "$.workspace.workspace_revision",
    )
    validator.validate_def(target, "target", "$.workspace.target")
    validator.validate_def(options, "options", "$.workspace.options")
    for dependency in dependencies:
        validator.validate_def(
            dependency,
            "dependency_entry",
            "$.workspace.dependencies",
        )

    variants_document = document.get("variants")
    require(isinstance(variants_document, dict), "corpus variants are missing")
    variants: dict[str, dict[str, Any]] = {}
    by_digest: dict[str, str] = {}
    for name, raw in variants_document.items():
        require(isinstance(raw, dict), f"variant {name!r} is invalid")
        source = raw.get("source")
        require(isinstance(source, str), f"variant {name!r} has no source")
        source_path = fixtures / source
        try:
            text = source_path.read_text(encoding="utf-8")
        except OSError as error:
            raise RuntimeError(
                f"{source_path}: cannot read variant source: {error}"
            ) from error
        digest = text_digest(text)
        require(digest not in by_digest, f"duplicate variant source {source!r}")
        variant = {
            "name": name,
            "source": source,
            "text": text,
            "digest": digest,
            "diagnostics": copy.deepcopy(raw.get("diagnostics", [])),
            "symbols": copy.deepcopy(raw.get("symbols", [])),
            "hovers": copy.deepcopy(raw.get("hovers", [])),
        }
        for diagnostic in variant["diagnostics"]:
            modes = diagnostic.get("modes", list(CHECK_MODES))
            diagnostic["modes"] = modes
        variants[name] = variant
        by_digest[digest] = name

    workspace_texts: dict[str, str] = {}
    for path, variant_name in files.items():
        validate_path(path)
        require(
            variant_name in variants,
            f"workspace file {path!r} names an unknown variant",
        )
        workspace_texts[path] = variants[variant_name]["text"]

    tests = document.get("tests")
    require(isinstance(tests, dict) and bool(tests), "corpus tests are missing")
    return Corpus(
        fixtures=fixtures,
        workspace_id=workspace_id,
        workspace_revision=workspace_revision,
        target=copy.deepcopy(target),
        options=copy.deepcopy(options),
        dependencies=copy.deepcopy(dependencies),
        workspace_texts=workspace_texts,
        variants=variants,
        variant_name_by_digest=by_digest,
        tests=copy.deepcopy(tests),
    )


def base_result(
    request: Any,
    *,
    status: str,
    payload: dict[str, Any] | None = None,
    error: dict[str, Any] | None = None,
    snapshot_id: str | None = None,
    revision: int | None = None,
    published_revision: int | None = None,
) -> dict[str, Any]:
    source = request if isinstance(request, dict) else {}
    request_id = source.get("request_id")
    if not isinstance(request_id, str) or _REQUEST_ID_RE.fullmatch(
        request_id
    ) is None:
        request_id = "req:invalid"
    cancellation_token = source.get("cancellation_token")
    if not isinstance(
        cancellation_token,
        str,
    ) or _CANCELLATION_TOKEN_RE.fullmatch(cancellation_token) is None:
        cancellation_token = "ct:00000000000000000000000000000000"
    operation = source.get("op")
    if not isinstance(operation, str) or not 1 <= len(operation) <= 256:
        operation = "cancel"
    return {
        "schema": SCHEMA_NAME,
        "schema_major": 1,
        "schema_minor": 0,
        "kind": "result",
        "request_id": request_id,
        "cancellation_token": cancellation_token,
        "op": operation,
        "status": status,
        "snapshot_id": snapshot_id,
        "revision": revision,
        "published_revision": published_revision,
        "payload": payload,
        "error": error,
    }


def error_object(code: str, details: dict[str, Any] | None) -> dict[str, Any]:
    return {
        "code": code,
        "message": ERROR_MESSAGES[code],
        "retryable": RETRYABLE_ERRORS.get(code, False),
        "details": details,
    }


@dataclass
class OperationRecord:
    request: Any
    state: str = "queued"
    result: dict[str, Any] | None = None
    cancellation_token: str | None = None
    op: str | None = None
    submitted_at: float = field(default_factory=time.monotonic)


@dataclass
class SubmitOutcome:
    record: OperationRecord | None
    immediate: dict[str, Any] | None = None


class CompilerQueryEngine:
    """Thread-safe compiler-query state machine and fixture-backed mock."""

    def __init__(
        self,
        contract_dir: Path,
        *,
        cancel_window_ms: int = 100,
        logger: Any = None,
    ) -> None:
        self.contract_dir = contract_dir
        schema = load_json(contract_dir / "schema" / "compiler-query.v1.schema.json")
        self.schema = schema
        revision_limit = schema["$defs"]["revision"]["maximum"]
        require(
            isinstance(revision_limit, int) and not isinstance(revision_limit, bool),
            "contract revision limit is invalid",
        )
        self.max_revision = revision_limit
        self.validator = SchemaValidator(schema)
        self.corpus = load_corpus(contract_dir, self.validator)
        self.cancel_window_ms = max(0, cancel_window_ms)
        self.logger = logger or (lambda _message: None)
        self.lock = threading.RLock()
        self.workspace_revision = self.corpus.workspace_revision
        # Installed snapshots and their source maps are immutable.
        self.snapshots: dict[str, dict[str, Any]] = {}
        self.snapshot_texts: dict[str, dict[str, str]] = {}
        self.head_snapshot_id: str | None = None
        self.published: dict[str, dict[str, Any]] = {}
        self.published_revision: int | None = None
        self.published_snapshot_id: str | None = None
        self.requests: dict[str, OperationRecord] = {}

    # -- public request lifecycle -----------------------------------------

    def submit(self, request: Any) -> SubmitOutcome:
        """Register a request and either return a cached result or a record."""

        with self.lock:
            request_id = request.get("request_id") if isinstance(request, dict) else None
            if isinstance(request_id, str) and request_id in self.requests:
                existing = self.requests[request_id]
                if (
                    _json_identical(existing.request, request)
                    and existing.result is not None
                ):
                    return SubmitOutcome(None, copy.deepcopy(existing.result))
                return SubmitOutcome(
                    None,
                    self._error(
                        request,
                        "E_DUPLICATE_REQUEST",
                        details={"request_id": request_id},
                    ),
                )

            token = (
                request.get("cancellation_token")
                if isinstance(request, dict)
                else None
            )
            operation = request.get("op") if isinstance(request, dict) else None
            record = OperationRecord(
                request=copy.deepcopy(request),
                state="queued",
                cancellation_token=token if isinstance(token, str) else None,
                op=operation if isinstance(operation, str) else None,
            )
            if isinstance(request_id, str):
                self.requests[request_id] = record
            return SubmitOutcome(record)

    def run(self, record: OperationRecord, *, delay_ms: int | None = None) -> dict[str, Any]:
        """Execute one registered request, honoring cancellation before commit."""

        request = record.request
        cancellable = record.op in CANCELLABLE_OPERATIONS
        if cancellable:
            wait_ms = self.cancel_window_ms if delay_ms is None else max(0, delay_ms)
            self._wait_cancel_window(record, wait_ms)

        with self.lock:
            if record.state == "cancelled":
                result = self._cancelled_result(request)
                record.result = copy.deepcopy(result)
                return result
            record.state = "running"
            if not cancellable:
                result = self._execute_checked(request, record)
                return copy.deepcopy(self._complete(record, result))

        result = self._execute_checked(request, record)
        with self.lock:
            result = self._complete(record, result)
        return copy.deepcopy(result)

    def _complete(
        self,
        record: OperationRecord,
        result: dict[str, Any],
    ) -> dict[str, Any]:
        """Cache the terminal result under the lock, alongside any state changes."""

        if record.result is not None:
            return record.result
        if record.state == "cancelled":
            result = self._cancelled_result(record.request)
        else:
            record.state = "completed"
        record.result = result
        return result

    def complete_internal_error(self, record: OperationRecord) -> dict[str, Any]:
        """Finalize an unexpected failure using the normal cancellation rules."""

        with self.lock:
            result = self._error(record.request, "E_INTERNAL", details=None)
            return copy.deepcopy(self._complete(record, result))

    def run_tool_call(self, request: Any, *, delay_ms: int | None = None) -> dict[str, Any]:
        """Convenience path used for synchronous tools such as ``cancel``."""

        submitted = self.submit(request)
        if submitted.immediate is not None:
            return submitted.immediate
        assert submitted.record is not None
        return self.run(submitted.record, delay_ms=delay_ms)

    def _wait_cancel_window(self, record: OperationRecord, wait_ms: int) -> None:
        deadline = time.monotonic() + (wait_ms / 1000.0)
        while True:
            with self.lock:
                if record.state == "cancelled":
                    return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(remaining, 0.01))

    def cancel(
        self,
        target_request_id: str,
        target_cancellation_token: str | None,
        mode: str,
        *,
        allow_tokenless: bool = False,
    ) -> str:
        """Apply one cancellation transition and return the acknowledgement."""

        with self.lock:
            target = self.requests.get(target_request_id)
            if target is None:
                return "not_found"
            if target_cancellation_token is None:
                if not allow_tokenless:
                    raise EngineError(
                        "E_CANCEL_TOKEN_MISMATCH",
                        details={"target_request_id": target_request_id},
                    )
            elif target.cancellation_token != target_cancellation_token:
                raise EngineError(
                    "E_CANCEL_TOKEN_MISMATCH",
                    details={"target_request_id": target_request_id},
                )
            if target.op not in CANCELLABLE_OPERATIONS:
                return "not_cancellable"
            if target.state == "cancelled":
                return "already_cancelled"
            if target.state == "completed":
                return "too_late"
            target.state = "cancelled"
            return "cancelled"

    def notify_cancelled(
        self,
        target_request_id: str,
        target_cancellation_token: str | None,
        mode: str,
        *,
        allow_tokenless: bool = False,
    ) -> str | None:
        """Best-effort cancellation from a JSON-RPC notification."""

        try:
            ack = self.cancel(
                target_request_id,
                target_cancellation_token,
                mode,
                allow_tokenless=allow_tokenless,
            )
        except EngineError as error:
            self.logger(
                f"cancellation notification rejected: {error.code} "
                f"target={target_request_id}"
            )
            return None
        if ack in {"not_found", "too_late", "not_cancellable"}:
            self.logger(
                f"cancellation notification ignored: {ack} target={target_request_id}"
            )
        return ack

    # -- result helpers ----------------------------------------------------

    def _error(
        self,
        request: Any,
        code: str,
        *,
        details: dict[str, Any] | None,
        snapshot_id: str | None = None,
        revision: int | None = None,
    ) -> dict[str, Any]:
        operation = request.get("op") if isinstance(request, dict) else None
        published = (
            self.published_revision
            if operation in {"check", "diagnostics"}
            else None
        )
        if (
            isinstance(request, dict)
            and operation not in OPERATION_SET
            and code != "E_UNKNOWN_OP"
        ):
            request = copy.deepcopy(request)
            request["op"] = "cancel"
        return base_result(
            request,
            status="error",
            payload=None,
            error=error_object(code, details),
            snapshot_id=snapshot_id,
            revision=revision,
            published_revision=published,
        )

    def _ok(
        self,
        request: dict[str, Any],
        payload: dict[str, Any],
        *,
        snapshot: dict[str, Any] | None = None,
        published_revision: int | None = None,
    ) -> dict[str, Any]:
        return base_result(
            request,
            status="ok",
            payload=payload,
            error=None,
            snapshot_id=snapshot["snapshot_id"] if snapshot is not None else None,
            revision=snapshot["revision"] if snapshot is not None else None,
            published_revision=published_revision,
        )

    def request_error(
        self,
        request: Any,
        code: str,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self.lock:
            return self._error(request, code, details=details)

    def _cancelled_result(self, request: Any) -> dict[str, Any]:
        payload = request.get("payload", {}) if isinstance(request, dict) else {}
        snapshot_id = payload.get("snapshot_id") if isinstance(payload, dict) else None
        snapshot = (
            self.snapshots.get(snapshot_id) if isinstance(snapshot_id, str) else None
        )
        return self._error(
            request,
            "E_CANCELLED",
            details=None,
            snapshot_id=snapshot_id if snapshot is not None else None,
            revision=snapshot["revision"] if snapshot is not None else None,
        )

    def _execute_checked(
        self,
        request: Any,
        record: OperationRecord,
    ) -> dict[str, Any]:
        if not isinstance(request, dict):
            return self._error({}, "E_INVALID_REQUEST", details={"reason": "envelope"})
        version = (
            request.get("schema"),
            request.get("schema_major"),
            request.get("schema_minor"),
        )
        if version != (SCHEMA_NAME, 1, 0):
            return self._error(
                request,
                "E_UNSUPPORTED_VERSION",
                details={"supported_major": 1, "supported_minor": 0},
            )
        try:
            self.validator.validate_def(request, "request_envelope_base")
        except ValidationError:
            return self._error(request, "E_INVALID_REQUEST", details={"reason": "schema"})

        operation = request["op"]
        if operation not in OPERATION_SET:
            return self._error(request, "E_UNKNOWN_OP", details=None)
        limit_violation = self._request_limit_violation(request)
        if limit_violation is not None:
            return self._error(
                request,
                "E_LIMIT_EXCEEDED",
                details=limit_violation,
            )
        try:
            self.validator.validate_def(request, "request_envelope")
        except ValidationError:
            return self._error(request, "E_INVALID_REQUEST", details={"reason": "schema"})

        handlers = {
            "open_snapshot": self._open_snapshot,
            "update_overlay": self._update_overlay,
            "check": self._check,
            "diagnostics": self._diagnostics,
            "hover_or_symbols": self._hover_or_symbols,
            "run_test": self._run_test,
            "cancel": self._cancel,
        }
        try:
            return handlers[operation](request, record)
        except EngineError as error:
            return self._error(
                request,
                error.code,
                details=error.details,
                snapshot_id=error.snapshot_id,
                revision=error.revision,
            )

    # -- snapshot helpers --------------------------------------------------

    @staticmethod
    def _request_limit_violation(request: dict[str, Any]) -> dict[str, Any] | None:
        payload = request.get("payload")
        if not isinstance(payload, dict):
            return None
        operation = request.get("op")
        if operation == "open_snapshot":
            sources = payload.get("sources")
            if isinstance(sources, list) and len(sources) > MAX_SNAPSHOT_FILES:
                return {
                    "resource": "snapshot_files",
                    "limit": MAX_SNAPSHOT_FILES,
                    "actual": len(sources),
                }
        elif operation == "update_overlay":
            mutations = payload.get("mutations")
            if (
                isinstance(mutations, list)
                and len(mutations) > MAX_OVERLAY_MUTATIONS
            ):
                return {
                    "resource": "overlay_mutations",
                    "limit": MAX_OVERLAY_MUTATIONS,
                    "actual": len(mutations),
                }
        elif operation == "hover_or_symbols":
            query = payload.get("query")
            if isinstance(query, dict) and query.get("kind") == "symbols":
                limit = query.get("limit")
                if (
                    isinstance(limit, int)
                    and not isinstance(limit, bool)
                    and limit > MAX_QUERY_SYMBOLS
                ):
                    return {
                        "resource": "query_symbols",
                        "limit": MAX_QUERY_SYMBOLS,
                        "actual": limit,
                    }
        elif operation == "run_test":
            timeout_ms = payload.get("timeout_ms")
            if (
                isinstance(timeout_ms, int)
                and not isinstance(timeout_ms, bool)
                and timeout_ms > MAX_TEST_TIMEOUT_MS
            ):
                return {
                    "resource": "test_timeout_ms",
                    "limit": MAX_TEST_TIMEOUT_MS,
                    "actual": timeout_ms,
                }
        return None

    def _install_snapshot(
        self,
        snapshot: dict[str, Any],
        files: dict[str, str],
    ) -> None:
        snapshot_id = snapshot["snapshot_id"]
        existing = self.snapshots.get(snapshot_id)
        require(
            existing is None or existing == snapshot,
            f"snapshot {snapshot_id!r} was already registered with different inputs",
        )
        self.snapshots[snapshot_id] = snapshot
        self.snapshot_texts[snapshot_id] = files

    def _make_snapshot(
        self,
        *,
        workspace_revision: int,
        overlay_revision: int,
        revision: int,
        parent_snapshot_id: str | None,
        target: dict[str, Any],
        options: dict[str, Any],
        files: dict[str, str],
        dependencies: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if revision > self.max_revision:
            raise EngineError(
                "E_LIMIT_EXCEEDED",
                details={
                    "resource": "revision",
                    "limit": self.max_revision,
                    "actual": revision,
                },
            )
        if overlay_revision > self.max_revision:
            raise EngineError(
                "E_LIMIT_EXCEEDED",
                details={
                    "resource": "overlay_revision",
                    "limit": self.max_revision,
                    "actual": overlay_revision,
                },
            )
        normalized_options = {
            "profile": options["profile"],
            "features": sorted(options["features"]),
        }
        if dependencies is None:
            dependencies = self.corpus.dependencies
        normalized_dependencies = sorted(
            (copy.deepcopy(dependency) for dependency in dependencies),
            key=lambda dependency: dependency["package"],
        )
        require(
            len({dependency["package"] for dependency in normalized_dependencies})
            == len(normalized_dependencies),
            "snapshot dependencies must be unique",
        )
        entries = [
            {"path": path, "digest": text_digest(files[path])}
            for path in sorted(files)
        ]
        descriptor = {
            "workspace_id": self.corpus.workspace_id,
            "workspace_revision": workspace_revision,
            "overlay_revision": overlay_revision,
            "revision": revision,
            "parent_snapshot_id": parent_snapshot_id,
            "target": target,
            "options": normalized_options,
            "files": entries,
            "dependencies": normalized_dependencies,
        }
        hexdigest = sha256_bytes(canonical_json(descriptor).encode("utf-8"))
        snapshot_id = "snp:" + hexdigest
        return {
            "snapshot_id": snapshot_id,
            "workspace_id": self.corpus.workspace_id,
            "workspace_revision": workspace_revision,
            "overlay_revision": overlay_revision,
            "revision": revision,
            "parent_snapshot_id": parent_snapshot_id,
            "target": copy.deepcopy(target),
            "options": normalized_options,
            "files": entries,
            "dependencies": normalized_dependencies,
            "input_digest": "sha256:" + hexdigest,
        }

    def _head(self) -> dict[str, Any] | None:
        if self.head_snapshot_id is None:
            return None
        return self.snapshots.get(self.head_snapshot_id)

    def _snapshot_for(self, payload: dict[str, Any]) -> dict[str, Any]:
        snapshot_id = payload.get("snapshot_id")
        snapshot = self.snapshots.get(snapshot_id)
        if snapshot is None:
            raise EngineError("E_SNAPSHOT_NOT_FOUND")
        requested = payload.get("revision")
        if requested != snapshot["revision"]:
            head = self._head()
            raise EngineError(
                "E_STALE_REVISION",
                details={
                    "requested_revision": requested,
                    "head_revision": head["revision"] if head else None,
                    "head_snapshot_id": head["snapshot_id"] if head else None,
                },
                snapshot_id=snapshot["snapshot_id"],
                revision=snapshot["revision"],
            )
        return snapshot

    def _stale_snapshot(
        self,
        snapshot: dict[str, Any],
        requested_revision: int,
    ) -> None:
        head = self._head()
        raise EngineError(
            "E_STALE_REVISION",
            details={
                "requested_revision": requested_revision,
                "head_revision": head["revision"] if head else None,
                "head_snapshot_id": head["snapshot_id"] if head else None,
            },
            snapshot_id=snapshot["snapshot_id"],
            revision=snapshot["revision"],
        )

    def _variant_for_text(self, text: str) -> dict[str, Any] | None:
        name = self.corpus.variant_name_by_digest.get(text_digest(text))
        return self.corpus.variants.get(name) if name is not None else None

    def _diagnostic(
        self,
        template: dict[str, Any],
        text: str,
        file: str,
        revision: int,
    ) -> dict[str, Any]:
        fixes = [
            {
                "title": raw_fix["title"],
                "span": make_span(
                    text,
                    file,
                    raw_fix["start_byte"],
                    raw_fix["end_byte"],
                ),
                "replacement": raw_fix["replacement"],
            }
            for raw_fix in template.get("fixes", [])
        ]
        fixes.sort(key=fix_sort_key)
        diagnostic = {
            "severity": template["severity"],
            "code": template["code"],
            "message": template["message"],
            "span": make_span(
                text,
                file,
                template["start_byte"],
                template["end_byte"],
            ),
            "revision": revision,
            "fixes": fixes,
        }
        if "hint" in template:
            diagnostic["hint"] = template["hint"]
        return diagnostic

    def diagnostics_for(
        self,
        snapshot: dict[str, Any],
        mode: str = "full",
    ) -> list[dict[str, Any]]:
        return self._diagnostics_for_files(
            snapshot,
            self.snapshot_texts[snapshot["snapshot_id"]],
            mode,
        )

    def _diagnostics_for_files(
        self,
        snapshot: dict[str, Any],
        files: dict[str, str],
        mode: str,
    ) -> list[dict[str, Any]]:
        require(mode in CHECK_MODES, f"invalid check mode {mode!r}")
        diagnostics: list[dict[str, Any]] = []
        for file in sorted(files):
            variant = self._variant_for_text(files[file])
            if variant is None:
                continue
            for template in variant["diagnostics"]:
                if mode not in template["modes"]:
                    continue
                diagnostics.append(
                    self._diagnostic(
                        template,
                        files[file],
                        file,
                        snapshot["revision"],
                    )
                )
        diagnostics.sort(key=diagnostic_sort_key)
        return diagnostics

    # -- operations -------------------------------------------------------

    def _next_open_revision(self, requested_revision: int) -> int:
        if requested_revision < self.workspace_revision:
            raise EngineError(
                "E_STALE_REVISION",
                details={
                    "requested_revision": requested_revision,
                    "head_revision": self.workspace_revision,
                    "head_snapshot_id": self.head_snapshot_id,
                },
            )
        head = self._head()
        if head is None:
            return requested_revision
        return max(requested_revision, head["revision"] + 1)

    def _open_snapshot(
        self,
        request: dict[str, Any],
        record: OperationRecord,
    ) -> dict[str, Any]:
        payload = request["payload"]
        if payload["workspace_id"] != self.corpus.workspace_id:
            raise EngineError("E_SNAPSHOT_NOT_FOUND")
        requested_revision = payload["workspace_revision"]
        with self.lock:
            if record.state == "cancelled":
                return self._cancelled_result(request)
            head_id = self.head_snapshot_id
            revision = self._next_open_revision(requested_revision)

        features = payload["options"]["features"]
        if features != sorted(features):
            raise EngineError(
                "E_INVALID_REQUEST",
                details={"reason": "unsorted features"},
            )
        dependencies = payload.get("dependencies")
        if dependencies is not None:
            names = [dependency["package"] for dependency in dependencies]
            if len(names) != len(set(names)):
                raise EngineError(
                    "E_INVALID_REQUEST",
                    details={"reason": "duplicate dependencies"},
                )
        if "sources" in payload:
            files: dict[str, str] = {}
            for source in payload["sources"]:
                path = source["path"]
                try:
                    validate_path(path)
                except ValueError:
                    raise EngineError(
                        "E_INVALID_REQUEST",
                        details={"reason": "source path"},
                    )
                if path in files:
                    raise EngineError(
                        "E_INVALID_REQUEST",
                        details={"reason": "duplicate source path"},
                    )
                if source["text_sha256"] != text_digest(source["text"]):
                    raise EngineError(
                        "E_INVALID_REQUEST",
                        details={"reason": "source digest"},
                    )
                files[path] = source["text"]
            if not files:
                raise EngineError(
                    "E_INVALID_REQUEST",
                    details={"reason": "empty sources"},
                )
        else:
            files = dict(self.corpus.workspace_texts)

        while True:
            snapshot = self._make_snapshot(
                workspace_revision=requested_revision,
                overlay_revision=0,
                revision=revision,
                parent_snapshot_id=None,
                target=payload["target"],
                options=payload["options"],
                files=files,
                dependencies=dependencies,
            )
            result = self._ok(
                request, {"snapshot": copy.deepcopy(snapshot)}, snapshot=snapshot
            )
            with self.lock:
                if record.state == "cancelled":
                    return self._cancelled_result(request)
                if head_id == self.head_snapshot_id:
                    self._install_snapshot(snapshot, files)
                    self.workspace_revision = requested_revision
                    self.head_snapshot_id = snapshot["snapshot_id"]
                    return self._complete(record, result)
                # The digest includes the logical revision. Rebuild against the new head.
                head_id = self.head_snapshot_id
                revision = self._next_open_revision(requested_revision)

    def _update_overlay(
        self,
        request: dict[str, Any],
        record: OperationRecord,
    ) -> dict[str, Any]:
        payload = request["payload"]
        snapshot_id = payload["snapshot_id"]
        with self.lock:
            if record.state == "cancelled":
                return self._cancelled_result(request)
            snapshot = self.snapshots.get(snapshot_id)
            if snapshot is None:
                raise EngineError("E_SNAPSHOT_NOT_FOUND")
            if (
                snapshot_id != self.head_snapshot_id
                or payload["expected_revision"] != snapshot["revision"]
            ):
                self._stale_snapshot(snapshot, payload["expected_revision"])
            base_files = self.snapshot_texts[snapshot_id]

        files = dict(base_files)
        seen: set[str] = set()
        mutations = payload["mutations"]
        for mutation in mutations:
            path = mutation["path"]
            try:
                validate_path(path)
            except ValueError:
                raise EngineError(
                    "E_INVALID_REQUEST",
                    details={"reason": "overlay path"},
                )
            if path in seen:
                raise EngineError(
                    "E_INVALID_REQUEST",
                    details={"reason": "duplicate overlay path"},
                )
            seen.add(path)
            if mutation.get("delete") is True:
                if path not in files:
                    raise EngineError(
                        "E_INVALID_REQUEST",
                        details={"reason": "delete missing path"},
                    )
                del files[path]
            else:
                if mutation["text_sha256"] != text_digest(mutation["text"]):
                    raise EngineError(
                        "E_INVALID_REQUEST",
                        details={"reason": "overlay digest"},
                    )
                files[path] = mutation["text"]

        if len(files) > MAX_SNAPSHOT_FILES:
            raise EngineError(
                "E_LIMIT_EXCEEDED",
                details={"resource": "snapshot_files", "limit": MAX_SNAPSHOT_FILES},
            )
        new_snapshot = self._make_snapshot(
            workspace_revision=snapshot["workspace_revision"],
            overlay_revision=snapshot["overlay_revision"] + 1,
            revision=snapshot["revision"] + 1,
            parent_snapshot_id=snapshot_id,
            target=snapshot["target"],
            options=snapshot["options"],
            files=files,
            dependencies=snapshot["dependencies"],
        )
        applied = [
            {
                "path": mutation["path"],
                "action": "delete" if mutation.get("delete") is True else "write",
            }
            for mutation in mutations
        ]
        applied.sort(key=lambda item: (item["path"], item["action"]))
        result = self._ok(
            request,
            {
                "snapshot": copy.deepcopy(new_snapshot),
                "applied_mutations": applied,
            },
            snapshot=new_snapshot,
        )
        with self.lock:
            if record.state == "cancelled":
                return self._cancelled_result(request)
            if snapshot_id != self.head_snapshot_id:
                self._stale_snapshot(snapshot, payload["expected_revision"])
            self._install_snapshot(new_snapshot, files)
            self.head_snapshot_id = new_snapshot["snapshot_id"]
            return self._complete(record, result)

    def _check(
        self,
        request: dict[str, Any],
        record: OperationRecord,
    ) -> dict[str, Any]:
        payload = request["payload"]
        with self.lock:
            if record.state == "cancelled":
                return self._cancelled_result(request)
            snapshot = self._snapshot_for(payload)
            files = self.snapshot_texts[snapshot["snapshot_id"]]

        diagnostics = self._diagnostics_for_files(
            snapshot,
            files,
            payload["mode"],
        )
        summary = severity_summary(diagnostics)
        digest = semantic_digest(
            snapshot["target"],
            snapshot["options"],
            diagnostics,
            summary,
        )
        with self.lock:
            if record.state == "cancelled":
                return self._cancelled_result(request)
            record.state = "publishing"
            published = False
            if payload["publish"]:
                if (
                    self.published_revision is None
                    or snapshot["revision"] >= self.published_revision
                ):
                    published = True
                    self.published[snapshot["snapshot_id"]] = {
                        "diagnostics": copy.deepcopy(diagnostics),
                        "summary": copy.deepcopy(summary),
                        "semantic_digest": digest,
                        "revision": snapshot["revision"],
                    }
                    self.published_revision = snapshot["revision"]
                    self.published_snapshot_id = snapshot["snapshot_id"]
            result = self._ok(
                request,
                {
                    "diagnostics": diagnostics,
                    "summary": summary,
                    "published": published,
                    "semantic_digest": digest,
                },
                snapshot=snapshot,
                published_revision=self.published_revision,
            )
            return self._complete(record, result)

    def _diagnostics(
        self,
        request: dict[str, Any],
        _record: OperationRecord,
    ) -> dict[str, Any]:
        payload = request["payload"]
        snapshot = self._snapshot_for(payload)
        published = self.published.get(snapshot["snapshot_id"])
        if published is None:
            raise EngineError(
                "E_DIAGNOSTICS_NOT_PUBLISHED",
                details={"snapshot_id": snapshot["snapshot_id"]},
                snapshot_id=snapshot["snapshot_id"],
                revision=snapshot["revision"],
            )
        return self._ok(
            request,
            {
                "diagnostics": copy.deepcopy(published["diagnostics"]),
                "summary": copy.deepcopy(published["summary"]),
                "is_current": self.published_snapshot_id == snapshot["snapshot_id"],
                "semantic_digest": published["semantic_digest"],
            },
            snapshot=snapshot,
            published_revision=self.published_revision,
        )

    def _hover_or_symbols(
        self,
        request: dict[str, Any],
        record: OperationRecord,
    ) -> dict[str, Any]:
        payload = request["payload"]
        with self.lock:
            if record.state == "cancelled":
                return self._cancelled_result(request)
            snapshot = self._snapshot_for(payload)
            files = self.snapshot_texts[snapshot["snapshot_id"]]
        query = payload["query"]
        if query["kind"] == "hover":
            position = query["position"]
            file = position["file"]
            if file not in files:
                raise EngineError(
                    "E_INVALID_REQUEST",
                    details={"reason": "unknown file"},
                )
            text = files[file]
            try:
                offset = position_offset(text, position["line"], position["column"])
            except ValueError:
                raise EngineError(
                    "E_INVALID_REQUEST",
                    details={"reason": "position"},
                )
            variant = self._variant_for_text(text)
            candidates = []
            if variant is not None:
                for hover in variant["hovers"]:
                    if hover["range_start_byte"] <= offset < hover["range_end_byte"]:
                        candidates.append(hover)
            if candidates:
                hover = min(
                    candidates,
                    key=lambda item: (
                        item["range_end_byte"] - item["range_start_byte"],
                        item["range_start_byte"],
                    ),
                )
                result = {
                    "kind": "hover",
                    "contents": copy.deepcopy(hover["contents"]),
                    "range": make_span(
                        text,
                        file,
                        hover["range_start_byte"],
                        hover["range_end_byte"],
                    ),
                    "symbol_name": hover.get("symbol_name"),
                }
            else:
                result = {
                    "kind": "hover",
                    "contents": None,
                    "range": None,
                    "symbol_name": None,
                }
            return self._ok(request, {"result": result}, snapshot=snapshot)

        scope = query["scope"]
        if scope == "document":
            file = query["file"]
            if file not in files:
                raise EngineError(
                    "E_INVALID_REQUEST",
                    details={"reason": "unknown file"},
                )
            sources = [(file, files[file])]
        else:
            sources = [(path, files[path]) for path in sorted(files)]
        symbols: list[dict[str, Any]] = []
        for file, text in sources:
            variant = self._variant_for_text(text)
            if variant is None:
                continue
            for raw in variant["symbols"]:
                if query["text"] is not None and query["text"] not in raw["name"]:
                    continue
                symbols.append(
                    {
                        "name": raw["name"],
                        "kind": raw["kind"],
                        "span": make_span(
                            text,
                            file,
                            raw["start_byte"],
                            raw["end_byte"],
                        ),
                        "container": raw.get("container"),
                        "signature": raw.get("signature"),
                    }
                )
        symbols.sort(key=symbol_sort_key)
        truncated = len(symbols) > query["limit"]
        symbols = symbols[: query["limit"]]
        return self._ok(
            request,
            {
                "result": {
                    "kind": "symbols",
                    "symbols": symbols,
                    "truncated": truncated,
                }
            },
            snapshot=snapshot,
        )

    def _run_test(
        self,
        request: dict[str, Any],
        record: OperationRecord,
    ) -> dict[str, Any]:
        payload = request["payload"]
        with self.lock:
            if record.state == "cancelled":
                return self._cancelled_result(request)
            snapshot = self._snapshot_for(payload)
            files = self.snapshot_texts[snapshot["snapshot_id"]]
        test_id = payload["test_id"]
        if test_id not in self.corpus.tests:
            raise EngineError(
                "E_TEST_NOT_FOUND",
                details={"test_id": test_id},
            )
        file, separator, test_name = test_id.partition("::")
        test_variant = (
            self._variant_for_text(files[file])
            if separator and file in files
            else None
        )
        if test_variant is None or not any(
            symbol["kind"] == "test" and symbol["name"] == test_name
            for symbol in test_variant["symbols"]
        ):
            raise EngineError(
                "E_TEST_NOT_FOUND",
                details={
                    "test_id": test_id,
                    "reason": "test is absent from snapshot",
                },
            )
        main_text = files.get("src/main.kova")
        variant_name = (
            self.corpus.variant_name_by_digest.get(text_digest(main_text))
            if main_text is not None
            else None
        )
        outcomes = self.corpus.tests[test_id]
        if variant_name is None or variant_name not in outcomes:
            raise EngineError(
                "E_TEST_NOT_FOUND",
                details={
                    "test_id": test_id,
                    "reason": "no matching fixture outcome",
                },
            )
        outcome = outcomes[variant_name]
        timed_out = outcome.get("duration_ms", 0) > payload["timeout_ms"]
        diagnostics = []
        for template in outcome.get("diagnostics", []):
            diagnostic_file = template.get("file", "src/main.kova")
            if diagnostic_file not in files:
                raise EngineError(
                    "E_INVALID_REQUEST",
                    details={"reason": "unknown test diagnostic file"},
                )
            diagnostics.append(
                self._diagnostic(
                    template,
                    files[diagnostic_file],
                    diagnostic_file,
                    snapshot["revision"],
                )
            )
        diagnostics.sort(key=diagnostic_sort_key)
        return self._ok(
            request,
            {
                "test_id": test_id,
                "outcome": "timed_out" if timed_out else outcome["outcome"],
                "seed": payload["seed"],
                "attempts": 1,
                "exit_code": None if timed_out else outcome.get("exit_code"),
                "duration_ms": (
                    payload["timeout_ms"]
                    if timed_out
                    else outcome.get("duration_ms", 0)
                ),
                "stdout": "" if timed_out else outcome.get("stdout", ""),
                "stderr": "" if timed_out else outcome.get("stderr", ""),
                "stdout_truncated": (
                    False
                    if timed_out
                    else bool(outcome.get("stdout_truncated", False))
                ),
                "stderr_truncated": (
                    False
                    if timed_out
                    else bool(outcome.get("stderr_truncated", False))
                ),
                "diagnostics": diagnostics,
                "replay": {"seed": payload["seed"]},
            },
            snapshot=snapshot,
        )

    def _cancel(
        self,
        request: dict[str, Any],
        _record: OperationRecord,
    ) -> dict[str, Any]:
        payload = request["payload"]
        target_id = payload["target_request_id"]
        ack = self.cancel(
            target_id,
            payload["target_cancellation_token"],
            payload["mode"],
        )
        return self._ok(
            request,
            {
                "target_request_id": target_id,
                "state": ack,
                "mode": payload["mode"],
            },
        )

    # -- test/diagnostic helpers ------------------------------------------

    def snapshot(self, snapshot_id: str) -> dict[str, Any] | None:
        with self.lock:
            value = self.snapshots.get(snapshot_id)
            return copy.deepcopy(value) if value is not None else None

    def state(self) -> dict[str, Any]:
        with self.lock:
            return {
                "workspace_revision": self.workspace_revision,
                "head_snapshot_id": self.head_snapshot_id,
                "published_revision": self.published_revision,
                "published_snapshot_id": self.published_snapshot_id,
                "snapshot_count": len(self.snapshots),
            }


def contract_dir_from_environment() -> Path:
    override = os.environ.get("KEEL_COMPILER_QUERY_CONTRACT")
    if override:
        return Path(override).expanduser().resolve()
    return Path(__file__).resolve().parents[2] / "contracts" / "compiler-query"


def _iter_refs(node: Any) -> Iterable[str]:
    if isinstance(node, dict):
        reference = node.get("$ref")
        if isinstance(reference, str) and reference.startswith("#/$defs/"):
            yield reference[len("#/$defs/") :]
        for child in node.values():
            yield from _iter_refs(child)
    elif isinstance(node, list):
        for child in node:
            yield from _iter_refs(child)


def select_schema_definitions(
    schema: dict[str, Any],
    roots: Iterable[str],
) -> dict[str, Any]:
    """Collect transitive local definitions needed by a standalone schema."""

    definitions = schema["$defs"]
    selected: dict[str, Any] = {}
    pending = list(roots)
    while pending:
        name = pending.pop()
        if name in selected:
            continue
        if name not in definitions:
            raise RuntimeError(f"schema definition {name!r} is missing")
        value = copy.deepcopy(definitions[name])
        selected[name] = value
        pending.extend(_iter_refs(value))
    return selected
