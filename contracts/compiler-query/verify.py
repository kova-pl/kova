#!/usr/bin/env python3
"""Deterministic conformance verifier for the Kovar compiler-query v1 contract.

The script intentionally depends only on the Python standard library. It
validates the canonical JSON Schema, executes the fixture state machines, and
checks cold one-shot versus warm query parity.
"""

from __future__ import annotations

import bisect
import copy
import hashlib
import json
import re
import sys
import traceback
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parent
SCHEMA_PATH = ROOT / "schema" / "compiler-query.v1.schema.json"
TOOLS_PATH = ROOT / "schema" / "mcp-tools.v1.json"
FIXTURES = ROOT / "fixtures"
CORPUS_PATH = FIXTURES / "corpus" / "demo.json"
SCENARIO_DIR = FIXTURES / "scenarios"
PARITY_DIR = FIXTURES / "parity"
SCHEMA_NAME = "kovar.compiler-query.v1"
PARITY_SCHEMA = "kovar.compiler-query.parity.v1"
SCENARIO_SCHEMA = "kovar.compiler-query.scenario.v1"
CORPUS_SCHEMA = "kovar.compiler-query.corpus.v1"

OPS = (
    "open_snapshot",
    "update_overlay",
    "check",
    "diagnostics",
    "hover_or_symbols",
    "run_test",
    "cancel",
)

OPS_SET = frozenset(OPS)
CHECK_MODES = ("full", "syntax", "types")
CANCELLABLE_OPS = frozenset(
    {
        "open_snapshot",
        "update_overlay",
        "check",
        "hover_or_symbols",
        "run_test",
    }
)
MAX_SNAPSHOT_FILES = 100000

SEVERITY_RANK = {
    "error": 0,
    "warning": 1,
    "note": 2,
    "help": 3,
}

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

RETRYABLE = {
    "E_DIAGNOSTICS_NOT_PUBLISHED": True,
    "E_LIMIT_EXCEEDED": True,
}


class CheckFailure(Exception):
    """Raised when a contract invariant or fixture expectation fails."""


class ProtocolError(Exception):
    """A deterministic protocol error raised by the reference state machine."""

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
        raise CheckFailure(message)


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise CheckFailure(f"duplicate JSON object key: {key}")
        result[key] = value
    return result


def load_json(path: Path) -> Any:
    try:
        return json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=_reject_duplicate_keys,
        )
    except CheckFailure:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise CheckFailure(f"{path}: invalid JSON: {error}") from error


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


def semantic_digest(
    target: dict[str, Any],
    options: dict[str, Any],
    diagnostics: list[dict[str, Any]],
    summary: dict[str, int],
) -> str:
    projection = {
        "schema": "kovar.compiler-query.parity.v1",
        "target": target,
        "options": options,
        "summary": summary,
        "diagnostics": [_without_revision(item) for item in diagnostics],
    }
    return "sha256:" + sha256_bytes(canonical_json(projection).encode("utf-8"))


