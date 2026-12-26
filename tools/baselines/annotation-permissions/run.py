#!/usr/bin/env python3
"""Build a deterministic annotation-permissions inventory and differential baseline."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any


ARTIFACT_ID = "annotation-permissions"
SCHEMA_VERSION = 1
PERMISSION_CLASSES = (
    "plain_metadata",
    "builtin_rule",
    "declaration_generation",
    "legacy_aspect",
    "historical_fast_math",
)
EXPECTED_SOURCE = "tests/cli/annotation-permissions/expected-baselines.json"
TOOL_DIR = "tools/baselines/annotation-permissions"
FIXTURE_PREFIX = "tests/cli/annotation-permissions/fixtures/"
EVIDENCE_COMMAND = (
    "python3 tools/baselines/annotation-permissions/run.py "
    "--repo-root . --output-dir <tmp> [--kova-bin <path>]"
)


class BaselineError(RuntimeError):
    pass


def normalize_path(value: str) -> str:
    return value.replace("\\", "/")


def repo_relative(root: Path, path: Path) -> str:
    resolved = path.resolve()
    try:
        return normalize_path(str(resolved.relative_to(root.resolve())))
    except ValueError as error:
        raise BaselineError(f"path escapes repository: {path}") from error


def read_text(root: Path, relative: str) -> str:
    path = root / relative
    if not path.is_file():
        raise BaselineError(f"missing required source: {relative}")
    return path.read_text(encoding="utf-8")


def load_json(root: Path, relative: str) -> Any:
    try:
        return json.loads(read_text(root, relative))
    except json.JSONDecodeError as error:
        raise BaselineError(f"invalid JSON in {relative}: {error}") from error


def read_expected(root: Path) -> dict[str, Any]:
    value = load_json(root, EXPECTED_SOURCE)
    if not isinstance(value, dict):
        raise BaselineError(f"{EXPECTED_SOURCE} must contain an object")
    return value


def request_git(root: Path, *args: str) -> str:
    override = os.environ.get("KOVA_ANNOTATION_PERMISSIONS_COMMIT")
    if override:
        if re.fullmatch(r"([0-9a-f]{40}|[0-9a-f]{64})", override) is None:
            raise BaselineError("KOVA_ANNOTATION_PERMISSIONS_COMMIT must be a full object ID")
        return override
    try:
        commit = subprocess.run(
            ["git", "-C", str(root), *args],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout.strip()
        if re.fullmatch(r"([0-9a-f]{40}|[0-9a-f]{64})", commit) is None:
            raise BaselineError(f"git returned an invalid object ID: {commit!r}")
        return commit
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def commit_id(root: Path) -> str:
    return request_git(root, "rev-parse", "HEAD")


class JsonSchemaV1:
    """Small validator for the subset of JSON Schema used by schema-v1.json."""

    def __init__(self, schema: dict[str, Any]):
        self.root = schema

    def validate(self, document: Any) -> list[str]:
        errors: list[str] = []
        self._validate(document, self.root, "$", errors)
        return errors

    def resolve(self, ref: str) -> dict[str, Any]:
        if not ref.startswith("#/$defs/"):
            raise BaselineError(f"unsupported schema reference: {ref}")
        name = ref[len("#/$defs/") :]
        target = self.root.get("$defs", {}).get(name)
        if not isinstance(target, dict):
            raise BaselineError(f"unresolved schema reference: {ref}")
        return target

    def type_matches(self, value: Any, expected: Any) -> bool:
        types = expected if isinstance(expected, list) else [expected]
        for kind in types:
            if kind == "object" and isinstance(value, dict):
                return True
            if kind == "array" and isinstance(value, list):
                return True
            if kind == "string" and isinstance(value, str):
                return True
            if kind == "integer" and isinstance(value, int) and not isinstance(value, bool):
                return True
            if kind == "number" and isinstance(value, (int, float)) and not isinstance(value, bool):
                return True
            if kind == "boolean" and isinstance(value, bool):
                return True
            if kind == "null" and value is None:
                return True
        return False

    def is_valid(self, value: Any, schema: dict[str, Any]) -> bool:
        trial: list[str] = []
        self._validate(value, schema, "$", trial)
        return not trial

    def _validate(self, value: Any, schema: dict[str, Any], path: str, errors: list[str]) -> None:
        if "$ref" in schema:
            self._validate(value, self.resolve(schema["$ref"]), path, errors)
            return
        if "const" in schema and value != schema["const"]:
            errors.append(f"{path}: expected const {schema['const']!r}, got {value!r}")
            return
        if "enum" in schema and value not in schema["enum"]:
            errors.append(f"{path}: value {value!r} is not in enum")
            return
        if "type" in schema:
            if not self.type_matches(value, schema["type"]):
                errors.append(f"{path}: expected type {schema['type']!r}, got {type(value).__name__}")
                return
        if isinstance(value, dict):
            required = schema.get("required", [])
            for name in required:
                if name not in value:
                    errors.append(f"{path}: missing required property {name!r}")
            properties = schema.get("properties", {})
            additional = schema.get("additionalProperties", True)
            for name, child in value.items():
                child_schema = properties.get(name)
                if child_schema is None:
                    if additional is False:
                        errors.append(f"{path}: additional property {name!r} is not allowed")
                    continue
                self._validate(child, child_schema, f"{path}.{name}", errors)
        if isinstance(value, list):
            if "minItems" in schema and len(value) < schema["minItems"]:
                errors.append(f"{path}: fewer than {schema['minItems']} items")
            item_schema = schema.get("items")
            if isinstance(item_schema, dict):
                for index, child in enumerate(value):
                    self._validate(child, item_schema, f"{path}[{index}]", errors)
        if isinstance(value, str):
            if "minLength" in schema and len(value) < schema["minLength"]:
                errors.append(f"{path}: shorter than minLength {schema['minLength']}")
            if "pattern" in schema:
                try:
                    if re.search(schema["pattern"], value) is None:
                        errors.append(f"{path}: does not match {schema['pattern']!r}")
                except re.error as error:
                    raise BaselineError(f"invalid schema pattern {schema['pattern']!r}: {error}") from error
        if isinstance(value, int) and not isinstance(value, bool) and "minimum" in schema:
            if value < schema["minimum"]:
                errors.append(f"{path}: value {value} is below minimum {schema['minimum']}")
        for entry in schema.get("allOf", []):
            if entry.get("if") is not None:
                if self.is_valid(value, entry["if"]):
                    self._validate(value, entry.get("then", {}), path, errors)
            else:
                self._validate(value, entry, path, errors)


def load_registry_checker(root: Path):
    path = root / "scripts/check_annotation_budget.py"
    spec = importlib.util.spec_from_file_location("kova_check_annotation_budget", path)
    if spec is None or spec.loader is None:
        raise BaselineError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception as error:
        raise BaselineError(f"cannot import {path}: {error}") from error
    return module


def canonical_dispatch_names(module, sources: dict[str, str], function: str) -> set[str]:
    found: set[str] = set()
    for text in sources.values():
        if re.search(rf"(?:pub\s+)?fn\s+{re.escape(function)}\s*\(", text) is None:
            continue
        errors: list[str] = []
        body = module.extract_function_body(text, function)
        found.update(module.extract_dispatch_annotation_names(function, body, errors))
        if errors:
            raise BaselineError("; ".join(errors))
    return found


def audit_sources(root: Path, expected: dict[str, Any]) -> dict[str, Any]:
    audit = expected.get("source_audit")
    if not isinstance(audit, list) or not audit or not all(isinstance(item, str) for item in audit):
        raise BaselineError("expected-baselines.json source_audit must be a non-empty string list")
    for relative in audit:
        read_text(root, relative)

    module = load_registry_checker(root)
    docs = read_text(root, "docs/annotations.md")
    model = read_text(root, "compiler/kova_hir_model.kova")
    exports = read_text(root, "compiler/kova_hir_resolve_exports.kova")
    emit = read_text(root, "compiler/kova_emit_analysis.kova")
    std_annotations: set[str] = set()
    for path in sorted((root / "std").rglob("*.kova")):
        text = path.read_text(encoding="utf-8")
        for match in re.finditer(
            r"@annotation\s*\(\s*targets\s*:\s*\[[^\]]*\]\s*(?:,\s*repeatable\s*:\s*(?:true|false))?\s*\)\s*(?:pub\s+)?struct\s+([A-Za-z_][A-Za-z0-9_]*)",
            text,
        ):
            std_annotations.add(match.group(1))

    categories = module.default_registry()
    active_registry = (
        categories["core_builtin"]
        | categories["sidecar_namespace"]
        | categories["diagnostic_pragma"]
        | categories["backend_hint"]
        | categories["legacy_migrated"]
    )
    frontend = canonical_dispatch_names(
        module,
        {"model": model, "exports": exports},
        "hir_is_frontend_only_annotation",
    )
    abi = canonical_dispatch_names(
        module,
        {"model": model, "exports": exports},
        "hir_is_abi_annotation",
    )
    targets = canonical_dispatch_names(
        module,
        {"model": model, "exports": exports},
        "hir_builtin_annotation_targets",
    )
    dispatched = frontend | abi
    runtime_only = targets - dispatched

    docs_core_heading = re.search(r"^##\s+Core built-in primitives\b.*?$", docs, re.MULTILINE)
    if docs_core_heading is None:
        raise BaselineError("docs/annotations.md is missing the core built-in primitives section")
    docs_rest = docs[docs_core_heading.end() :]
    docs_next = re.search(r"^##\s+", docs_rest, re.MULTILINE)
    docs_section = docs_rest[: docs_next.start()] if docs_next else docs_rest
    docs_core = set()
    for line in docs_section.splitlines():
        if line.lstrip().startswith("|"):
            first = line.strip().strip("|").split("|", 1)[0]
            docs_core.update(re.findall(r"@([A-Za-z_][A-Za-z0-9_]*)", first))
    docs_core.discard("annotation")
    docs_core.add("annotation")

    runtime_only_without_dispatch = runtime_only - active_registry
    inventory = expected.get("builtin_rule_inventory")
    if not isinstance(inventory, list) or not inventory:
        raise BaselineError("expected-baselines.json builtin_rule_inventory must be a non-empty array")
    listed: set[str] = set()
    for entry in inventory:
        if not isinstance(entry, dict) or not isinstance(entry.get("annotation_id"), str):
            raise BaselineError("builtin_rule_inventory entries must have annotation_id")
        listed.add(entry["annotation_id"])

    required_inventory = active_registry | docs_core | dispatched | std_annotations
    secondary_inventory = active_registry
    missing = sorted(required_inventory - listed)
    if missing:
        raise BaselineError("builtin inventory is incomplete; missing: " + ", ".join(missing))
    unknown = sorted(listed - (required_inventory | runtime_only_without_dispatch))
    if unknown:
        raise BaselineError("builtin inventory contains unknown items: " + ", ".join(unknown))

    return {
        "registry": active_registry,
        "required_registry": required_inventory,
        "secondary_registry": secondary_inventory,
        "docs_core": docs_core,
        "frontend": frontend,
        "abi": abi,
        "targeted": targets,
        "runtime_only": runtime_only,
        "runtime_only_without_dispatch": runtime_only_without_dispatch,
        "std": std_annotations,
        "listed": listed,
    }


def diagnostic_category(code: str, message: str) -> str:
    if code in ("E0801", "E0201") and "not allowed on this target" in message:
        return "annotation_target"
    if code == "E0801" and "only valid on functions" in message:
        return "annotation_target"
    if code == "E0201" and "only valid on functions" in message:
        return "annotation_target"
    if code == "W0801":
        return "unknown_annotation"
    if code == "E0200":
        return "unresolved_identifier"
    if code == "E0201":
        return "unresolved_type_or_member"
    if code == "E0202":
        return "argument_mismatch"
    if code == "E0802":
        return "duplicate_annotation"
    if code == "E0803":
        return "annotation_argument"
    if code == "E0804":
        return "annotation_schema"
    if code == "E0920":
        return "retired_annotation"
    return "other"


def run_process(command: list[str], cwd: Path, env: dict[str, str], timeout: int = 120) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            command,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise BaselineError(f"process failed to start or finish: {error}") from error


def compiler_env(root: Path, temp_root: Path) -> dict[str, str]:
    return {
        **os.environ,
        "KEEL_FRONTEND_CACHE": "0",
        "KEEL_CGU_COUNT": "1",
        "KOVA_CGU_JOBS": "1",
        "KOVA_QUERY_JOBS": "1",
        "KEEL_CACHE_DIR": str(temp_root / "cache"),
        "KOVA_INSTALLED_ROOT": str(root),
        "KEEL_INSTALLED_ROOT": str(root),
        "KOVA_SOURCE_ROOT": str(root),
        "KEEL_SOURCE_ROOT": str(root),
        "KOVA_STD_DIR": str(root / "std"),
        "KEEL_STD_DIR": str(root / "std"),
    }


def diagnostics_from_check(result: subprocess.CompletedProcess[str]) -> list[dict[str, str]]:
    combined = (result.stdout or "") + ("\n" + result.stderr if result.stderr else "")
    diagnostics: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for match in re.finditer(r"\[(E|W)([0-9]{4})\]\s*([^\n]*?)(?=\n|$)", combined):
        code = f"{match.group(1)}{match.group(2)}"
        message = match.group(3).strip()
        identity = (code, message)
        if identity in seen:
            continue
        seen.add(identity)
        diagnostics.append({
            "code": code,
            "severity": "error" if code.startswith("E") else "warning",
            "message": message,
            "category": diagnostic_category(code, message),
        })
    return diagnostics


def function_ir(ir: str, function: str) -> str | None:
    pattern = re.compile(
        rf"^define\b[^\n]*@[^\s(]*{re.escape(function)}[^\s(]*\([^\n]*\n.*?^\}}",
        re.MULTILINE | re.DOTALL,
    )
    match = pattern.search(ir)
    return match.group(0) if match else None


def printed_values(stdout: str) -> dict[str, int]:
    values: dict[str, int] = {}
    for line in stdout.splitlines():
        match = re.fullmatch(r"\s*([A-Za-z_][A-Za-z0-9_.-]*)=(-?[0-9]+)\s*", line)
        if match is not None:
            values[match.group(1)] = int(match.group(2))
    return values


def ir_operations(block: str) -> list[str]:
    operations: list[str] = []
    for line in block.splitlines():
        match = re.search(r"(f(?:add|sub|mul|div|ma|neg|cmp|peq|pne|ptrunc|pext|pconv|rem))", line)
        if match is None:
            continue
        operation = match.group(1)
        if operation not in operations:
            operations.append(operation)
    for flag in ("fast", "reassoc", "nnan", "ninf", "contract"):
        if re.search(rf"\b{flag}\b", block) and flag not in operations:
            operations.append(flag)
    return operations


def compare_string_list(observed: list[str], expected: list[str]) -> bool:
    return all(item in observed for item in expected)


def compiled_observation(
    *,
    root: Path,
    temp_root: Path,
    kova_bin: Path,
    fixture_id: str,
    expected: dict[str, Any],
) -> dict[str, Any]:
    path = root / fixture_id
    if not path.is_file():
        raise BaselineError(f"missing fixture: {fixture_id}")
    env = compiler_env(root, temp_root)
    check = run_process(
        [str(kova_bin), "check", fixture_id],
        root,
        env,
        timeout=120,
    )
    observation: dict[str, Any] = {"check_exit": check.returncode}
    diagnostics = diagnostics_from_check(check)
    if diagnostics:
        observation["diagnostic_codes"] = [
            {key: entry[key] for key in ("code", "severity", "category")}
            for entry in diagnostics
        ]
        observation["diagnostic_messages"] = [entry["message"] for entry in diagnostics]

    if check.returncode == 0 and ("value" in expected or "program_exit" in expected):
        run = run_process([str(kova_bin), "run", fixture_id], root, env, timeout=120)
        observation["program_exit"] = run.returncode
        if run.returncode == 0:
            values = printed_values(run.stdout)
            if values:
                observation["printed"] = values
            stdout_key = expected.get("stdout_key")
            if isinstance(stdout_key, str) and stdout_key in values:
                observation["value"] = values[stdout_key]
            elif "value" in expected and observation.get("value") != expected["value"]:
                observation["value"] = values.get("value")
    if check.returncode == 0 and "call_order" in expected:
        ir = run_process(
            [str(kova_bin), "check", fixture_id, "--emit-llvm", "--opt=0"],
            root,
            env,
            timeout=120,
        )
        if ir.returncode == 0:
            call_order = []
            for line in ir.stdout.splitlines():
                stripped = line.lstrip()
                if "call " not in f" {stripped} ":
                    continue
                match = re.search(r"@([A-Za-z0-9_$.\-]+)", stripped)
                if match is None:
                    continue
                name = match.group(1).lstrip("@")
                for wanted in expected["call_order"]:
                    if (name == wanted or name.endswith("__" + wanted)) and wanted not in call_order:
                        call_order.append(wanted)
            observation["call_order"] = call_order
    ir_expect = expected.get("ir")
    if check.returncode == 0 and isinstance(ir_expect, dict):
        emitted = run_process(
            [str(kova_bin), "check", fixture_id, "--emit-llvm", "--opt=0"],
            root,
            env,
            timeout=120,
        )
        if emitted.returncode == 0:
            block = function_ir(emitted.stdout, ir_expect["function"])
            if block is not None:
                observation["ir"] = {
                    "function": ir_expect["function"],
                    "flags": [
                        flag for flag in ("fast", "reassoc", "nnan", "ninf", "contract")
                        if re.search(rf"\b{flag}\b", block)
                    ],
                    "operations": ir_operations(block),
                }
            else:
                observation["ir"] = {"function": ir_expect["function"], "flags": [], "operations": []}
    return observation


def record_verdict(expected: dict[str, Any], observed: dict[str, Any], mode: str) -> str:
    if mode == "inventory":
        return "not_run"
    if observed.get("check_exit") != expected.get("check_exit"):
        return "fail"
    diagnostic_expected = expected.get("diagnostic_codes", [])
    if diagnostic_expected:
        actual = observed.get("diagnostic_codes", [])
        if not all(
            any(item["code"] == want["code"] and item["severity"] == want["severity"] and item["category"] == want["category"] for item in actual)
            for want in diagnostic_expected
        ):
            return "fail"
    for message in expected.get("diagnostic_contains", []):
        if message not in json.dumps(observed):
            return "fail"
    successful = expected.get("check_exit") == 0
    if successful and "program_exit" in expected and observed.get("program_exit") != expected["program_exit"]:
        return "fail"
    if successful and "value" in expected and observed.get("value") != expected["value"]:
        return "fail"
    if successful and "stdout_values" in expected:
        printed = observed.get("printed")
        if not isinstance(printed, dict):
            return "fail"
        for key, want in expected["stdout_values"].items():
            if printed.get(key) != want:
                return "fail"
    ir_expect = expected.get("ir")
    if isinstance(ir_expect, dict):
        actual_ir = observed.get("ir")
        if not isinstance(actual_ir, dict):
            return "fail"
        operations = actual_ir.get("operations", [])
        required = ir_expect.get("required", [])
        for want in required:
            if want not in operations:
                first = want.split(" ", 1)[0]
                if first not in operations:
                    return "fail"
        for forbidden in ir_expect.get("forbidden", []):
            if forbidden in actual_ir.get("flags", operations):
                return "fail"
    if "call_order" in expected:
        actual_order = observed.get("call_order")
        if not isinstance(actual_order, list) or actual_order != expected["call_order"]:
            return "fail"
    return "pass"


def build_report(
    *,
    root: Path,
    schema: dict[str, Any],
    expected: dict[str, Any],
    kova_bin: Path | None,
) -> tuple[dict[str, Any], list[str]]:
    validator = JsonSchemaV1(schema)
    fixture_errors: list[str] = []
    validator._validate(
        expected,
        validator.resolve("#/$defs/expectationFixture"),
        "$",
        fixture_errors,
    )
    if fixture_errors:
        raise BaselineError("expected-baselines.json does not conform to schema-v1: " + "; ".join(fixture_errors))

    errors: list[str] = []
    audit_sources(root, expected)
    records = expected.get("records")
    if not isinstance(records, list) or not records:
        raise BaselineError("expected-baselines.json records must be a non-empty array")
    ids = [record.get("id") for record in records if isinstance(record, dict)]
    duplicate_ids = sorted({item for item in ids if ids.count(item) > 1})
    if duplicate_ids:
        raise BaselineError("duplicate record IDs: " + ", ".join(duplicate_ids))
    if sorted(ids) != ids:
        raise BaselineError("record IDs must be sorted in expected-baselines.json")
    if sorted(expected.get("permission_classes", [])) != sorted(PERMISSION_CLASSES):
        raise BaselineError("permission_classes must match the locked five-class inventory")
    fixtures = list(sorted((root / FIXTURE_PREFIX).glob("*.kova")))
    if not fixtures:
        raise BaselineError("fixture directory is empty")
    declared_fixture_ids = {record["fixture_id"] for record in records}
    actual_fixture_ids = {repo_relative(root, path) for path in fixtures}
    if declared_fixture_ids != actual_fixture_ids:
        raise BaselineError(
            "fixture set mismatch: expected="
            + ", ".join(sorted(declared_fixture_ids))
            + " actual="
            + ", ".join(sorted(actual_fixture_ids))
        )
    for relative in expected.get("source_audit", []):
        if root.joinpath(relative).is_dir():
            raise BaselineError(f"source_audit entries must be files: {relative}")
    audited_set = {str(item) for item in expected.get("source_audit", [])}
    for relative in (
        "docs/annotations.md",
        "compiler/kova_emit_analysis.kova",
        "examples/sql_demo/v1_spring_aop_replacement.kova",
        "tests/conformance/comptime_hof_aspect_modal_effects.kova",
        "tests/cli/test_uninit_arith_fastmath.py",
        "tests/conformance/fast_math_test.kova",
    ):
        if relative not in audited_set:
            raise BaselineError(f"source_audit is missing {relative}")
    classified = {record["permission_class"] for record in records}
    if classified != set(PERMISSION_CLASSES):
        raise BaselineError("every permission class must have at least one record")
    legacy = [record for record in records if record["permission_class"] == "legacy_aspect"]
    pair_ids = sorted({record["pair_id"] for record in legacy})
    if len(pair_ids) != 1:
        raise BaselineError("legacy_aspect records must share exactly one pair_id")
    if not any(record["expected"].get("value") == 42 for record in legacy):
        raise BaselineError("legacy_aspect pair is missing the 42 observation")
    if not any(record["expected"].get("value") == 38 for record in legacy):
        raise BaselineError("legacy_aspect pair is missing the 38 observation")
    observed: dict[str, dict[str, Any]] = {}
    if kova_bin is not None:
        with tempfile.TemporaryDirectory(prefix="kova-annotation-permissions-") as directory:
            temp_root = Path(directory)
            for record in records:
                observed[record["id"]] = compiled_observation(
                    root=root,
                    temp_root=temp_root,
                    kova_bin=kova_bin,
                    fixture_id=record["fixture_id"],
                    expected=record["expected"],
                )
    output_records: list[dict[str, Any]] = []
    for record in records:
        item = dict(record)
        item["observed"] = observed.get(record["id"], {})
        item["verdict"] = record_verdict(record["expected"], item["observed"], "compiler" if kova_bin else "inventory")
        output_records.append(item)
    assert sorted(record["id"] for record in output_records) == sorted(ids)
    targets = sorted({record["fixture_id"] for record in output_records})
    result = {
        "schema_version": SCHEMA_VERSION,
        "artifact_id": ARTIFACT_ID,
        "commit": commit_id(root),
        "mode": "compiler" if kova_bin is not None else "inventory",
        "targets_checked": targets,
        "uncovered_items": expected.get("uncovered_items", []),
        "records": output_records,
    }
    errors.extend(validator.validate(result))
    return result, errors


def serialize_json(value: Any) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True) + "\n"


def write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(text, encoding="utf-8", newline="\n")
    os.replace(temporary, path)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--kova-bin", type=Path)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    root = args.repo_root.resolve()
    output_dir = args.output_dir.resolve()
    kova_bin = args.kova_bin.resolve() if args.kova_bin is not None else None
    try:
        schema = load_json(root, f"{TOOL_DIR}/schema-v1.json")
        expected = read_expected(root)
        if not isinstance(schema, dict):
            raise BaselineError("schema-v1.json must contain an object")
        if kova_bin is not None and not kova_bin.is_file():
            raise BaselineError(f"--kova-bin is not a file: {kova_bin}")
        report, errors = build_report(root=root, schema=schema, expected=expected, kova_bin=kova_bin)
        if report:
            write_atomic(output_dir / "annotation-permissions.v1.json", serialize_json(report))
        if errors:
            for error in errors:
                print(error, file=os.sys.stderr)
            return 1
        if kova_bin is not None:
            failing = [record["id"] for record in report["records"] if record["verdict"] != "pass"]
            if failing:
                print("failed records: " + ", ".join(failing), file=os.sys.stderr)
                return 1
        return 0
    except (BaselineError, OSError, ValueError) as error:
        print(f"annotation-permissions: {error}", file=os.sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
