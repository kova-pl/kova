"""Audit diagnostic identities in source and, with --compiler, every live CLI card."""

import argparse
import json
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = Path("compiler/diagnostics/registry.kova")
CODE = re.compile(r"\b(?:(?:[EW]|CLI)[0-9]{4}|KOV-PERF-[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*)\b")
POLICY = re.compile(r'\b(?:warn_policy|emit_policy_warning)\s*\(\s*'
                    r'(?:(?:[^,;{}"]+,\s*){2})?(?P<rule>"(?:[^"\\]|\\.)*")')
CARD = ("invariant", "wrong", "right")
# A deletion or reactivation of a shipped tombstone must fail independently
# of whether this checkout happens to contain any references to it.
TOMBSTONES = {"W0112", "W1202", "W1208", "W1209", "E1906"}
# Public cards without a literal emitter (reserved usage codes and external buffers).
PUBLIC_CARDS = {f"CLI{i:04d}" for i in range(1, 10)} | {"E0948", "E0981", "E0982"}
SOURCE_SUFFIXES = {".kova", ".py", ".c", ".cc", ".cpp", ".h", ".hpp", ".lean", ".sh"}
STRING = r'"(?:[^"\\]|\\.)*"'
ROW = re.compile(r'if (?P<keys>name == "[^"\n]+"(?: \|\| name == "[^"\n]+")*) \{\s*'
                 r'return DiagnosticRule \{ (?P<body>.*?) \}\s*\}', re.S)
FIELD = re.compile(rf'(\w+): ({STRING}|true|false)')


def parse_registry(source, *, policy_names=None):
    rules = {}
    names = {}
    slugs = {}
    lint_end = source.find("pub fn diagnostic_registry_lookup")
    for match in ROW.finditer(source):
        fields = FIELD.findall(match["body"])
        row = {key: json.loads(value) for key, value in fields}
        code = row.get("code", "")
        if len(row) != len(fields) or not CODE.fullmatch(code) or code in rules:
            raise ValueError(f"invalid or duplicate definition {code}")
        slug = row.get("slug")
        if not slug or slug in slugs or not row.get("category"):
            raise ValueError(f"{code} missing category or missing/duplicate slug {slug}")
        slugs[slug] = code
        keys = re.findall(STRING, match["keys"])
        for key in map(json.loads, keys):
            if key in names or (CODE.fullmatch(key) and key != code):
                raise ValueError(f"{code} colliding lookup key {key}")
            names[key] = code
            if (policy_names is not None and match.start() < lint_end
                    and row.get("status") == "active" and row["category"] == "warning"):
                policy_names.add(key)
        if names.get(code) != code or (len(keys) > 1 and names.get(slug) != code):
            raise ValueError(f"{code} unreachable identity")
        if row.get("status") == "active":
            if not all(row.get(k, "").strip() for k in CARD):
                raise ValueError(f"{code} incomplete card")
            size = sum(len(row[k].encode("utf-8")) for k in CARD)
            if size > 250:
                raise ValueError(f"{code} card uses {size} bytes")
        elif row.get("status") != "retired":
            raise ValueError(f"{code} invalid status")
        rules[code] = row
    for slug, code in slugs.items():
        if names.get(slug, code) != code:
            raise ValueError(f"{code} slug collides with lookup key {slug}")
    if len(rules) != len(re.findall(r'(?<!struct )DiagnosticRule\s*\{\s*\w+:', source)):
        raise ValueError("unparsed diagnostic definition")
    return rules


# Published wire values, scoped to their root. Require explicit review for changes.
REASONS = {
    "E0202": set((
        "type_mismatch unknown_type generic_arity receiver_mismatch array_length recursive_value "
        "recursive_specialization inference unknown_trait call_arity index_bounds missing_field "
        "invalid_field callback_mutability invalid_void invalid_operand invalid_cast tuple_shape "
        "literal_range invalid_type "
    ).split()),
    "E0712": set((
        "borrow_return borrow_store borrow_escape owner_mutation borrow_conflict unnamed_owner "
        "view_capture view_channel view_erasure view_return view_storage invalid_borrow "
    ).split()),
    "E0813": set((
        "storage_quota depth_limit index_bounds division_by_zero overflow unroll_limit "
        "invalid_range meta_context invalid_literal allocation_failure invalid_comptime "
    ).split()),
    "E0815": set((
        "discriminant_range invalid_representation layout_unavailable unknown_config "
        "unknown_builder_method unknown_member invalid_annotation generic_arity non_concrete_type "
        "type_kind invalid_metadata "
    ).split()),
    "E1905": set((
        "test_removed test_downgraded coverage_narrowed contract_removed requires_strengthened "
        "escape_hatch_increase annotation_regression "
    ).split()),
}


