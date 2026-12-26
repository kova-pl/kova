#!/usr/bin/env python3
"""Strict, dependency-free validator and canonical JSON writer for BMC model v1."""
import argparse
import json
from pathlib import Path
import sys

SCHEMA = Path(__file__).with_name("bmc_model_v1.schema.json")


class ValidationError(ValueError):
    pass


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValidationError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def loads(text):
    try:
        return json.loads(text, object_pairs_hook=_object,
                          parse_constant=lambda x: (_ for _ in ()).throw(ValidationError(f"invalid number: {x}")))
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ValidationError(str(exc)) from exc


def _shape(value, rule, root, path="$ "):
    if "$ref" in rule:
        rule = root["$defs"][rule["$ref"].split("/")[-1]]
    kind = rule.get("type")
    types = {"object": dict, "array": list, "string": str, "integer": int}
    if kind and (type(value) is not types[kind]):
        raise ValidationError(f"{path}: expected {kind}")
    if "const" in rule and value != rule["const"]:
        raise ValidationError(f"{path}: expected {rule['const']!r}")
    if kind == "string" and len(value) < rule.get("minLength", 0):
        raise ValidationError(f"{path}: empty string")
    if kind == "integer" and value < rule.get("minimum", value):
        raise ValidationError(f"{path}: below minimum")
    if kind == "object":
        props = rule.get("properties", {})
        missing = set(rule.get("required", [])) - value.keys()
        if missing:
            raise ValidationError(f"{path}: missing {sorted(missing)}")
        for key, item in value.items():
            sub = props.get(key, rule.get("additionalProperties", True))
            if sub is False:
                raise ValidationError(f"{path}: unsupported field {key} (liveness is not supported)")
            if isinstance(sub, dict):
                _shape(item, sub, root, path + "." + key)
    if kind == "array":
        if len(value) < rule.get("minItems", 0):
            raise ValidationError(f"{path}: too few items")
        if rule.get("uniqueItems") and len({json.dumps(v, sort_keys=True) for v in value}) != len(value):
            raise ValidationError(f"{path}: duplicate item")
        for i, item in enumerate(value):
            _shape(item, rule["items"], root, f"{path}[{i}]")


def validate(model):
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    _shape(model, schema, schema)
    ids = set()
    for section in ("variables", "states", "actors", "actions", "safety_goals"):
        for item in model[section]:
            ident = item["id"]
            if ident in ids:
                raise ValidationError(f"duplicate ID: {ident}")
            ids.add(ident)
    variables = {v["id"]: v for v in model["variables"]}
    states = {s["id"]: s["values"] for s in model["states"]}
    actors = {a["id"] for a in model["actors"]}
    for var in variables.values():
        if var["min"] > var["max"]:
            raise ValidationError(f"invalid bounds: {var['id']}")
    for ident, values in states.items():
        if values.keys() != variables.keys():
            raise ValidationError(f"state {ident}: expected exactly all variables")
        for name, value in values.items():
            if not variables[name]["min"] <= value <= variables[name]["max"]:
                raise ValidationError(f"state {ident}: {name} out of bounds")
    def references(names, available, context):
        unknown = set(names) - set(available)
        if unknown:
            raise ValidationError(f"{context}: unknown references {sorted(unknown)}")
    references(model["init"], states, "init")
    references(model["terminal"], states, "terminal")
    for action in model["actions"]:
        references([action["actor"]], actors, "action actor")
        references([action["from"], action["to"]], states, "action state")
        references(action["frame"], variables, "frame")
        if action["from"] in model["terminal"]:
            raise ValidationError("terminal state has outgoing action")
        before, after = states[action["from"]], states[action["to"]]
        unchanged = {v for v in variables if before[v] == after[v]}
        if set(action["frame"]) != unchanged:
            raise ValidationError(f"action {action['id']}: frame must list exactly unchanged variables")
    for goal in model["safety_goals"]:
        references(goal["holds_in"], states, "safety goal")
    mapped = set()
    for mapping in model["source_map"]:
        references([mapping["id"]], ids, "source map")
        if mapping["id"] in mapped:
            raise ValidationError(f"duplicate source mapping: {mapping['id']}")
        mapped.add(mapping["id"])
        if (mapping["end_line"], mapping["end_column"]) < (mapping["start_line"], mapping["start_column"]):
            raise ValidationError("source span ends before it starts")
    return model


def canonicalize(model):
    validate(model)
    # All arrays in v1 denote sets, never execution order.
    def normalize(value):
        if isinstance(value, dict):
            return {k: normalize(v) for k, v in value.items()}
        if isinstance(value, list):
            values = [normalize(v) for v in value]
            return sorted(values, key=lambda v: json.dumps(v, ensure_ascii=True, sort_keys=True, separators=(",", ":")))
        return value
    return json.dumps(normalize(model), ensure_ascii=True, sort_keys=True, separators=(",", ":")) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", type=Path)
    args = parser.parse_args()
    try:
        sys.stdout.buffer.write(canonicalize(loads(args.model.read_text(encoding="utf-8"))).encode("utf-8"))
    except (OSError, UnicodeError, ValidationError) as exc:
        print(f"invalid BMC model: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