def _without_revision(diagnostic: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(diagnostic)
    result.pop("revision", None)
    return result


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


def _json_equal(left: Any, right: Any) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    return left == right


class ValidationError(CheckFailure):
    def __init__(self, path: str, message: str) -> None:
        super().__init__(f"{path}: {message}")
        self.path = path


class SchemaValidator:
    """Small JSON Schema 2020-12 subset sufficient for this contract."""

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
        except CheckFailure:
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

        if "enum" in schema and not any(_json_equal(value, item) for item in schema["enum"]):
            raise ValidationError(path, f"value {value!r} is not in the enum")

        if "type" in schema:
            allowed = schema["type"]
            types = allowed if isinstance(allowed, list) else [allowed]
            if not any(self._matches_type(value, name) for name in types):
                raise ValidationError(path, f"expected type {allowed!r}, got {type(value).__name__}")

        if isinstance(value, str):
            if "minLength" in schema and len(value) < schema["minLength"]:
                raise ValidationError(path, "string is too short")
            if "maxLength" in schema and len(value) > schema["maxLength"]:
                raise ValidationError(path, "string is too long")
            if "pattern" in schema and re.search(schema["pattern"], value) is None:
                raise ValidationError(path, f"string does not match {schema['pattern']!r}")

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
                        raise ValidationError(f"{path}[{index}]", "duplicate array item")
                    seen.add(encoded)
            if "items" in schema:
                for index, item in enumerate(value):
                    self.validate(item, schema["items"], f"{path}[{index}]")

        if isinstance(value, dict):
            required = schema.get("required", [])
            for key in required:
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
            for index, child in enumerate(schema["allOf"]):
                self.validate(value, child, path)

        if "oneOf" in schema:
            matches = 0
            for child in schema["oneOf"]:
                if self.is_valid(value, child, path):
                    matches += 1
            if matches != 1:
                raise ValidationError(path, f"expected exactly one oneOf match, got {matches}")

        if "anyOf" in schema:
            if not any(self.is_valid(value, child, path) for child in schema["anyOf"]):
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


def validate_span_in_text(text: str, span: dict[str, Any]) -> None:
    data = text.encode("utf-8")
    start = span["start_byte"]
    end = span["end_byte"]
    require(0 <= start <= end <= len(data), f"{span['file']}: byte span is outside the file")
    expected_start = offset_position(text, start)
    expected_end = offset_position(text, end)
    require(
        (span["start_line"], span["start_column"]) == expected_start,
        f"{span['file']}: start position does not match start_byte",
    )
    require(
        (span["end_line"], span["end_column"]) == expected_end,
        f"{span['file']}: end position does not match end_byte",
    )


def validate_path(path: str) -> None:
    require(isinstance(path, str) and path, "source path must be a non-empty string")
    require(not path.startswith("/"), f"source path must be relative: {path!r}")
    parts = path.split("/")
    require(all(part not in {"", ".", ".."} for part in parts), f"invalid source path: {path!r}")
    require("\\" not in path, f"source path must use POSIX separators: {path!r}")


class Corpus:
    def __init__(self, document: dict[str, Any], validator: SchemaValidator) -> None:
        require(document.get("schema") == CORPUS_SCHEMA, "corpus schema marker is invalid")
        workspace = document.get("workspace")
        require(isinstance(workspace, dict), "corpus workspace is missing")
        self.workspace_id = workspace.get("workspace_id")
        self.workspace_revision = workspace.get("workspace_revision")
        self.target = workspace.get("target")
        self.options = workspace.get("options")
        self.dependencies = workspace.get("dependencies", [])
        self.files = workspace.get("files")
        require(isinstance(self.workspace_id, str), "corpus workspace_id is invalid")
        require(isinstance(self.workspace_revision, int), "corpus workspace_revision is invalid")
        require(isinstance(self.files, dict) and self.files, "corpus files are missing")
        validator.validate_def(self.workspace_id, "workspace_id", "$.workspace.workspace_id")
        validator.validate_def(
            self.workspace_revision,
            "revision",
            "$.workspace.workspace_revision",
        )
        validator.validate_def(self.target, "target", "$.workspace.target")
        validator.validate_def(self.options, "options", "$.workspace.options")
        require(isinstance(self.dependencies, list), "corpus dependencies are invalid")
        for dependency in self.dependencies:
            validator.validate_def(
                dependency,
                "dependency_entry",
                "$.workspace.dependencies",
            )
        dependency_names = [dependency["package"] for dependency in self.dependencies]
        require(
            dependency_names == sorted(dependency_names),
            "workspace dependencies must be sorted by package",
        )
        require(
            len(dependency_names) == len(set(dependency_names)),
            "workspace dependencies must be unique",
        )
        features = self.options["features"]
        require(features == sorted(features), "workspace options features must be sorted")
        require(len(features) == len(set(features)), "workspace options features must be unique")

        variants = document.get("variants")
        require(isinstance(variants, dict) and variants, "corpus variants are missing")
        self.variants: dict[str, dict[str, Any]] = {}
        self.variant_name_by_digest: dict[str, str] = {}
        for name, raw in variants.items():
            require(isinstance(raw, dict), f"variant {name!r} is invalid")
            source = raw.get("source")
            require(isinstance(source, str), f"variant {name!r} has no source")
            source_path = FIXTURES / source
            try:
                text = source_path.read_text(encoding="utf-8")
            except OSError as error:
                raise CheckFailure(f"{source_path}: cannot read variant source: {error}") from error
            digest = text_digest(text)
            require(
                digest not in self.variant_name_by_digest,
                f"variants {self.variant_name_by_digest.get(digest)!r} and {name!r} have identical bytes",
            )
            variant = {
                "name": name,
                "source": source,
                "text": text,
                "digest": digest,
                "diagnostics": raw.get("diagnostics", []),
                "symbols": raw.get("symbols", []),
                "hovers": raw.get("hovers", []),
            }
            require(isinstance(variant["diagnostics"], list), f"variant {name!r} diagnostics are invalid")
            require(isinstance(variant["symbols"], list), f"variant {name!r} symbols are invalid")
            require(isinstance(variant["hovers"], list), f"variant {name!r} hovers are invalid")
            self._validate_variant(variant)
            self.variants[name] = variant
            self.variant_name_by_digest[digest] = name

        for path, variant_name in self.files.items():
            validate_path(path)
            require(variant_name in self.variants, f"workspace file {path!r} names an unknown variant")
        self.workspace_texts = {
            path: self.variants[name]["text"] for path, name in self.files.items()
        }

        tests = document.get("tests")
        require(isinstance(tests, dict) and tests, "corpus tests are missing")
        self.tests = tests
        for test_id, outcomes in tests.items():
            require(isinstance(test_id, str) and test_id, "test ID is invalid")
            require(isinstance(outcomes, dict) and outcomes, f"test {test_id!r} has no outcomes")
            for variant_name, outcome in outcomes.items():
                require(variant_name in self.variants, f"test {test_id!r} names an unknown variant")
                require(isinstance(outcome, dict), f"test {test_id!r} outcome is invalid")
                require(
                    outcome.get("outcome") in {"passed", "failed", "timed_out", "error"},
                    f"test {test_id!r} has an invalid outcome",
                )

    def _validate_variant(self, variant: dict[str, Any]) -> None:
        text = variant["text"]
        file = variant["source"]
        for diagnostic in variant["diagnostics"]:
            require(isinstance(diagnostic, dict), f"{file}: diagnostic is not an object")
            require(
                diagnostic.get("severity") in SEVERITY_RANK,
                f"{file}: diagnostic severity is invalid",
            )
            require(
                isinstance(diagnostic.get("code"), str) and diagnostic["code"],
                f"{file}: diagnostic code is invalid",
            )
            require(
                isinstance(diagnostic.get("message"), str) and diagnostic["message"],
                f"{file}: diagnostic message is invalid",
            )
            modes = diagnostic.get("modes", list(CHECK_MODES))
            require(
                isinstance(modes, list)
                and modes
                and modes == sorted(modes)
                and len(modes) == len(set(modes))
                and all(mode in CHECK_MODES for mode in modes),
                f"{file}: diagnostic modes are invalid",
            )
            diagnostic["modes"] = modes
            start = diagnostic.get("start_byte")
            end = diagnostic.get("end_byte")
            require(isinstance(start, int) and isinstance(end, int), f"{file}: diagnostic span is invalid")
            make_span(text, file, start, end)
            fixes = diagnostic.get("fixes", [])
            require(isinstance(fixes, list), f"{file}: diagnostic fixes are invalid")
            for fix in fixes:
                require(isinstance(fix, dict), f"{file}: fix is not an object")
                require(isinstance(fix.get("title"), str) and fix["title"], f"{file}: fix title is invalid")
                require(isinstance(fix.get("replacement"), str), f"{file}: fix replacement is invalid")
                fix_start = fix.get("start_byte")
                fix_end = fix.get("end_byte")
                require(
                    isinstance(fix_start, int) and isinstance(fix_end, int),
                    f"{file}: fix span is invalid",
                )
                make_span(text, file, fix_start, fix_end)
        for symbol in variant["symbols"]:
            require(isinstance(symbol, dict), f"{file}: symbol is not an object")
            require(isinstance(symbol.get("name"), str) and symbol["name"], f"{file}: symbol name is invalid")
            require(
                symbol.get("kind") in {
                    "function",
                    "struct",
                    "enum",
                    "trait",
                    "const",
                    "type",
                    "module",
                    "field",
                    "method",
                    "test",
                },
                f"{file}: symbol kind is invalid",
            )
            start = symbol.get("start_byte")
            end = symbol.get("end_byte")
            require(isinstance(start, int) and isinstance(end, int), f"{file}: symbol span is invalid")
            make_span(text, file, start, end)
        for hover in variant["hovers"]:
            require(isinstance(hover, dict), f"{file}: hover is not an object")
            offset = hover.get("offset")
            require(isinstance(offset, int), f"{file}: hover offset is invalid")
            offset_position(text, offset)
            start = hover.get("range_start_byte")
            end = hover.get("range_end_byte")
            require(isinstance(start, int) and isinstance(end, int), f"{file}: hover range is invalid")
            make_span(text, file, start, end)
            require(start <= offset < end, f"{file}: hover range does not contain its offset")
            require(isinstance(hover.get("contents"), dict), f"{file}: hover contents are invalid")


def load_corpus(validator: SchemaValidator) -> Corpus:
    return Corpus(load_json(CORPUS_PATH), validator)


def base_result(
    request: dict[str, Any],
    *,
    status: str,
    payload: dict[str, Any] | None = None,
    error: dict[str, Any] | None = None,
    snapshot_id: str | None = None,
    revision: int | None = None,
    published_revision: int | None = None,
) -> dict[str, Any]:
    return {
        "schema": SCHEMA_NAME,
        "schema_major": 1,
        "schema_minor": 0,
        "kind": "result",
        "request_id": request.get("request_id", "req:invalid"),
        "cancellation_token": request.get(
            "cancellation_token", "ct:00000000000000000000000000000000"
        ),
        "op": request.get("op", "cancel"),
        "status": status,
        "snapshot_id": snapshot_id,
        "revision": revision,
        "published_revision": published_revision,
        "payload": payload,
        "error": error,
    }


def error_payload(code: str, details: dict[str, Any] | None) -> dict[str, Any]:
    return {
        "code": code,
        "message": ERROR_MESSAGES[code],
        "retryable": RETRYABLE.get(code, False),
        "details": details,
    }


class Model:
    """Executable reference state machine for the contract."""

    def __init__(self, corpus: Corpus, validator: SchemaValidator) -> None:
        self.corpus = corpus
        self.validator = validator
        self.workspace_revision = corpus.workspace_revision
        self.snapshots: dict[str, dict[str, Any]] = {}
        self.snapshot_texts: dict[str, dict[str, str]] = {}
        self.head_snapshot_id: str | None = None
        self.published: dict[str, dict[str, Any]] = {}
        self.published_revision: int | None = None
        self.published_snapshot_id: str | None = None
        self.requests: dict[str, dict[str, Any]] = {}

    # -- request plumbing -------------------------------------------------

    def execute(self, request: dict[str, Any]) -> dict[str, Any]:
        request_id = request.get("request_id")
        if isinstance(request_id, str) and request_id in self.requests:
            existing = self.requests[request_id]
            if existing["request"] == request:
                if existing["result"] is not None:
                    return copy.deepcopy(existing["result"])
                raise CheckFailure(f"request {request_id!r} is still pending")
            return self._error(
                request,
                "E_DUPLICATE_REQUEST",
                details={"request_id": request_id},
            )

        record = {
            "request": copy.deepcopy(request),
            "state": "running",
            "result": None,
            "cancellation_token": request.get("cancellation_token"),
        }
        if isinstance(request_id, str):
            self.requests[request_id] = record
        result = self._execute_checked(request)
        record["state"] = "completed"
        record["result"] = copy.deepcopy(result)
        return result

    def defer(self, request: dict[str, Any], phase: str) -> None:
        require(phase in {"queued", "running", "publishing"}, f"invalid deferred phase {phase!r}")
        try:
            self.validator.validate_def(request, "request_envelope")
        except ValidationError as error:
            raise CheckFailure(f"deferred request does not validate: {error}") from error
        request_id = request["request_id"]
        require(request_id not in self.requests, f"duplicate deferred request {request_id!r}")
        self.requests[request_id] = {
            "request": copy.deepcopy(request),
            "state": phase,
            "result": None,
            "cancellation_token": request["cancellation_token"],
        }

    def deliver(self, request_id: str) -> dict[str, Any]:
        require(request_id in self.requests, f"unknown request {request_id!r}")
        record = self.requests[request_id]
        if record["result"] is not None:
            return copy.deepcopy(record["result"])
        if record["state"] == "cancelled":
            result = self._cancelled_result(record["request"])
            record["result"] = copy.deepcopy(result)
            return result
        require(
            record["state"] in {"queued", "running", "publishing"},
            f"request {request_id!r} cannot be delivered from state {record['state']!r}",
        )
        result = self._execute_checked(record["request"])
        record["state"] = "completed"
        record["result"] = copy.deepcopy(result)
        return result

    def _execute_checked(self, request: dict[str, Any]) -> dict[str, Any]:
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
        if operation not in OPS_SET:
            return self._error(request, "E_UNKNOWN_OP", details=None)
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
        handler = handlers[operation]
        try:
            return handler(request)
        except ProtocolError as error:
            return self._error(
                request,
                error.code,
                details=error.details,
                snapshot_id=error.snapshot_id,
                revision=error.revision,
            )

    def _error(
        self,
        request: dict[str, Any],
        code: str,
        *,
        details: dict[str, Any] | None,
        snapshot_id: str | None = None,
        revision: int | None = None,
    ) -> dict[str, Any]:
        published = (
            self.published_revision
            if request.get("op") in {"check", "diagnostics"}
            else None
        )
        return base_result(
            request,
            status="error",
            payload=None,
            error=error_payload(code, details),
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

    def _cancelled_result(self, request: dict[str, Any]) -> dict[str, Any]:
        payload = request.get("payload", {})
        snapshot_id = payload.get("snapshot_id") if isinstance(payload, dict) else None
        revision = payload.get("revision") if isinstance(payload, dict) else None
        if snapshot_id in self.snapshots:
            revision = self.snapshots[snapshot_id]["revision"]
        return self._error(
            request,
            "E_CANCELLED",
            details=None,
            snapshot_id=snapshot_id if snapshot_id in self.snapshots else None,
            revision=revision if snapshot_id in self.snapshots else None,
        )

    # -- snapshot helpers -------------------------------------------------

    def _install_snapshot(
        self, snapshot: dict[str, Any], files: dict[str, str]
    ) -> None:
        snapshot_id = snapshot["snapshot_id"]
        existing = self.snapshots.get(snapshot_id)
        require(
            existing is None or existing == snapshot,
            f"snapshot {snapshot_id!r} was already registered with different inputs",
        )
        self.snapshots[snapshot_id] = snapshot
        self.snapshot_texts[snapshot_id] = dict(files)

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
        snapshot = {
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
        return snapshot

    def _head(self) -> dict[str, Any] | None:
        if self.head_snapshot_id is None:
            return None
        return self.snapshots.get(self.head_snapshot_id)

    def _snapshot_for(self, payload: dict[str, Any]) -> dict[str, Any]:
        snapshot_id = payload.get("snapshot_id")
        snapshot = self.snapshots.get(snapshot_id)
        if snapshot is None:
            raise ProtocolError("E_SNAPSHOT_NOT_FOUND")
        requested = payload.get("revision")
        if requested != snapshot["revision"]:
            head = self._head()
            raise ProtocolError(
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

    def _stale_snapshot(self, snapshot: dict[str, Any], requested_revision: int) -> None:
        head = self._head()
        raise ProtocolError(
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
        start = template["start_byte"]
        end = template["end_byte"]
        fixes = []
        for raw_fix in template.get("fixes", []):
            fixes.append(
                {
                    "title": raw_fix["title"],
                    "span": make_span(text, file, raw_fix["start_byte"], raw_fix["end_byte"]),
                    "replacement": raw_fix["replacement"],
                }
            )
        fixes.sort(key=fix_sort_key)
        diagnostic = {
            "severity": template["severity"],
            "code": template["code"],
            "message": template["message"],
            "span": make_span(text, file, start, end),
            "revision": revision,
            "fixes": fixes,
        }
        if "hint" in template:
            diagnostic["hint"] = template["hint"]
        return diagnostic

    def diagnostics_for(
        self, snapshot: dict[str, Any], mode: str = "full"
    ) -> list[dict[str, Any]]:
        require(mode in CHECK_MODES, f"invalid check mode {mode!r}")
        files = self.snapshot_texts[snapshot["snapshot_id"]]
        diagnostics: list[dict[str, Any]] = []
        for file in sorted(files):
            variant = self._variant_for_text(files[file])
            if variant is None:
                continue
            for template in variant["diagnostics"]:
                if mode not in template["modes"]:
                    continue
                diagnostics.append(
                    self._diagnostic(template, files[file], file, snapshot["revision"])
                )
        diagnostics.sort(key=diagnostic_sort_key)
        self._validate_diagnostics(snapshot, diagnostics)
        return diagnostics

    def _validate_diagnostics(
        self, snapshot: dict[str, Any], diagnostics: list[dict[str, Any]]
    ) -> None:
        files = self.snapshot_texts[snapshot["snapshot_id"]]
        for diagnostic in diagnostics:
            self.validator.validate_def(diagnostic, "diagnostic", "$.diagnostic")
            require(
                diagnostic["revision"] == snapshot["revision"],
                "diagnostic revision does not match its snapshot",
            )
            file = diagnostic["span"]["file"]
            require(file in files, f"diagnostic refers to unknown file {file!r}")
            validate_span_in_text(files[file], diagnostic["span"])
            fixes = diagnostic["fixes"]
            require(fixes == sorted(fixes, key=fix_sort_key), "diagnostic fixes are not sorted")
            for fix in fixes:
                require(fix["span"]["file"] == file, "fix span must use the diagnostic file")
                validate_span_in_text(files[file], fix["span"])
        require(diagnostics == sorted(diagnostics, key=diagnostic_sort_key), "diagnostics are not sorted")

    # -- operations -------------------------------------------------------

    def _open_snapshot(self, request: dict[str, Any]) -> dict[str, Any]:
        payload = request["payload"]
        if payload["workspace_id"] != self.corpus.workspace_id:
            raise ProtocolError("E_SNAPSHOT_NOT_FOUND")
        requested_revision = payload["workspace_revision"]
        if requested_revision < self.workspace_revision:
            raise ProtocolError(
                "E_STALE_REVISION",
                details={
                    "requested_revision": requested_revision,
                    "head_revision": self.workspace_revision,
                    "head_snapshot_id": self.head_snapshot_id,
                },
            )
        features = payload["options"]["features"]
        if features != sorted(features):
            raise ProtocolError("E_INVALID_REQUEST", details={"reason": "unsorted features"})
        dependencies = payload.get("dependencies")
        if dependencies is not None:
            dependency_names = [dependency["package"] for dependency in dependencies]
            if len(dependency_names) != len(set(dependency_names)):
                raise ProtocolError(
                    "E_INVALID_REQUEST",
                    details={"reason": "duplicate dependencies"},
                )
        if "sources" in payload:
            files: dict[str, str] = {}
            for source in payload["sources"]:
                path = source["path"]
                try:
                    validate_path(path)
                except CheckFailure:
                    raise ProtocolError("E_INVALID_REQUEST", details={"reason": "source path"})
                if path in files:
                    raise ProtocolError("E_INVALID_REQUEST", details={"reason": "duplicate source path"})
                if source["text_sha256"] != text_digest(source["text"]):
                    raise ProtocolError("E_INVALID_REQUEST", details={"reason": "source digest"})
                files[path] = source["text"]
            if not files:
                raise ProtocolError("E_INVALID_REQUEST", details={"reason": "empty sources"})
        else:
            files = dict(self.corpus.workspace_texts)
        head = self._head()
        revision = requested_revision
        if head is not None:
            revision = max(revision, head["revision"] + 1)
        snapshot = self._make_snapshot(
            workspace_revision=requested_revision,
            overlay_revision=0,
            revision=revision,
            parent_snapshot_id=None,
            target=payload["target"],
            options=payload["options"],
            files=files,
            dependencies=payload.get("dependencies"),
        )
        self._install_snapshot(snapshot, files)
        self.workspace_revision = requested_revision
        self.head_snapshot_id = snapshot["snapshot_id"]
        return self._ok(request, {"snapshot": copy.deepcopy(snapshot)}, snapshot=snapshot)

    def _update_overlay(self, request: dict[str, Any]) -> dict[str, Any]:
        payload = request["payload"]
        snapshot_id = payload["snapshot_id"]
        snapshot = self.snapshots.get(snapshot_id)
        if snapshot is None:
            raise ProtocolError("E_SNAPSHOT_NOT_FOUND")
        if snapshot_id != self.head_snapshot_id or payload["expected_revision"] != snapshot["revision"]:
            self._stale_snapshot(snapshot, payload["expected_revision"])

        files = dict(self.snapshot_texts[snapshot_id])
        seen: set[str] = set()
        mutations = payload["mutations"]
        for mutation in mutations:
            path = mutation["path"]
            try:
                validate_path(path)
            except CheckFailure:
                raise ProtocolError("E_INVALID_REQUEST", details={"reason": "overlay path"})
            if path in seen:
                raise ProtocolError("E_INVALID_REQUEST", details={"reason": "duplicate overlay path"})
            seen.add(path)
            if mutation.get("delete") is True:
                if path not in files:
                    raise ProtocolError("E_INVALID_REQUEST", details={"reason": "delete missing path"})
                del files[path]
            else:
                if mutation["text_sha256"] != text_digest(mutation["text"]):
                    raise ProtocolError("E_INVALID_REQUEST", details={"reason": "overlay digest"})
                files[path] = mutation["text"]

        if len(files) > MAX_SNAPSHOT_FILES:
            raise ProtocolError(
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
        self._install_snapshot(new_snapshot, files)
        self.head_snapshot_id = new_snapshot["snapshot_id"]
        applied = [
            {
                "path": mutation["path"],
                "action": "delete" if mutation.get("delete") is True else "write",
            }
            for mutation in mutations
        ]
        applied.sort(key=lambda item: (item["path"], item["action"]))
        return self._ok(
            request,
            {"snapshot": copy.deepcopy(new_snapshot), "applied_mutations": applied},
            snapshot=new_snapshot,
        )

    def _check(self, request: dict[str, Any]) -> dict[str, Any]:
        payload = request["payload"]
        snapshot = self._snapshot_for(payload)
        diagnostics = self.diagnostics_for(snapshot, payload["mode"])
        summary = severity_summary(diagnostics)
        digest = semantic_digest(snapshot["target"], snapshot["options"], diagnostics, summary)
        published = False
        if payload["publish"]:
            if self.published_revision is None or snapshot["revision"] >= self.published_revision:
                published = True
                self.published[snapshot["snapshot_id"]] = {
                    "diagnostics": copy.deepcopy(diagnostics),
                    "summary": summary,
                    "semantic_digest": digest,
                    "revision": snapshot["revision"],
                }
                self.published_revision = snapshot["revision"]
                self.published_snapshot_id = snapshot["snapshot_id"]
        return self._ok(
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

    def _diagnostics(self, request: dict[str, Any]) -> dict[str, Any]:
        payload = request["payload"]
        snapshot = self._snapshot_for(payload)
        published = self.published.get(snapshot["snapshot_id"])
        if published is None:
            raise ProtocolError(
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

    def _hover_or_symbols(self, request: dict[str, Any]) -> dict[str, Any]:
        payload = request["payload"]
        snapshot = self._snapshot_for(payload)
        files = self.snapshot_texts[snapshot["snapshot_id"]]
        query = payload["query"]
        if query["kind"] == "hover":
            position = query["position"]
            file = position["file"]
            if file not in files:
                raise ProtocolError("E_INVALID_REQUEST", details={"reason": "unknown file"})
            text = files[file]
            try:
                offset = position_offset(text, position["line"], position["column"])
            except CheckFailure:
                raise ProtocolError("E_INVALID_REQUEST", details={"reason": "position"})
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
                raise ProtocolError("E_INVALID_REQUEST", details={"reason": "unknown file"})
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
                        "span": make_span(text, file, raw["start_byte"], raw["end_byte"]),
                        "container": raw.get("container"),
                        "signature": raw.get("signature"),
                    }
                )
        symbols.sort(key=symbol_sort_key)
        truncated = len(symbols) > query["limit"]
        symbols = symbols[: query["limit"]]
        return self._ok(
            request,
            {"result": {"kind": "symbols", "symbols": symbols, "truncated": truncated}},
            snapshot=snapshot,
        )

    def _run_test(self, request: dict[str, Any]) -> dict[str, Any]:
        payload = request["payload"]
        snapshot = self._snapshot_for(payload)
        test_id = payload["test_id"]
        if test_id not in self.corpus.tests:
            raise ProtocolError("E_TEST_NOT_FOUND", details={"test_id": test_id})
        files = self.snapshot_texts[snapshot["snapshot_id"]]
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
            raise ProtocolError(
                "E_TEST_NOT_FOUND",
                details={"test_id": test_id, "reason": "test is absent from snapshot"},
            )
        main_text = files.get("src/main.kova")
        variant_name = (
            self.corpus.variant_name_by_digest.get(text_digest(main_text))
            if main_text is not None
            else None
        )
        outcomes = self.corpus.tests[test_id]
        if variant_name is None or variant_name not in outcomes:
            raise ProtocolError(
                "E_TEST_NOT_FOUND",
                details={"test_id": test_id, "reason": "no matching fixture outcome"},
            )
        outcome = outcomes[variant_name]
        diagnostics = []
        for template in outcome.get("diagnostics", []):
            file = template.get("file", "src/main.kova")
            if file not in files:
                raise ProtocolError("E_INVALID_REQUEST", details={"reason": "unknown test diagnostic file"})
            diagnostics.append(
                self._diagnostic(template, files[file], file, snapshot["revision"])
            )
        diagnostics.sort(key=diagnostic_sort_key)
        self._validate_diagnostics(snapshot, diagnostics)
        result = {
            "test_id": test_id,
            "outcome": outcome["outcome"],
            "seed": payload["seed"],
            "attempts": 1,
            "exit_code": outcome.get("exit_code"),
            "duration_ms": outcome.get("duration_ms", 0),
            "stdout": outcome.get("stdout", ""),
            "stderr": outcome.get("stderr", ""),
            "stdout_truncated": bool(outcome.get("stdout_truncated", False)),
            "stderr_truncated": bool(outcome.get("stderr_truncated", False)),
            "diagnostics": diagnostics,
            "replay": {"seed": payload["seed"]},
        }
        return self._ok(request, result, snapshot=snapshot)

    def _cancel(self, request: dict[str, Any]) -> dict[str, Any]:
        payload = request["payload"]
        target_id = payload["target_request_id"]
        target = self.requests.get(target_id)
        if target is None:
            return self._ok(
                request,
                {
                    "target_request_id": target_id,
                    "state": "not_found",
                    "mode": payload["mode"],
                },
            )
        if target["cancellation_token"] != payload["target_cancellation_token"]:
            raise ProtocolError("E_CANCEL_TOKEN_MISMATCH", details={"target_request_id": target_id})
        state = target["state"]
        if target["request"].get("op") not in CANCELLABLE_OPS:
            ack = "not_cancellable"
        elif state == "cancelled":
            ack = "already_cancelled"
        elif state == "completed":
            ack = "too_late"
        elif state in {"queued", "running", "publishing"}:
            target["state"] = "cancelled"
            ack = "cancelled"
        else:
            ack = "too_late"
        return self._ok(
            request,
            {
                "target_request_id": target_id,
                "state": ack,
                "mode": payload["mode"],
            },
        )

    # -- scenario assertions ----------------------------------------------

    def assert_state(self, expectations: dict[str, Any]) -> None:
        head = self._head()
        if "workspace_revision" in expectations:
            require(
                self.workspace_revision == expectations["workspace_revision"],
                "workspace revision assertion failed",
            )
        if "head_revision" in expectations:
            require(
                head is not None and head["revision"] == expectations["head_revision"],
                "head revision assertion failed",
            )
        if "head_snapshot_id" in expectations:
            require(
                head is not None and head["snapshot_id"] == expectations["head_snapshot_id"],
                "head snapshot assertion failed",
            )
        if "published_revision" in expectations:
            require(
                self.published_revision == expectations["published_revision"],
                "published revision assertion failed",
            )
        if "published_snapshot_id" in expectations:
            require(
                self.published_snapshot_id == expectations["published_snapshot_id"],
                "published snapshot assertion failed",
            )
        if "snapshot_count" in expectations:
            require(
                len(self.snapshots) == expectations["snapshot_count"],
                "snapshot count assertion failed",
            )
        for request_id, state in expectations.get("request_states", {}).items():
            require(request_id in self.requests, f"request {request_id!r} does not exist")
            require(
                self.requests[request_id]["state"] == state,
                f"request {request_id!r} state is {self.requests[request_id]['state']!r}, "
                f"expected {state!r}",
            )


def compare_values(expected: Any, actual: Any, path: str = "$") -> None:
    if isinstance(expected, dict) and isinstance(actual, dict):
        expected_keys = set(expected)
        actual_keys = set(actual)
        require(
            expected_keys == actual_keys,
            f"{path}: object keys differ; expected {sorted(expected_keys)}, "
            f"got {sorted(actual_keys)}",
        )
        for key in sorted(expected_keys):
            compare_values(expected[key], actual[key], f"{path}.{key}")
        return
    if isinstance(expected, list) and isinstance(actual, list):
        require(
            len(expected) == len(actual),
            f"{path}: array length differs; expected {len(expected)}, got {len(actual)}",
        )
        for index, (left, right) in enumerate(zip(expected, actual)):
            compare_values(left, right, f"{path}[{index}]")
        return
    require(
        _json_equal(expected, actual),
        f"{path}: expected {expected!r}, got {actual!r}",
    )


def validate_snapshot(model: Model, snapshot: dict[str, Any]) -> None:
    model.validator.validate_def(snapshot, "snapshot", "$.snapshot")
    snapshot_id = snapshot["snapshot_id"]
    texts = model.snapshot_texts.get(snapshot_id)
    require(texts is not None, f"snapshot {snapshot_id!r} has no registered texts")
    entries = [
        {"path": path, "digest": text_digest(texts[path])}
        for path in sorted(texts)
    ]
    require(snapshot["files"] == entries, f"snapshot {snapshot_id!r} file inventory is not canonical")
    descriptor = {
        "workspace_id": snapshot["workspace_id"],
        "workspace_revision": snapshot["workspace_revision"],
        "overlay_revision": snapshot["overlay_revision"],
        "revision": snapshot["revision"],
        "parent_snapshot_id": snapshot["parent_snapshot_id"],
        "target": snapshot["target"],
        "options": snapshot["options"],
        "files": entries,
        "dependencies": snapshot["dependencies"],
    }
    hexdigest = sha256_bytes(canonical_json(descriptor).encode("utf-8"))
    require(
        snapshot["input_digest"] == "sha256:" + hexdigest,
        f"snapshot {snapshot_id!r} input digest is not canonical",
    )
    require(
        snapshot["snapshot_id"] == "snp:" + hexdigest,
        f"snapshot {snapshot_id!r} ID is not derived from its input digest",
    )
    require(
        snapshot["revision"] >= snapshot["workspace_revision"],
        f"snapshot {snapshot_id!r} logical revision predates its workspace revision",
    )
    require(
        snapshot["options"]["features"] == sorted(snapshot["options"]["features"]),
        f"snapshot {snapshot_id!r} features are not sorted",
    )
    dependency_names = [dependency["package"] for dependency in snapshot["dependencies"]]
    require(
        dependency_names == sorted(dependency_names),
        f"snapshot {snapshot_id!r} dependencies are not sorted",
    )
    require(
        len(dependency_names) == len(set(dependency_names)),
        f"snapshot {snapshot_id!r} dependencies are not unique",
    )
    if snapshot["parent_snapshot_id"] is not None:
        require(
            snapshot["parent_snapshot_id"] in model.snapshots,
            f"snapshot {snapshot_id!r} names an unknown parent",
        )
        parent = model.snapshots[snapshot["parent_snapshot_id"]]
        require(
            snapshot["revision"] == parent["revision"] + 1,
            f"snapshot {snapshot_id!r} does not advance its parent revision by one",
        )
        require(
            snapshot["overlay_revision"] == parent["overlay_revision"] + 1,
            f"snapshot {snapshot_id!r} does not advance its parent overlay revision by one",
        )
        require(
            snapshot["workspace_revision"] == parent["workspace_revision"],
            f"snapshot {snapshot_id!r} changes workspace revision through an overlay",
        )
    else:
        require(
            snapshot["overlay_revision"] == 0,
            f"root snapshot {snapshot_id!r} must start at overlay revision zero",
        )


def _validate_diagnostics_for_result(
    model: Model,
    snapshot_id: str,
    diagnostics: list[dict[str, Any]],
) -> dict[str, int]:
    snapshot = model.snapshots.get(snapshot_id)
    require(snapshot is not None, f"result names unknown snapshot {snapshot_id!r}")
    texts = model.snapshot_texts[snapshot_id]
    for diagnostic in diagnostics:
        model.validator.validate_def(diagnostic, "diagnostic", "$.diagnostic")
        require(
            diagnostic["revision"] == snapshot["revision"],
            "diagnostic revision does not match the result revision",
        )
        file = diagnostic["span"]["file"]
        require(file in texts, f"diagnostic names unknown file {file!r}")
        validate_span_in_text(texts[file], diagnostic["span"])
        require(
            diagnostic["fixes"] == sorted(diagnostic["fixes"], key=fix_sort_key),
            "diagnostic fixes are not sorted",
        )
        for fix in diagnostic["fixes"]:
            require(fix["span"]["file"] == file, "fix span must use the diagnostic file")
            validate_span_in_text(texts[file], fix["span"])
    require(diagnostics == sorted(diagnostics, key=diagnostic_sort_key), "diagnostics are not sorted")
    summary = severity_summary(diagnostics)
    expected_digest = semantic_digest(
        snapshot["target"], snapshot["options"], diagnostics, summary
    )
    audit = dict(summary)
    audit["semantic_digest"] = expected_digest
    return audit


def validate_result_semantics(
    validator: SchemaValidator,
    model: Model,
    result: dict[str, Any],
    request: dict[str, Any],
) -> None:
    validator.validate_def(result, "result_envelope")
    require(
        result["request_id"] == request.get("request_id"),
        "result request_id does not echo the request",
    )
    require(
        result["cancellation_token"] == request.get("cancellation_token"),
        "result cancellation token does not echo the request",
    )
    require(result["op"] == request.get("op"), "result operation does not echo the request")

    snapshot_id = result["snapshot_id"]
    revision = result["revision"]
    if snapshot_id is not None:
        require(snapshot_id in model.snapshots, f"unknown result snapshot {snapshot_id!r}")
        require(
            revision == model.snapshots[snapshot_id]["revision"],
            "result revision does not match its snapshot",
        )
    elif revision is not None:
        raise CheckFailure("result revision is non-null without a snapshot")

    if result["status"] == "error":
        require(result["payload"] is None, "error result has a payload")
        error = result["error"]
        require(error is not None, "error result has no error object")
        code = error["code"]
        require(code in ERROR_MESSAGES, f"unknown error code {code!r}")
        require(error["message"] == ERROR_MESSAGES[code], f"non-canonical message for {code}")
        require(error["retryable"] == RETRYABLE.get(code, False), f"non-canonical retryable for {code}")
        return

    require(result["status"] == "ok", "result status is invalid")
    require(result["error"] is None, "ok result has an error object")
    payload = result["payload"]
    require(payload is not None, "ok result has no payload")

    if result["op"] in {"open_snapshot", "update_overlay"}:
        validate_snapshot(model, payload["snapshot"])
        require(
            payload["snapshot"]["snapshot_id"] == snapshot_id,
            "result snapshot_id does not match the payload snapshot",
        )
        if result["op"] == "update_overlay":
            require(
                payload["applied_mutations"]
                == sorted(
                    payload["applied_mutations"],
                    key=lambda item: (item["path"], item["action"]),
                ),
                "applied mutations are not sorted",
            )
        return

    if result["op"] in {"check", "diagnostics"}:
        diagnostics = payload["diagnostics"]
        if result["op"] == "check":
            expected = model.diagnostics_for(
                model.snapshots[snapshot_id],
                request["payload"]["mode"],
            )
            require(
                diagnostics == expected,
                "check diagnostics do not match the requested mode",
            )
        audit = _validate_diagnostics_for_result(model, snapshot_id, diagnostics)
        require(
            payload["summary"]
            == {key: audit[key] for key in ("errors", "warnings", "notes", "helps")},
            "diagnostic summary is inconsistent",
        )
        require(
            payload["semantic_digest"] == audit["semantic_digest"],
            "semantic digest is inconsistent",
        )
        if result["op"] == "check":
            require(
                result["published_revision"] == model.published_revision,
                "check result does not report the current publication pointer",
            )
            if payload["published"]:
                require(
                    result["published_revision"] == revision,
                    "published check result is not the current publication",
                )
                require(
                    model.published_snapshot_id == snapshot_id,
                    "published check result did not update the publication pointer",
                )
        else:
            require(
                result["published_revision"] == model.published_revision,
                "diagnostics result does not report the current publication pointer",
            )
            require(
                payload["is_current"]
                == (model.published_snapshot_id == snapshot_id),
                "diagnostics is_current is inconsistent",
            )
        return

    if result["op"] == "hover_or_symbols":
        query_result = payload["result"]
        texts = model.snapshot_texts[snapshot_id]
        if query_result["kind"] == "hover":
            if query_result["range"] is not None:
                file = query_result["range"]["file"]
                require(file in texts, f"hover range names unknown file {file!r}")
                validate_span_in_text(texts[file], query_result["range"])
        else:
            symbols = query_result["symbols"]
            require(
                symbols == sorted(symbols, key=symbol_sort_key),
                "symbol results are not sorted",
            )
            for symbol in symbols:
                file = symbol["span"]["file"]
                require(file in texts, f"symbol names unknown file {file!r}")
                validate_span_in_text(texts[file], symbol["span"])
        return

    if result["op"] == "run_test":
        diagnostics = payload["diagnostics"]
        _validate_diagnostics_for_result(model, snapshot_id, diagnostics)
        require(payload["attempts"] == 1, "run_test attempts must be one")
        require(payload["replay"]["seed"] == payload["seed"], "replay seed does not match")
        return

    if result["op"] == "cancel":
        if payload["state"] != "not_found":
            require(
                payload["target_request_id"] in model.requests,
                "cancel result names an unknown target",
            )
        return


def run_scenario(
    path: Path,
    validator: SchemaValidator,
    corpus: Corpus,
) -> tuple[Model, set[str], set[str], int]:
    document = load_json(path)
    require(document.get("schema") == SCENARIO_SCHEMA, f"{path}: scenario schema marker is invalid")
    require(isinstance(document.get("name"), str) and document["name"], f"{path}: scenario name is invalid")
    steps = document.get("steps")
    require(isinstance(steps, list) and steps, f"{path}: scenario steps are missing")

    model = Model(corpus, validator)
    ops: set[str] = set()
    ok_ops: set[str] = set()
    checks = 0

    for index, step in enumerate(steps):
        require(isinstance(step, dict), f"{path}: step {index} is not an object")
        kind = step.get("kind")
        prefix = f"{path.name}: step {index}"
        if kind == "call":
            request = step.get("request")
            require(isinstance(request, dict), f"{prefix}: request is missing")
            request_valid = step.get("request_valid", True)
            if request_valid:
                validator.validate_def(request, "request_envelope", f"{prefix}.request")
            else:
                require(
                    not validator.is_valid(request, {"$ref": "#/$defs/request_envelope"}),
                    f"{prefix}: request was expected to be invalid but validates",
                )
            result = model.execute(request)
            validate_result_semantics(validator, model, result, request)
            require("expect" in step, f"{prefix}: expected result is missing")
            compare_values(step["expect"], result, f"{prefix}.expect")
            if request.get("op") in OPS_SET:
                ops.add(request["op"])
            if result["status"] == "ok" and request.get("op") in OPS_SET:
                ok_ops.add(request.get("op"))
            checks += 1
        elif kind == "defer":
            request = step.get("request")
            require(isinstance(request, dict), f"{prefix}: deferred request is missing")
            validator.validate_def(request, "request_envelope", f"{prefix}.request")
            phase = step.get("phase")
            model.defer(request, phase)
            if request.get("op") in OPS_SET:
                ops.add(request["op"])
            checks += 1
        elif kind == "deliver":
            request_id = step.get("request_id")
            require(isinstance(request_id, str), f"{prefix}: deliver request_id is invalid")
            request = model.requests[request_id]["request"]
            result = model.deliver(request_id)
            validate_result_semantics(validator, model, result, request)
            compare_values(step.get("expect"), result, f"{prefix}.expect")
            if result["status"] == "ok" and request.get("op") in OPS_SET:
                ok_ops.add(request.get("op"))
            checks += 1
        elif kind == "assert":
            model.assert_state(step)
            checks += 1
        else:
            raise CheckFailure(f"{prefix}: unknown step kind {kind!r}")

    return model, ops, ok_ops, checks


def run_directed_checks(validator: SchemaValidator, corpus: Corpus) -> int:
    checks = 0
    model = Model(corpus, validator)
    text = "generated\n"
    digest = text_digest(text)
    sources = [
        {
            "path": f"src/generated_{index:06d}.kova",
            "text": text,
            "text_sha256": digest,
        }
        for index in range(MAX_SNAPSHOT_FILES)
    ]
    open_request = {
        "schema": SCHEMA_NAME,
        "schema_major": 1,
        "schema_minor": 0,
        "kind": "request",
        "request_id": "req:limit-open",
        "cancellation_token": "ct:" + "0" * 31 + "1",
        "op": "open_snapshot",
        "payload": {
            "workspace_id": corpus.workspace_id,
            "workspace_revision": corpus.workspace_revision,
            "target": corpus.target,
            "options": corpus.options,
            "sources": sources,
        },
    }
    open_result = model.execute(open_request)
    validate_result_semantics(validator, model, open_result, open_request)
    require(open_result["status"] == "ok", "file-limit fixture could not open its root snapshot")
    root_snapshot_id = open_result["snapshot_id"]
    require(
        len(model.snapshot_texts[root_snapshot_id]) == MAX_SNAPSHOT_FILES,
        "file-limit fixture did not reach the snapshot file cap",
    )
    checks += 1

    write_text = "overflow\n"
    overlay_request = {
        "schema": SCHEMA_NAME,
        "schema_major": 1,
        "schema_minor": 0,
        "kind": "request",
        "request_id": "req:limit-overflow",
        "cancellation_token": "ct:" + "0" * 31 + "2",
        "op": "update_overlay",
        "payload": {
            "snapshot_id": root_snapshot_id,
            "expected_revision": corpus.workspace_revision,
            "mutations": [
                {
                    "path": "src/overflow.kova",
                    "text": write_text,
                    "text_sha256": text_digest(write_text),
                }
            ],
        },
    }
    overlay_result = model.execute(overlay_request)
    validate_result_semantics(validator, model, overlay_result, overlay_request)
    require(
        overlay_result["status"] == "error"
        and overlay_result["error"]["code"] == "E_LIMIT_EXCEEDED",
        "overlay exceeding the snapshot file cap was not rejected with E_LIMIT_EXCEEDED",
    )
    require(
        model.head_snapshot_id == root_snapshot_id,
        "rejected oversize overlay changed the head snapshot",
    )
    require(len(model.snapshots) == 1, "rejected oversize overlay registered a snapshot")
    checks += 1
    return checks


def _load_source_map(source_map: dict[str, str]) -> dict[str, str]:
    require(isinstance(source_map, dict) and source_map, "parity sources are missing")
    result: dict[str, str] = {}
    for path, source in source_map.items():
        validate_path(path)
        require(isinstance(source, str) and source, f"parity source for {path!r} is invalid")
        source_path = FIXTURES / source
        try:
            result[path] = source_path.read_text(encoding="utf-8")
        except OSError as error:
            raise CheckFailure(f"{source_path}: cannot read parity source: {error}") from error
    return result


def _validate_parity_result(
    validator: SchemaValidator,
    target: dict[str, Any],
    options: dict[str, Any],
    texts: dict[str, str],
    result: dict[str, Any],
    label: str,
) -> None:
    validator.validate_def(result, "result_envelope", f"{label}.result")
    require(result["status"] == "ok", f"{label}: parity result must be successful")
    require(result["op"] == "check", f"{label}: parity result must be a check")
    require(result["snapshot_id"] is not None, f"{label}: parity result has no snapshot")
    require(result["revision"] is not None, f"{label}: parity result has no revision")
    payload = result["payload"]
    diagnostics = payload["diagnostics"]
    for diagnostic in diagnostics:
        validator.validate_def(diagnostic, "diagnostic", f"{label}.diagnostic")
        require(
            diagnostic["revision"] == result["revision"],
            f"{label}: diagnostic revision does not match the envelope",
        )
        file = diagnostic["span"]["file"]
        require(file in texts, f"{label}: diagnostic names unknown file {file!r}")
        validate_span_in_text(texts[file], diagnostic["span"])
        require(
            diagnostic["fixes"] == sorted(diagnostic["fixes"], key=fix_sort_key),
            f"{label}: fixes are not sorted",
        )
        for fix in diagnostic["fixes"]:
            require(fix["span"]["file"] == file, f"{label}: fix uses a different file")
            validate_span_in_text(texts[file], fix["span"])
    require(
        diagnostics == sorted(diagnostics, key=diagnostic_sort_key),
        f"{label}: diagnostics are not sorted",
    )
    summary = severity_summary(diagnostics)
    require(payload["summary"] == summary, f"{label}: summary is inconsistent")
    digest = semantic_digest(target, options, diagnostics, summary)
    require(payload["semantic_digest"] == digest, f"{label}: semantic digest is inconsistent")


def run_parity(
    path: Path,
    validator: SchemaValidator,
    corpus: Corpus,
) -> bool:
    document = load_json(path)
    require(document.get("schema") == PARITY_SCHEMA, f"{path}: parity schema marker is invalid")
    require(isinstance(document.get("name"), str) and document["name"], f"{path}: parity name is invalid")
    target = document.get("target")
    options = document.get("options")
    validator.validate_def(target, "target", f"{path.name}.target")
    validator.validate_def(options, "options", f"{path.name}.options")
    require(target == corpus.target, f"{path}: target does not match the corpus")
    require(options == corpus.options, f"{path}: options do not match the corpus")
    texts = _load_source_map(document.get("sources"))
    one_shot = document.get("one_shot")
    warm = document.get("warm")
    require(isinstance(one_shot, dict), f"{path}: one_shot result is missing")
    require(isinstance(warm, dict), f"{path}: warm result is missing")

    _validate_parity_result(validator, target, options, texts, one_shot, f"{path.name}.one_shot")
    _validate_parity_result(validator, target, options, texts, warm, f"{path.name}.warm")

    one_payload = one_shot["payload"]
    warm_payload = warm["payload"]
    require(
        one_payload["summary"] == warm_payload["summary"],
        f"{path}: one-shot and warm summaries differ",
    )
    require(
        one_payload["semantic_digest"] == warm_payload["semantic_digest"],
        f"{path}: one-shot and warm semantic digests differ",
    )
    one_diagnostics = [_without_revision(item) for item in one_payload["diagnostics"]]
    warm_diagnostics = [_without_revision(item) for item in warm_payload["diagnostics"]]
    require(
        one_diagnostics == warm_diagnostics,
        f"{path}: one-shot and warm diagnostics differ after revision pinning",
    )
    return one_shot["revision"] != warm["revision"]


def walk_schema_references(node: Any, validator: SchemaValidator) -> int:
    count = 0
    if isinstance(node, dict):
        if "$ref" in node:
            validator.resolve(node["$ref"])
            count += 1
        for value in node.values():
            count += walk_schema_references(value, validator)
    elif isinstance(node, list):
        for value in node:
            count += walk_schema_references(value, validator)
    return count


def check_schema_catalog(validator: SchemaValidator) -> None:
    schema = validator.root
    require(schema.get("$schema") == "https://json-schema.org/draft/2020-12/schema", "unexpected schema draft")
    require(isinstance(schema.get("$defs"), dict), "schema definitions are missing")
    require(
        schema["$defs"]["operation"]["enum"] == list(OPS),
        "operation enum must list exactly the seven operations",
    )
    require(
        schema["$defs"]["snapshot"]["properties"]["files"]["maxItems"]
        == MAX_SNAPSHOT_FILES,
        "snapshot file limit drifts from the verifier",
    )
    for operation in OPS:
        require(
            f"{operation}_request" in schema["$defs"],
            f"missing request schema for {operation}",
        )
        require(
            f"{operation}_result" in schema["$defs"],
            f"missing result schema for {operation}",
        )
    for shared in (
        "request_envelope",
        "request_envelope_base",
        "request_operation",
        "result_operation",
        "result_envelope",
        "snapshot",
        "diagnostic",
        "span",
        "fix",
        "error",
        "tool_catalog",
    ):
        require(shared in schema["$defs"], f"missing shared schema {shared}")
    references = walk_schema_references(schema, validator)
    require(references > 100, "schema reference walk did not cover the contract")

    tools = load_json(TOOLS_PATH)
    validator.validate_def(tools, "tool_catalog", "$.tools")
    names = [tool["name"] for tool in tools["tools"]]
    require(names == list(OPS), "tool catalog must list exactly the seven operations in order")
    for tool in tools["tools"]:
        request_ref = tool["request_schema"]
        result_ref = tool["result_schema"]
        require(validator.resolve(request_ref) is not None, f"{tool['name']}: request ref is invalid")
        require(validator.resolve(result_ref) is not None, f"{tool['name']}: result ref is invalid")
    expected_errors = schema["$defs"]["error_code"]["enum"]
    require(tools["error_codes"] == expected_errors, "tool catalog error codes drift from the schema")


def main() -> int:
    try:
        validator = SchemaValidator(load_json(SCHEMA_PATH))
        check_schema_catalog(validator)
        print("PASS schema: canonical envelopes, payloads, spans, diagnostics, and 7 tools")

        corpus = load_corpus(validator)
        print(
            "PASS corpus: "
            f"{len(corpus.variants)} variants, {len(corpus.workspace_texts)} files, "
            f"{len(corpus.tests)} tests"
        )

        scenario_paths = sorted(SCENARIO_DIR.glob("*.json"))
        require(scenario_paths, "no scenario fixtures found")
        all_ops: set[str] = set()
        ok_ops: set[str] = set()
        scenario_checks = 0
        for path in scenario_paths:
            _, ops, ok, checks = run_scenario(path, validator, corpus)
            all_ops |= ops
            ok_ops |= ok
            scenario_checks += checks
            print(f"PASS scenario: {path.name} ({checks} steps)")

        require(all_ops == set(OPS), f"scenario coverage is incomplete: {sorted(set(OPS) - all_ops)}")
        require(ok_ops == set(OPS), f"successful coverage is incomplete: {sorted(set(OPS) - ok_ops)}")
        print("PASS coverage: all seven operations have request/result fixtures")

        directed_checks = run_directed_checks(validator, corpus)
        print(f"PASS limits: snapshot file cap rejection is atomic ({directed_checks} checks)")

        parity_paths = sorted(PARITY_DIR.glob("*.json"))
        require(parity_paths, "no parity fixtures found")
        differing_revisions = False
        for path in parity_paths:
            differing = run_parity(path, validator, corpus)
            differing_revisions = differing_revisions or differing
            print(f"PASS parity: {path.name}")
        require(differing_revisions, "parity fixtures do not exercise revision pinning")
        print("PASS parity: one-shot and warm results share semantic diagnostics and digests")

        total = 4 + scenario_checks + directed_checks + len(parity_paths)
        print(f"PASS compiler-query v1 contract ({total} checks, 100%)")
        return 0
    except CheckFailure as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1
    except Exception:
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
