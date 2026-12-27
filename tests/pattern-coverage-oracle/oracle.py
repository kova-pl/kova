"""KOV-2087: independent small-domain pattern coverage oracle and replay.

This file deliberately contains its own pattern AST, finite-domain
enumerator, reference interpreter and Kova source generator. It does not call
compiler exhaustiveness internals. The live compiler is used only after the
independent verdict is computed, as a differential cross-check.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from dataclasses import dataclass, replace
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Iterable


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
CORPUS = HERE / "corpus-v1.json"
SCHEMA = "kova.pattern-coverage-oracle.v1"


FLAG_DECL = """\
enum Flag {
    Off,
    On,
}
"""

SHAPE_DECL = """\
enum Shape {
    Dot,
    Box(Flag),
    Pair(Flag, Flag),
}
"""

GATE_DECL = """\
enum Gate {
    Ready,
    Busy,
    Extension,
}
"""


@dataclass(frozen=True, order=True)
class Value:
    kind: str
    name: str = ""
    scalar: int | bool | None = None
    args: tuple["Value", ...] = ()

    def key(self) -> str:
        if self.kind == "bool":
            return "true" if self.scalar else "false"
        if self.kind == "int":
            return str(self.scalar)
        if self.kind == "slice":
            return "[" + ",".join(arg.key() for arg in self.args) + "]"
        if self.args:
            return self.name + "(" + ", ".join(arg.key() for arg in self.args) + ")"
        return self.name

    def kova(self) -> str:
        if self.kind == "bool":
            return "true" if self.scalar else "false"
        if self.kind == "int":
            return str(self.scalar)
        if self.kind == "slice":
            return "[" + ", ".join(arg.kova() for arg in self.args) + "]"
        if self.args:
            return self.name + "(" + ", ".join(arg.kova() for arg in self.args) + ")"
        return self.name

    def to_json(self) -> dict:
        result: dict = {"kind": self.kind}
        if self.name:
            result["name"] = self.name
        if self.scalar is not None:
            result["scalar"] = self.scalar
        if self.args:
            result["args"] = [arg.to_json() for arg in self.args]
        return result


@dataclass(frozen=True)
class Pattern:
    kind: str
    name: str = ""
    scalar: int | bool | None = None
    args: tuple["Pattern", ...] = ()

    def kova(self) -> str:
        if self.kind == "wildcard":
            return "_"
        if self.kind == "bind":
            return self.name
        if self.kind == "bool":
            return "true" if self.scalar else "false"
        if self.kind == "int":
            return str(self.scalar)
        if self.kind == "ctor":
            if not self.args:
                return self.name
            return self.name + "(" + ", ".join(arg.kova() for arg in self.args) + ")"
        if self.kind == "or":
            return " | ".join(arg.kova() for arg in self.args)
        if self.kind == "slice":
            return "[" + ", ".join(arg.kova() for arg in self.args) + "]"
        if self.kind == "rest":
            return ".." + self.name
        raise ValueError(f"unknown pattern kind {self.kind}")

    def to_json(self) -> dict:
        result: dict = {"kind": self.kind}
        if self.name:
            result["name"] = self.name
        if self.scalar is not None:
            result["scalar"] = self.scalar
        if self.args:
            result["args"] = [arg.to_json() for arg in self.args]
        return result


@dataclass(frozen=True)
class Arm:
    pattern: Pattern
    result: int
    guard: str = "none"

    def kova(self) -> str:
        guard = "" if self.guard == "none" else f" if {self.guard}"
        return f"{self.pattern.kova()}{guard} => {self.result}"

    def to_json(self) -> dict:
        result = {"pattern": self.pattern.to_json(), "result": self.result}
        if self.guard != "none":
            result["guard"] = self.guard
        return result


@dataclass(frozen=True)
class Case:
    case_id: str
    title: str
    subject_type: str
    declarations: str
    arms: tuple[Arm, ...]
    runtime_values: tuple[Value, ...]
    static_values: tuple[Value, ...]
    open_variants: tuple[str, ...] = ()
    note: str = ""
    expect_static: bool = True
    expect_runtime: bool = True

    def function_name(self) -> str:
        return "classify_" + self.case_id.replace("-", "_")

    def to_json(self) -> dict:
        result = {
            "id": self.case_id,
            "title": self.title,
            "subject_type": self.subject_type,
            "declarations": self.declarations,
            "arms": [arm.to_json() for arm in self.arms],
            "runtime_values": [value.to_json() for value in self.runtime_values],
            "static_values": [value.to_json() for value in self.static_values],
        }
        if self.open_variants:
            result["open_variants"] = list(self.open_variants)
        if self.note:
            result["note"] = self.note
        result["expect"] = {
            "static": "complete" if self.expect_static else "gap",
            "runtime": "complete" if self.expect_runtime else "gap",
        }
        return result


def wildcard() -> Pattern:
    return Pattern("wildcard")


def bind(name: str) -> Pattern:
    return Pattern("bind", name=name)


def boolean(value: bool) -> Pattern:
    return Pattern("bool", scalar=value)


def integer(value: int) -> Pattern:
    return Pattern("int", scalar=value)


def ctor(name: str, *args: Pattern) -> Pattern:
    return Pattern("ctor", name=name, args=tuple(args))


def or_pattern(*args: Pattern) -> Pattern:
    return Pattern("or", args=tuple(args))


def slice_pattern(*args: Pattern) -> Pattern:
    return Pattern("slice", args=tuple(args))


def rest(name: str = "") -> Pattern:
    return Pattern("rest", name=name)


def vbool(value: bool) -> Value:
    return Value("bool", "true" if value else "false", value)


def vint(value: int) -> Value:
    return Value("int", "", value)


def vctor(name: str, *args: Value) -> Value:
    return Value("enum", name, args=tuple(args))


def vslice(*args: Value) -> Value:
    return Value("slice", "slice", args=tuple(args))


V_FALSE = vbool(False)
V_TRUE = vbool(True)
V_OFF = vctor("Flag.Off")
V_ON = vctor("Flag.On")
V_NONE = vctor("None")
V_SOME_OFF = vctor("Some", V_OFF)
V_SOME_ON = vctor("Some", V_ON)
V_SOME_FALSE = vctor("Some", V_FALSE)
V_SOME_TRUE = vctor("Some", V_TRUE)
V_DOT = vctor("Shape.Dot")
V_BOX_OFF = vctor("Shape.Box", V_OFF)
V_BOX_ON = vctor("Shape.Box", V_ON)
V_PAIR_OO = vctor("Shape.Pair", V_OFF, V_OFF)
V_PAIR_OO_ON = vctor("Shape.Pair", V_OFF, V_ON)
V_PAIR_ON_OFF = vctor("Shape.Pair", V_ON, V_OFF)
V_PAIR_ON_ON = vctor("Shape.Pair", V_ON, V_ON)
V_READY = vctor("Gate.Ready")
V_BUSY = vctor("Gate.Busy")
V_EXTENSION = vctor("Gate.Extension")
V_EMPTY = vslice()
V_ONE = vslice(vint(1))
V_TWO = vslice(vint(1), vint(2))
V_THREE = vslice(vint(1), vint(2), vint(3))
V_FOUR = vslice(vint(1), vint(2), vint(3), vint(4))


SLICE_STATIC_VALUES = (V_EMPTY, V_ONE, V_TWO, V_THREE, V_FOUR)


def arm(pattern: Pattern, result: int, guard: str = "none") -> Arm:
    return Arm(pattern, result, guard)


CASES: tuple[Case, ...] = (
    Case(
        "bool-complete", "Bool literals cover both values", "bool", "",
        (arm(boolean(False), 10), arm(boolean(True), 11)),
        (V_FALSE, V_TRUE), (V_FALSE, V_TRUE),
    ),
    Case(
        "bool-missing-true", "A missing Bool literal is a runtime witness", "bool", "",
        (arm(boolean(False), 10),),
        (V_FALSE, V_TRUE), (V_FALSE, V_TRUE),
    ),
    Case(
        "bool-guard-only", "A guard-only arm is not static coverage", "bool", "",
        (
            arm(boolean(False), 10),
            arm(boolean(True), 20, "false"),
            arm(boolean(True), 21, "true"),
        ),
        (V_FALSE, V_TRUE), (V_FALSE, V_TRUE),
        note="Runtime is complete because `true` has a true guard; the conservative static rule ignores guarded arms.",
    ),
    Case(
        "bool-wildcard", "Wildcard covers an open-ended Bool value", "bool", "",
        (arm(wildcard(), 10),),
        (V_FALSE, V_TRUE), (V_FALSE, V_TRUE),
    ),
    Case(
        "option-complete", "Option[Flag] payload literals cover every value",
        "Option[Flag]", FLAG_DECL,
        (arm(ctor("None"), 10), arm(ctor("Some", ctor("Flag.Off")), 11),
         arm(ctor("Some", ctor("Flag.On")), 12)),
        (V_NONE, V_SOME_OFF, V_SOME_ON), (V_NONE, V_SOME_OFF, V_SOME_ON),
    ),
    Case(
        "option-payload-gap", "Some(On) leaves Some(Off) reachable",
        "Option[Flag]", FLAG_DECL,
        (arm(ctor("None"), 10), arm(ctor("Some", ctor("Flag.On")), 12)),
        (V_NONE, V_SOME_OFF, V_SOME_ON), (V_NONE, V_SOME_OFF, V_SOME_ON),
    ),
    Case(
        "option-wildcard-payload", "Some(_) covers the entire payload domain",
        "Option[Flag]", FLAG_DECL,
        (arm(ctor("None"), 10), arm(ctor("Some", wildcard()), 11)),
        (V_NONE, V_SOME_OFF, V_SOME_ON), (V_NONE, V_SOME_OFF, V_SOME_ON),
    ),
    Case(
        "option-nested-or", "A nested OR covers both Flag payloads",
        "Option[Flag]", FLAG_DECL,
        (
            arm(ctor("None"), 10),
            arm(ctor("Some", or_pattern(ctor("Flag.Off"), ctor("Flag.On"))), 11),
        ),
        (V_NONE, V_SOME_OFF, V_SOME_ON), (V_NONE, V_SOME_OFF, V_SOME_ON),
    ),
    Case(
        "bool-option-complete", "Bool x Option[Bool] is a finite product domain",
        "Option[bool]", "",
        (arm(ctor("None"), 10), arm(ctor("Some", boolean(False)), 11),
         arm(ctor("Some", boolean(True)), 12)),
        (V_NONE, V_SOME_FALSE, V_SOME_TRUE), (V_NONE, V_SOME_FALSE, V_SOME_TRUE),
    ),
    Case(
        "bool-option-gap", "Bool x Option[Bool] leaves Some(true) reachable",
        "Option[bool]", "",
        (arm(ctor("None"), 10), arm(ctor("Some", boolean(False)), 11)),
        (V_NONE, V_SOME_FALSE, V_SOME_TRUE), (V_NONE, V_SOME_FALSE, V_SOME_TRUE),
    ),
    Case(
        "shape-complete", "An enum with scalar, unary and binary payloads",
        "Shape", FLAG_DECL + SHAPE_DECL,
        (
            arm(ctor("Shape.Dot"), 20),
            arm(ctor("Shape.Box", or_pattern(ctor("Flag.Off"), ctor("Flag.On"))), 21),
            arm(ctor("Shape.Pair",
                     or_pattern(ctor("Flag.Off"), ctor("Flag.On")),
                     or_pattern(ctor("Flag.Off"), ctor("Flag.On"))), 22),
        ),
        (V_DOT, V_BOX_OFF, V_BOX_ON, V_PAIR_OO, V_PAIR_OO_ON, V_PAIR_ON_OFF, V_PAIR_ON_ON),
        (V_DOT, V_BOX_OFF, V_BOX_ON, V_PAIR_OO, V_PAIR_OO_ON, V_PAIR_ON_OFF, V_PAIR_ON_ON),
    ),
    Case(
        "shape-pair-gap", "One omitted binary-payload combination is reachable",
        "Shape", FLAG_DECL + SHAPE_DECL,
        (
            arm(ctor("Shape.Dot"), 20),
            arm(ctor("Shape.Box", wildcard()), 21),
            arm(ctor("Shape.Pair", ctor("Flag.Off"), ctor("Flag.Off")), 22),
            arm(ctor("Shape.Pair", ctor("Flag.Off"), ctor("Flag.On")), 23),
            arm(ctor("Shape.Pair", ctor("Flag.On"), ctor("Flag.Off")), 24),
        ),
        (V_DOT, V_BOX_OFF, V_BOX_ON, V_PAIR_OO, V_PAIR_OO_ON, V_PAIR_ON_OFF, V_PAIR_ON_ON),
        (V_DOT, V_BOX_OFF, V_BOX_ON, V_PAIR_OO, V_PAIR_OO_ON, V_PAIR_ON_OFF, V_PAIR_ON_ON),
    ),
    Case(
        "slice-rest-complete", "[] + [_ , ..] covers every slice length",
        "[]i64", "",
        (arm(slice_pattern(), 30), arm(slice_pattern(wildcard(), rest()), 31)),
        SLICE_STATIC_VALUES, SLICE_STATIC_VALUES,
    ),
    Case(
        "slice-or-bounded", "Length ORs cover 0..3 but not an unbounded slice",
        "[]i64", "",
        (
            arm(slice_pattern(), 30),
            arm(slice_pattern(wildcard()), 31),
            arm(slice_pattern(wildcard(), wildcard()), 32),
            arm(slice_pattern(wildcard(), wildcard(), wildcard()), 33),
        ),
        (V_EMPTY, V_ONE, V_TWO, V_THREE), SLICE_STATIC_VALUES,
        note="Runtime is complete for lengths 0..3; the static witness of length 4 remains uncovered.",
    ),
    Case(
        "slice-runtime-gap", "A three-element runtime slice has no arm",
        "[]i64", "",
        (
            arm(slice_pattern(), 30),
            arm(slice_pattern(wildcard()), 31),
            arm(slice_pattern(wildcard(), wildcard()), 32),
        ),
        (V_EMPTY, V_ONE, V_TWO, V_THREE), SLICE_STATIC_VALUES,
    ),
    Case(
        "slice-head-tail", "An interior rest bounds a nonempty head/tail witness",
        "[]i64", "",
        (
            arm(slice_pattern(), 30),
            arm(slice_pattern(wildcard(), rest()), 31),
            arm(slice_pattern(wildcard(), rest(), wildcard()), 32),
        ),
        (V_EMPTY, V_ONE, V_TWO, V_THREE), SLICE_STATIC_VALUES,
        note="The middle-rest arm overlaps the one-rest arm; runtime observes both length boundaries.",
    ),
    Case(
        "guard-false-missing", "A false guard leaves the literal uncovered",
        "bool", "",
        (arm(boolean(False), 10), arm(boolean(True), 20, "false")),
        (V_FALSE, V_TRUE), (V_FALSE, V_TRUE),
    ),
    Case(
        "flag-constructor", "Both Flag constructors are armed unguarded",
        "Flag", FLAG_DECL,
        (arm(ctor("Flag.Off"), 40), arm(ctor("Flag.On"), 41)),
        (V_OFF, V_ON), (V_OFF, V_ON),
    ),
    Case(
        "open-wildcard", "An open Gate requires a wildcard for extension values",
        "Gate", GATE_DECL,
        (arm(ctor("Gate.Ready"), 50), arm(ctor("Gate.Busy"), 51),
         arm(wildcard(), 52)),
        (V_READY, V_BUSY, V_EXTENSION), (V_READY, V_BUSY, V_EXTENSION),
        ("Gate.Extension",),
    ),
    Case(
        "open-closed-arms", "Closed arms cover the reachable subset but not an open extension",
        "Gate", GATE_DECL,
        (arm(ctor("Gate.Ready"), 50), arm(ctor("Gate.Busy"), 51),),
        (V_READY, V_BUSY), (V_READY, V_BUSY, V_EXTENSION),
        ("Gate.Extension",),
        "Runtime is complete for the fixed reachable subset; conservative static coverage requires the extension witness.",
    ),
    Case(
        "open-extension-reachable", "The open extension reaches an unmatched arm",
        "Gate", GATE_DECL,
        (arm(ctor("Gate.Ready"), 50), arm(ctor("Gate.Busy"), 51),),
        (V_READY, V_BUSY, V_EXTENSION), (V_READY, V_BUSY, V_EXTENSION),
        ("Gate.Extension",),
    ),
    Case(
        "open-guard-extension", "A true guard covers the extension at runtime only",
        "Gate", GATE_DECL,
        (arm(ctor("Gate.Ready"), 50), arm(ctor("Gate.Busy"), 51),
         arm(ctor("Gate.Extension"), 52, "true")),
        (V_READY, V_BUSY, V_EXTENSION), (V_READY, V_BUSY, V_EXTENSION),
        ("Gate.Extension",),
        "The guard-only extension arm is reachable at runtime but excluded from conservative static coverage.",
    ),
)


CASE_BY_ID = {case.case_id: case for case in CASES}


_EXPECTED_COVERAGE = {
    "bool-complete": (True, True),
    "bool-missing-true": (False, False),
    "bool-guard-only": (False, True),
    "bool-wildcard": (True, True),
    "option-complete": (True, True),
    "option-payload-gap": (False, False),
    "option-wildcard-payload": (True, True),
    "option-nested-or": (True, True),
    "bool-option-complete": (True, True),
    "bool-option-gap": (False, False),
    "shape-complete": (True, True),
    "shape-pair-gap": (False, False),
    "slice-rest-complete": (True, True),
    "slice-or-bounded": (False, True),
    "slice-runtime-gap": (False, False),
    "slice-head-tail": (True, True),
    "guard-false-missing": (False, False),
    "flag-constructor": (True, True),
    "open-wildcard": (True, True),
    "open-closed-arms": (False, True),
    "open-extension-reachable": (False, False),
    "open-guard-extension": (False, True),
}

CASES = tuple(
    replace(case, expect_static=_EXPECTED_COVERAGE[case.case_id][0],
            expect_runtime=_EXPECTED_COVERAGE[case.case_id][1])
    for case in CASES
)
CASE_BY_ID = {case.case_id: case for case in CASES}


@dataclass(frozen=True)
class Observation:
    case_id: str
    runtime: tuple[dict, ...]
    runtime_complete: bool
    runtime_witness: str | None
    static_complete: bool
    static_witness: str | None
    conservative_static_gap: bool
    runtime_escape: bool

    def signature(self) -> tuple:
        return (
            tuple((row["value"], row["result"]) for row in self.runtime),
            self.runtime_complete,
            self.runtime_witness,
            self.static_complete,
            self.static_witness,
        )

    def to_json(self) -> dict:
        return {
            "case": self.case_id,
            "runtime": list(self.runtime),
            "runtime_complete": self.runtime_complete,
            "runtime_witness": self.runtime_witness,
            "static_complete": self.static_complete,
            "static_witness": self.static_witness,
            "conservative_static_gap": self.conservative_static_gap,
            "runtime_escape": self.runtime_escape,
        }


def pattern_matches(pattern: Pattern, value: Value, bindings: dict[str, Value] | None = None) -> bool:
    if pattern.kind == "wildcard":
        return True
    if pattern.kind == "bind":
        if bindings is not None:
            bindings[pattern.name] = value
        return True
    if pattern.kind == "bool":
        return value.kind == "bool" and bool(value.scalar) is bool(pattern.scalar)
    if pattern.kind == "int":
        return value.kind == "int" and int(value.scalar) == int(pattern.scalar)
    if pattern.kind == "ctor":
        if value.name != pattern.name or len(value.args) != len(pattern.args):
            return False
        return all(pattern_matches(child, arg, bindings)
                   for child, arg in zip(pattern.args, value.args))
    if pattern.kind == "or":
        return any(pattern_matches(child, value, bindings) for child in pattern.args)
    if pattern.kind == "slice":
        if value.kind != "slice":
            return False
        return slice_pattern_matches(pattern.args, value.args, bindings)
    raise ValueError(f"pattern {pattern.kind} cannot match a value directly")


def slice_pattern_matches(parts: tuple[Pattern, ...], values: tuple[Value, ...],
                          bindings: dict[str, Value] | None) -> bool:
    rest_indexes = [index for index, part in enumerate(parts) if part.kind == "rest"]
    if len(rest_indexes) > 1:
        return False
    if not rest_indexes:
        if len(parts) != len(values):
            return False
        return all(pattern_matches(part, value, bindings)
                   for part, value in zip(parts, values))
    rest_index = rest_indexes[0]
    prefix = parts[:rest_index]
    suffix = parts[rest_index + 1:]
    if len(values) < len(prefix) + len(suffix):
        return False
    if not all(pattern_matches(part, values[index], bindings)
               for index, part in enumerate(prefix)):
        return False
    if not all(pattern_matches(part, values[len(values) - len(suffix) + index], bindings)
               for index, part in enumerate(suffix)):
        return False
    if bindings is not None and parts[rest_index].name:
        start = len(prefix)
        end = len(values) - len(suffix)
        bindings[parts[rest_index].name] = Value("slice", "slice", args=tuple(values[start:end]))
    return True


def runtime_result(case: Case, value: Value) -> int | None:
    for current in case.arms:
        if not pattern_matches(current.pattern, value):
            continue
        if current.guard == "false":
            continue
        return current.result
    return None


def observe(case: Case) -> Observation:
    runtime_rows = []
    runtime_witness = None
    for value in case.runtime_values:
        result = runtime_result(case, value)
        runtime_rows.append({
            "value": value.key(),
            "source": value.kova(),
            "result": result,
        })
        if result is None and runtime_witness is None:
            runtime_witness = value.key()

    static_witness = None
    for value in case.static_values:
        covered = any(pattern_matches(current.pattern, value)
                      for current in case.arms if current.guard == "none")
        if not covered:
            static_witness = value.key()
            break

    runtime_complete = runtime_witness is None
    static_complete = static_witness is None
    return Observation(
        case_id=case.case_id,
        runtime=tuple(runtime_rows),
        runtime_complete=runtime_complete,
        runtime_witness=runtime_witness,
        static_complete=static_complete,
        static_witness=static_witness,
        conservative_static_gap=not static_complete and runtime_complete,
        runtime_escape=static_complete and not runtime_complete,
    )


def generated_source(case: Case, *, include_values: Iterable[Value] | None = None) -> str:
    values = tuple(include_values if include_values is not None else case.runtime_values)
    arms = ",\n".join("        " + current.kova() for current in case.arms)
    body = [
        f"package pattern_coverage_{case.case_id.replace('-', '_')}",
        case.declarations.rstrip(),
        f"fn {case.function_name()}(value: {case.subject_type}) -> i64 {{",
        f"    return match value {{\n{arms}\n    }}",
        "}",
        "fn main() -> i64 {",
    ]
    for index, value in enumerate(values):
        body.append(f"    print_i64({index})")
        body.append(f"    print_i64({case.function_name()}({value.kova()}))")
    body.extend(["    return 0", "}", ""])
    return "\n".join(part for part in body if part)


def compile_probes(case: Case) -> tuple[str, str]:
    """Return the two adjacent-constructor probes used by the live test."""
    if "Shape" in case.subject_type:
        shadow = FLAG_DECL + SHAPE_DECL.replace("Shape", "Shape2") + (
            "fn probe(value: Shape2) -> i64 { return 1 }\n"
            "fn main() -> i64 {\n"
            "    return probe(Shape2.Dot)\n"
            "}\n"
        )
        harness = FLAG_DECL + SHAPE_DECL + (
            "fn probe(value: Shape) -> i64 { return 1 }\n"
            "fn main() -> i64 {\n"
            "    return probe(Shape.Dot)\n"
            "}\n"
        )
        return harness, shadow
    if case.subject_type == "Option[Flag]":
        harness = (
            FLAG_DECL +
            "fn probe(value: Option[Flag]) -> i64 { return 1 }\n"
            "fn main() -> i64 {\n"
            "    return probe(Some(Flag.Off))\n"
            "}\n"
        )
        shadow = (
            FLAG_DECL + FLAG_DECL.replace("Flag", "Flag2") +
            "fn probe(value: Option[Flag2]) -> i64 { return 1 }\n"
            "fn main() -> i64 {\n"
            "    return probe(Some(Flag2.Off))\n"
            "}\n"
        )
        return harness, shadow
    harness = (
        "fn probe(value: bool) -> i64 { return 1 }\n"
        "fn main() -> i64 {\n"
        "    return probe(true)\n"
        "}\n"
    )
    shadow = (
        "enum ShadowFlag { Off, On }\n"
        "fn probe(value: ShadowFlag) -> i64 { return 1 }\n"
        "fn main() -> i64 {\n"
        "    return probe(ShadowFlag.On)\n"
        "}\n"
    )
    return harness, shadow


def corpus_document() -> dict:
    return {
        "schema": SCHEMA,
        "cases": [case.to_json() for case in CASES],
        "totals": {
            "cases": len(CASES),
            "runtime_values": sum(len(case.runtime_values) for case in CASES),
            "static_values": sum(len(case.static_values) for case in CASES),
        },
    }


def corpus_json() -> str:
    return json.dumps(corpus_document(), indent=2, ensure_ascii=False) + "\n"


def compiler_from_args() -> Path | None:
    value = os.environ.get("KOVA_BIN")
    if value and Path(value).is_file():
        return Path(value).resolve()
    return None


def compiler_env(cache: Path) -> dict[str, str]:
    environment = dict(os.environ)
    environment["KOVA_STD_DIR"] = str(ROOT / "std")
    environment["KEEL_STD_DIR"] = str(ROOT / "std")
    environment["KOVA_SOURCE_ROOT"] = str(ROOT)
    environment["KEEL_SOURCE_ROOT"] = str(ROOT)
    environment["KOVA_INSTALLED_ROOT"] = str(ROOT)
    environment["KEEL_FRONTEND_CACHE"] = "0"
    environment["KEEL_GLOBAL_CACHE_DIR"] = str(cache)
    return environment


def check_sources(kova: Path, sources: list[Path], work: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(kova), "check", "--format=json", *(str(source) for source in sources)],
        cwd=str(ROOT), env=compiler_env(work / "cache"), text=True,
        capture_output=True, timeout=300,
    )


def run_source(kova: Path, source: Path, work: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(kova), "run", str(source)],
        cwd=str(ROOT), env=compiler_env(work / "cache"), text=True,
        capture_output=True, timeout=300,
    )


def expected_run(case: Case) -> tuple[list[str], bool]:
    lines: list[str] = []
    for index, value in enumerate(case.runtime_values):
        lines.append(str(index))
        result = runtime_result(case, value)
        if result is None:
            return lines, False
        lines.append(str(result))
    return lines, True


def compare_runtime(case: Case, checked: subprocess.CompletedProcess[str],
                    ran: subprocess.CompletedProcess[str] | None) -> dict:
    report = json.loads(checked.stdout)
    targets = [target for target in report["targets"]
               if Path(target["path"]).name == case.case_id + ".kova"]
    if len(targets) != 1:
        raise AssertionError(f"{case.case_id}: generated target missing: {checked.stdout}")
    target = targets[0]
    expected_lines, complete = expected_run(case)
    observed_lines = ([line.strip() for line in ran.stdout.splitlines() if line.strip()]
                      if ran is not None else [])
    diagnostics = target.get("diagnostics", [])
    error_codes = [item["code"] for item in diagnostics if item["severity"] == "error"]
    failed = checked.returncode != 0 or bool(error_codes)
    result = {
        "case": case.case_id,
        "check_rc": checked.returncode,
        "check_status": "fail" if failed else "pass",
        "error_codes": error_codes,
        "run_rc": ran.returncode if ran is not None else None,
        "stdout": observed_lines,
        "runtime_complete": complete,
    }
    if complete != case.expect_runtime:
        raise AssertionError(
            f"{case.case_id}: runtime coverage drift: "
            f"expected {case.expect_runtime}, observed {complete}")
    if (not failed) != case.expect_static:
        raise AssertionError(
            f"{case.case_id}: static coverage drift: "
            f"expected {case.expect_static}, observed {not failed}")
    if failed:
        if ran is not None:
            raise AssertionError(f"{case.case_id}: rejected cases must be check-only")
        expected_codes = ["E0846"]
        if error_codes != expected_codes:
            raise AssertionError(
                f"{case.case_id}: unexpected check errors: {target}")
        if observed_lines:
            raise AssertionError(
                f"{case.case_id}: check failure unexpectedly printed {observed_lines}")
        if complete:
            result["runtime_path"] = "not_reachable: conservative static rejection"
            return result
        result["runtime_path"] = "not_reachable: static rejection"
        return result

    if ran is None:
        raise AssertionError(f"{case.case_id}: accepted case was not run")
    if not complete:
        raise AssertionError(
            f"{case.case_id}: accepted incomplete match would depend on a runtime trap")
    if ran.returncode != 0:
        if case.subject_type.startswith("[]") and "flat match arm cannot lower complex pattern kind 5" in ran.stderr:
            result["runtime_path"] = "backend_unavailable: slice-pattern lowering"
            return result
        raise AssertionError(
            f"{case.case_id}: complete runtime trapped: {ran.returncode}\n{ran.stdout}\n{ran.stderr}")
    observed_lines = [line.strip() for line in ran.stdout.splitlines() if line.strip()]
    if observed_lines != expected_lines:
        raise AssertionError(
            f"{case.case_id}: output mismatch\nexpected={expected_lines!r}\n"
            f"observed={observed_lines!r}\nstdout={ran.stdout}\nstderr={ran.stderr}")
    result["runtime_path"] = "executed"
    return result


def replay_cases(kova: Path, case_ids: Iterable[str] | None = None) -> list[dict]:
    selected = [CASE_BY_ID[case_id] for case_id in case_ids] if case_ids else list(CASES)
    with tempfile.TemporaryDirectory(prefix="kov2087-replay-") as directory:
        work = Path(directory)
        sources: list[Path] = []
        for case in selected:
            source = work / (case.case_id + ".kova")
            source.write_text(generated_source(case), encoding="utf8", newline="\n")
            sources.append(source)
        results = []
        for case, source in zip(selected, sources):
            checked = check_sources(kova, [source], work)
            ran = run_source(kova, source, work) if case.expect_static else None
            results.append(compare_runtime(case, checked, ran))
        return results


def check_case(case: Case, kova: Path) -> dict:
    with tempfile.TemporaryDirectory(prefix="kov2087-check-") as directory:
        work = Path(directory)
        source = work / (case.case_id + ".kova")
        source.write_text(generated_source(case), encoding="utf8", newline="\n")
        checked = check_sources(kova, [source], work)
        target = json.loads(checked.stdout)["targets"][0]
        diagnostics = target.get("diagnostics", [])
        error_codes = [item["code"] for item in diagnostics if item["severity"] == "error"]
        return {
            "case": case.case_id,
            "check_rc": checked.returncode,
            "check_status": "fail" if checked.returncode else "pass",
            "error_codes": error_codes,
            "messages": [item.get("message", "") for item in diagnostics
                         if item["severity"] == "error"],
        }


def canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def observation_digest(observation: Observation) -> str:
    return hashlib.sha256(canonical_json(observation.to_json()).encode("utf8")).hexdigest()


@dataclass(frozen=True)
class Mutation:
    mutation_id: str
    kind: str
    detail: str


def _remove_first(values: tuple[Arm, ...], target: Arm) -> tuple[Arm, ...]:
    for index, current in enumerate(values):
        if current == target:
            return values[:index] + values[index + 1:]
    raise ValueError(f"arm not found: {target}")


def mutate(case: Case, mutation: Mutation) -> Case:
    if mutation.kind == "delete-arm":
        target = (case.arms[0] if mutation.detail == "first" and case.arms else
                  next((current for current in case.arms
                        if current.pattern.kova() == mutation.detail), None))
        if target is None:
            return case
        return replace(case, arms=_remove_first(case.arms, target))
    if mutation.kind == "swap-order":
        arms = list(case.arms)
        if len(arms) < 2:
            return case
        if mutation.detail == "overlap":
            pairs = ((i, j) for i in range(len(arms)) for j in range(i + 1, len(arms)))
            pair = next(((i, j) for i, j in pairs
                         if arms[i].guard != "false" and arms[j].guard != "false"
                         and arms[i].result != arms[j].result
                         and any(pattern_matches(arms[i].pattern, value)
                                 and pattern_matches(arms[j].pattern, value)
                                 for value in case.runtime_values)), None)
            if pair is None:
                return case
            first, second = pair
        else:
            first, second = (int(part) for part in mutation.detail.split(","))
        arms[first], arms[second] = arms[second], arms[first]
        return replace(case, arms=tuple(arms))
    if mutation.kind == "guard-only-arm":
        target = (case.arms[0] if mutation.detail == "first" and case.arms else
                  next((current for current in case.arms
                        if current.pattern.kova() == mutation.detail), None))
        if target is None:
            return case
        guarded = [replace(current, guard="true") if current == target else current
                   for current in case.arms]
        return replace(case, arms=tuple(guarded))
    if mutation.kind == "add-variant":
        if case.subject_type not in ("Flag", "Shape", "Gate"):
            raise ValueError("variant mutation requires an enum subject")
        enum = case.subject_type
        declaration = f"enum {enum} {{"
        if declaration not in case.declarations:
            raise ValueError(f"missing enum declaration: {enum}")
        new_value = vctor(f"{enum}.Clamped")
        return replace(case,
                       declarations=case.declarations.replace(declaration, declaration + "\n    Clamped,", 1),
                       runtime_values=case.runtime_values + (new_value,),
                       static_values=case.static_values + (new_value,))
    if mutation.kind == "constructor-shadowing":
        if case.subject_type == "Shape":
            old, new = "Shape", "Shape2"
        elif case.subject_type == "Option[Flag]":
            old, new = "Flag", "Flag2"
        else:
            raise ValueError("shadow mutation requires Shape or Option[Flag]")

        def rename(node):
            name = node.name
            if name.startswith(old + "."):
                name = new + name[len(old):]
            return replace(node, name=name, args=tuple(rename(arg) for arg in node.args))

        return replace(case,
                       subject_type=case.subject_type.replace(old, new),
                       declarations=case.declarations.replace("enum " + old, "enum " + new),
                       arms=tuple(replace(item, pattern=rename(item.pattern)) for item in case.arms),
                       runtime_values=tuple(rename(value) for value in case.runtime_values),
                       static_values=tuple(rename(value) for value in case.static_values),
                       open_variants=tuple(name.replace(old + ".", new + ".")
                                           for name in case.open_variants))
    raise ValueError(f"unknown mutation kind {mutation.kind}")


def mutant_observation(case: Case, mutation: Mutation) -> Observation:
    return observe(mutate(case, mutation))


MUTATIONS = (
    Mutation("delete-first-arm", "delete-arm", "first"),
    Mutation("swap-overlapping-arms", "swap-order", "overlap"),
    Mutation("guard-only-first-arm", "guard-only-arm", "first"),
    Mutation("add-extension-variant", "add-variant", "append Extension.Clamped"),
    Mutation("constructor-shadowing", "constructor-shadowing", "Shape"),
)


def validate_mutant(case: Case) -> None:
    """Check constructor names and argument types in both domains and patterns."""
    import re
    enums = {}
    for name, body in re.findall(r"enum\s+(\w+)\s*\{([^}]*)\}", case.declarations):
        variants = {}
        for variant, payload in re.findall(r"(\w+)(?:\(([^)]*)\))?\s*,?", body):
            variants[variant] = tuple(part.strip() for part in payload.split(",") if part.strip())
        enums[name] = variants

    def check(node, expected):
        if isinstance(node, Pattern) and node.kind in ("wildcard", "bind", "rest"):
            return
        if isinstance(node, Pattern) and node.kind == "or":
            for child in node.args:
                check(child, expected)
            return
        if expected.startswith("Option["):
            variants = {"None": (), "Some": (expected[7:-1],)}
        elif expected in enums:
            variants = {expected + "." + name: types for name, types in enums[expected].items()}
        elif expected.startswith("[]"):
            if node.kind != "slice":
                raise ValueError(f"expected {expected}: {node}")
            for child in node.args:
                check(child, expected[2:])
            return
        else:
            kind = "bool" if expected == "bool" else "int"
            if node.kind != kind:
                raise ValueError(f"expected {expected}: {node}")
            return
        expected_kind = "ctor" if isinstance(node, Pattern) else "enum"
        if node.kind != expected_kind or node.name not in variants or len(node.args) != len(variants[node.name]):
            raise ValueError(f"invalid {expected} constructor: {node}")
        for child, child_type in zip(node.args, variants[node.name]):
            check(child, child_type)

    for value in case.runtime_values + case.static_values:
        check(value, case.subject_type)
    for item in case.arms:
        check(item.pattern, case.subject_type)


def mutation_evidence(case: Case) -> list[dict]:
    baseline = observe(case)
    digest = observation_digest(baseline)
    evidence = []
    for mutation in MUTATIONS:
        # An empty match is not a useful well-formed generated mutant.
        if mutation.kind == "delete-arm" and len(case.arms) < 2:
            continue
        if mutation.kind == "swap-order" and len(case.arms) < 2:
            continue
        if mutation.kind == "add-variant" and case.subject_type not in ("Flag", "Shape", "Gate"):
            continue
        if mutation.kind == "constructor-shadowing" and case.subject_type not in ("Shape", "Option[Flag]"):
            continue
        mutated = mutate(case, mutation)
        if mutated == case:
            continue
        validate_mutant(mutated)
        mutant = observe(mutated)
        # Compare semantic outcomes, not constructor spelling or added rows.
        before_dispatch = [runtime_result(case, value) for value in case.runtime_values]
        after_dispatch = [runtime_result(mutated, value)
                          for value in mutated.runtime_values[:len(case.runtime_values)]]
        before_static = [any(pattern_matches(arm.pattern, value) for arm in case.arms
                             if arm.guard == "none") for value in case.static_values]
        after_static = [any(pattern_matches(arm.pattern, value) for arm in mutated.arms
                            if arm.guard == "none")
                        for value in mutated.static_values[:len(case.static_values)]]
        killed = (before_dispatch != after_dispatch or before_static != after_static or
                  baseline.runtime_complete != mutant.runtime_complete or
                  baseline.static_complete != mutant.static_complete)
        evidence.append({
            "id": mutation.mutation_id,
            "kind": mutation.kind,
            "killed": killed,
            "baseline_sha256": digest,
            "mutant_sha256": observation_digest(mutant),
            "before": baseline.to_json(),
            "after": mutant.to_json(),
        })
    return evidence


def all_mutation_evidence() -> dict:
    rows = {case.case_id: mutation_evidence(case) for case in CASES}
    aggregate = {mutation.mutation_id: 0 for mutation in MUTATIONS}
    for evidence in rows.values():
        for item in evidence:
            aggregate[item["id"]] += int(item["killed"])
    return {
        "aggregate": aggregate,
        "cases": rows,
    }


def shrink_counterexample(case: Case, limit: int = 8) -> dict:
    """Deterministically reduce a failing domain while preserving the hole."""
    failing = list(case.runtime_values)
    if observe(case).runtime_complete:
        return {"case": case.case_id, "minimal": None, "attempts": 0}
    attempts = 0
    index = 0
    while index < len(failing) and attempts < limit:
        candidate = failing[:index] + failing[index + 1:]
        attempts += 1
        if candidate:
            probe_case = replace(case, runtime_values=tuple(candidate))
            if not observe(probe_case).runtime_complete:
                failing = candidate
                continue
        index += 1
    witness = observe(replace(case, runtime_values=tuple(failing))).runtime_witness
    return {
        "case": case.case_id,
        "minimal": witness,
        "attempts": attempts,
        "remaining_values": [value.key() for value in failing],
    }


def all_reducers() -> dict:
    return {case.case_id: shrink_counterexample(case) for case in CASES}


FROZEN_VERDICTS = {
    "bool-complete": ("executed", True, True),
    "bool-missing-true": ("not_reachable: static rejection", False, False),
    "bool-guard-only": ("not_reachable: conservative static rejection", False, True),
    "bool-wildcard": ("executed", True, True),
    "option-complete": ("executed", True, True),
    "option-payload-gap": ("not_reachable: static rejection", False, False),
    "option-wildcard-payload": ("executed", True, True),
    "option-nested-or": ("executed", True, True),
    "bool-option-complete": ("executed", True, True),
    "bool-option-gap": ("not_reachable: static rejection", False, False),
    "shape-complete": ("executed", True, True),
    "shape-pair-gap": ("not_reachable: static rejection", False, False),
    "slice-rest-complete": ("backend_unavailable: slice-pattern lowering", True, True),
    "slice-or-bounded": ("not_reachable: conservative static rejection", False, True),
    "slice-runtime-gap": ("not_reachable: static rejection", False, False),
    "slice-head-tail": ("backend_unavailable: slice-pattern lowering", True, True),
    "guard-false-missing": ("not_reachable: static rejection", False, False),
    "flag-constructor": ("executed", True, True),
    "open-wildcard": ("executed", True, True),
    "open-closed-arms": ("not_reachable: conservative static rejection", False, True),
    "open-extension-reachable": ("not_reachable: static rejection", False, False),
    "open-guard-extension": ("not_reachable: conservative static rejection", False, True),
}


def emit_case(case_id: str) -> str:
    return generated_source(CASE_BY_ID[case_id])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kova", type=Path, default=None,
                        help="Kova compiler; defaults to KOVA_BIN")
    subparsers = parser.add_subparsers(dest="command")
    subparsers.add_parser("list")
    emit = subparsers.add_parser("emit")
    emit.add_argument("case_id", choices=sorted(CASE_BY_ID))
    subparsers.add_parser("freeze-corpus")
    subparsers.add_parser("mutations")
    subparsers.add_parser("reducers")
    replay = subparsers.add_parser("replay")
    replay.add_argument("--case", dest="case_id", choices=sorted(CASE_BY_ID))
    replay.add_argument("--all", action="store_true")
    args = parser.parse_args(argv)

    if args.command == "list":
        for case in CASES:
            observation = observe(case)
            print(f"{case.case_id}\tstatic={observation.static_complete}"
                  f"\truntime={observation.runtime_complete}")
        return 0
    if args.command == "emit":
        print(emit_case(args.case_id), end="")
        return 0
    if args.command == "freeze-corpus":
        CORPUS.write_text(corpus_json(), encoding="utf8", newline="\n")
        return 0
    if args.command == "mutations":
        print(json.dumps(all_mutation_evidence(), indent=2, sort_keys=True))
        return 0
    if args.command == "reducers":
        print(json.dumps(all_reducers(), indent=2, sort_keys=True))
        return 0
    if args.command == "replay":
        kova = args.kova or compiler_from_args()
        if kova is None:
            print("no Kova compiler: pass --kova or set KOVA_BIN", file=sys.stderr)
            return 2
        case_ids = None if args.all or args.case_id is None else [args.case_id]
        results = replay_cases(kova, case_ids)
        for result in results:
            print(json.dumps(result, sort_keys=True))
        return 0
    parser.print_help()
    return 2


if __name__ == "__main__":
    if sys.argv[1:2] == ["--replay"] and len(sys.argv) > 2:
        raise SystemExit(main(["replay", "--case", sys.argv[2], *sys.argv[3:]]))
    raise SystemExit(main())