def audit_reasons(source, rules):
    classifier = source.partition("pub fn diagnostic_reason(")[2].partition("\n}")[0]
    seen = set()
    for code, body in re.findall(r'    if code == "(\w+)" \{(.*?)\n    \}', classifier, re.S):
        values = re.findall(r'return "([^"]*)"', body)
        if (code in seen or rules.get(code, {}).get("status") != "active"
                or len(values) != len(set(values)) or set(values) != REASONS.get(code)
                or not re.search(r'\n        return "[a-z_]+"$', body)):
            raise ValueError(f"{code} invalid or duplicate diagnostic reasons")
        seen.add(code)
    if seen != REASONS.keys():
        raise ValueError("missing diagnostic reason classifier")


def audit(root=ROOT):
    registry = (root / REGISTRY).read_text(encoding="utf-8")
    policy_names = set()
    rules = parse_registry(registry, policy_names=policy_names)
    audit_reasons(registry, rules)
    errors = []
    for code in sorted(TOMBSTONES):
        if rules.get(code, {}).get("status") != "retired":
            errors.append(f"{code} tombstone missing or reused")
    for code in sorted(PUBLIC_CARDS):
        if rules.get(code, {}).get("status") != "active":
            errors.append(f"{code} missing public card")
    for folder in ("compiler", "tools"):
        for file in sorted((root / folder).rglob("*")):
            path = file.relative_to(root)
            if path == REGISTRY or file.suffix not in SOURCE_SUFFIXES:
                continue
            source = file.read_text(encoding="utf-8")
            if re.search(r'(?:DiagnosticRule|LintRuleSpec)\s*\{\s*\w+:', source):
                errors.append(f"{path} defines diagnostic metadata outside the registry")
            # Reading the former todo code in a legacy ledger is not an emission.
            if path == Path("compiler/lint/baseline.kova"):
                source = source.replace('rule == "E1906"', '')
            for match in POLICY.finditer(source):
                rule = json.loads(match["rule"])
                start = source.rfind("\n", 0, match.start()) + 1
                if source[start:match.start()].lstrip().startswith(("//", "# ", "-- ")):
                    continue
                if rule not in policy_names:
                    number = source.count("\n", 0, start) + 1
                    errors.append(f"{path}:{number} unregistered policy warning {rule}")
            for number, line in enumerate(source.splitlines(), 1):
                if line.lstrip().startswith(("//", "# ", "-- ")):
                    continue
                for code in CODE.findall(line):
                    if code not in rules:
                        errors.append(f"{path}:{number} unregistered {code}")
                    elif rules[code]["status"] == "retired":
                        errors.append(f"{path}:{number} retired {code}")
    if errors:
        raise ValueError("\n".join(errors))
    return rules


def verify_explain(compiler, rules):
    for code, row in sorted(rules.items()):
        result = subprocess.run([compiler, "explain", code], capture_output=True, timeout=30)
        active = row["status"] == "active"
        keys = ("code", "slug", "category", "status") + (CARD if active else ())
        if result.returncode != (0 if active else 1):
            raise ValueError(f"{code} explain failed: {result.stdout!r} {result.stderr!r}")
        response = json.loads(result.stdout)
        if response.get("schema") != "kova.diag-explain.v1" or any(response.get(k) != row[k] for k in keys):
            raise ValueError(f"{code} explain mismatch: {response}")
        if active and "error" in response:
            raise ValueError(f"{code} explain returned an error: {response}")
        if not active and response.get("error") != "retired diagnostic code":
            raise ValueError(f"{code} expected retirement notice: {response}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compiler", type=Path)
    args = parser.parse_args()
    try:
        registry = audit()
        if args.compiler:
            verify_explain(args.compiler.resolve(), registry)
    except ValueError as error:
        raise SystemExit(str(error))
    active = sum(row["status"] == "active" for row in registry.values())
    print(f"{active} active cards, {len(registry) - active} retired codes")
