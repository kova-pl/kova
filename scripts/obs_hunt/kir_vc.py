"""Lower a conservative subset of keel.analysis.v1 KIR to RFC-0012 program VCs.

The producer exports KIR atoms and function/call spans. For inline operations,
we recover the exact spelling inside the compiler's function span by matching
source occurrences to the corresponding KIR occurrence paths.

Contract comments immediately above a function use ``// @requires``,
``// @ensures`` and ``// @invariant`` followed by a Boolean expression.
Expressions can read bindings, compare scalars and use ``live(x)``,
``is_some(x)`` or ``is_ok(x)``. Ensures sees the return value as ``result``
and bindings after cleanup. An invariant applies to a single scalar loop.

Ownership models local responsibility for `@unique` values and handles with
a compiler-visible Boolean `live` field. Cleanup covers lexical KIR DEFER on
normal and error exits. Other aliasing and cleanup mechanisms require evidence.
"""

import ast
from dataclasses import dataclass, replace
from functools import reduce
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory


DEFAULT_KEELC = "/Users/jihuayu/code/keel/build/keelc"
ANALYSIS_SCHEMA = "keel.analysis.v1"
RFC12_BOUNDS_MODULE = "keel_prelude.Rfc12Bounds"


def _digest(data):
    return sha256(data).hexdigest()


_FUNCTION_LOCATION_KEYS = frozenset(
    {
        "file",
        "span",
        "while_spans",
        "unsafe_spans",
        "extern_spans",
    }
)


def _strip_function_locations(value):
    if isinstance(value, dict):
        return {
            key: _strip_function_locations(child)
            for key, child in value.items()
            if key not in _FUNCTION_LOCATION_KEYS
        }
    if isinstance(value, list):
        return [_strip_function_locations(item) for item in value]
    return value


def function_input_digest(source, function, report=None):
    """Hash one function's source and location-independent analysis facts."""

    if isinstance(source, str):
        source = source.encode("utf-8")
    span = function.get("span") or {}
    start = span.get("offset")
    end = span.get("end_offset")
    if (
        type(start) is int
        and type(end) is int
        and 0 <= start <= end <= len(source)
    ):
        function_source = source[start:end]
    else:
        function_source = b""
    semantic = {
        key: value
        for key, value in function.items()
        if key not in {"file", "span"}
    }
    payload = {
        "domain": "keel-rfc12-function-input-v1",
        "function": _strip_function_locations(semantic),
        "source_sha256": _digest(function_source),
    }
    if report is not None:
        payload["global"] = _strip_function_locations(
            {
                key: value
                for key, value in report.items()
                if key not in {"sources", "functions"}
            }
        )
    return _digest(
        json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode()
    )


def invoke_compiler(source, keelc=None):
    """Return the actual analysis export produced by keelc check."""
    compiler = keelc or os.environ.get("KEELC", DEFAULT_KEELC)
    with TemporaryDirectory(prefix="rfc12-analysis-") as directory:
        output = Path(directory) / "analysis.json"
        process = subprocess.run(
            [compiler, "check", str(Path(source).resolve()), f"--emit-analysis={output}"],
            capture_output=True, text=True, timeout=60,
        )
        if process.returncode:
            raise RuntimeError(f"keelc check exited {process.returncode}: "
                               f"{process.stdout}{process.stderr}")
        return read_capture(output)


def read_capture(path):
    """Read the versioned, unmodified keelc analysis JSON document."""
    report = json.loads(Path(path).read_bytes())
    _check_schema(report)
    return report


def _check_schema(report):
    if not isinstance(report, dict) or report.get("schema") != ANALYSIS_SCHEMA:
        raise ValueError(f"expected analysis schema {ANALYSIS_SCHEMA}")


def compare_analysis(live, captured):
    """Compare compiler evidence independently of file path or JSON formatting."""
    _check_schema(live)
    _check_schema(captured)
    fields = sorted(key for key in live.keys() | captured.keys()
                    if key not in live or key not in captured or live[key] != captured[key])
    if fields:
        raise ValueError(f"live compiler analysis differs in: {', '.join(fields)}")


def integer(number):
    return ["int", str(number)]


def var(name):
    return ["v", name]


def boolean(value):
    return ["bool", value]


def in_bounds(index, length):
    return ["and", ["le", integer(0), index], ["lt", index, length]]


def in_slice(lo, hi, length):
    return ["and", ["le", integer(0), lo], ["and", ["le", lo, hi], ["le", hi, length]]]


def _range(expr, lo, hi):
    return ["and", ["le", integer(lo), expr], ["le", expr, integer(hi)]]


def _any(expressions):
    return reduce(lambda lhs, rhs: ["or", lhs, rhs], expressions, boolean(False))


_INTEGER = r"[iu](?:8|16|32|64|size)"


def _int_limits(type_ref, pointer_bytes):
    if type_ref in ("isize", "usize"):
        if pointer_bytes not in (4, 8):
            raise MissingFact("analysis.pointer_bytes")
        bits = pointer_bytes * 8
    else:
        match = re.fullmatch(r"[iu](8|16|32|64)", type_ref or "")
        if not match:
            raise MissingFact("kir.type_ref.integer_width_and_signedness")
        bits = int(match[1])
    maximum_plus_one = 1 << (bits - (type_ref[0] == "i"))
    return (-maximum_plus_one if type_ref[0] == "i" else 0, maximum_plus_one - 1)


@dataclass(frozen=True)
class Value:
    type_ref: str | None
    expr: list | None = None
    cases: dict | None = None
    missing_variant_field: str | None = None
    resource: "Resource | None" = None


@dataclass(frozen=True)
class Variant:
    predicate: list
    spelling: str
    payload: Value | None = None


@dataclass(frozen=True)
class Resource:
    identity: str
    live: list
    unique: bool


@dataclass
class Lowering:
    vcs: list
    diagnostics: list


class MissingFact(Exception):
    def __init__(self, field, obligation=None):
        super().__init__(field)
        self.field = field
        self.obligation = obligation


class _UnmodeledPath(Exception):
    """Stop lowering after reporting an unsupported operation on the path."""


def _type_ref(atom):
    """Normalize the nested single KIR atom used for parenthesized unions."""
    if isinstance(atom, list) and len(atom) == 1 and isinstance(atom[0], str):
        return f"({atom[0]})"
    return atom


def _result_types(type_ref):
    if re.fullmatch(r"res:[^:]+:[^:]+", type_ref or ""):
        _, ok, err = type_ref.split(":")
        return ok, err
    if re.fullmatch(r"\(errunion:[^:]+:[^:]+\)", type_ref or ""):
        _, ok, members = type_ref[1:-1].split(":")
        return ok, f"(errunion:{members})"
    return None


def _flat_if(rest):
    """Split at the matching KIR ELSE/ENDIF, retaining original offsets."""
    depth = 0
    else_index = None
    for i, statement in enumerate(rest):
        match statement:
            case ["IF", _]:
                depth += 1
            case ["ENDIF"]:
                if depth == 0:
                    end_yes = i if else_index is None else else_index
                    start_no = i if else_index is None else else_index + 1
                    return rest[:end_yes], rest[start_no:i], start_no, i + 1
                depth -= 1
            case ["ELSE"] if depth == 0:
                else_index = i
    raise MissingFact("kir.if.ENDIF")


def _terms(node, path=()):
    if isinstance(node, list):
        yield node, path
        for i, child in enumerate(node):
            yield from _terms(child, (*path, i))


_ANNOTATION = re.compile(rb"\s*//\s*@(requires|ensures|invariant)\s+(\S.*?)\s*$")
_CONTRACT_KEYWORD = re.compile(rb"\s*//\s*@(requires|ensures|invariant)\b")
_CONTRACT_COMPARE = {ast.Eq: "==", ast.NotEq: "!=", ast.Lt: "<", ast.LtE: "<=",
                     ast.Gt: ">", ast.GtE: ">="}


def _contracts(source, function, kind):
    span = function.get("span")
    if span is None:
        return []
    lines = source[:span["offset"]].split(b"\n")
    rows = []
    # Read only the contiguous annotation block immediately above the signature.
    for index in range(len(lines) - 2, -1, -1):
        match = _ANNOTATION.fullmatch(lines[index])
        if match is None:
            if _CONTRACT_KEYWORD.match(lines[index]):
                raise MissingFact("source.contract.expression", f"contract.{kind}")
            break
        if match[1].decode() == kind:
            rows.append((f"{span['file']}:{index + 1}", match[2].decode()))
    return list(reversed(rows))


def _contract_value(expr, env):
    match expr:
        case ast.Name(id=name) if name in env:
            return env[name]
        case ast.Constant(value=value) if type(value) is bool:
            return Value("bool", boolean(value))
        case ast.Constant(value=value) if type(value) is int:
            return Value("i64", integer(value))
        case ast.UnaryOp(op=ast.USub(), operand=ast.Constant(value=value)) if type(value) is int:
            return Value("i64", integer(-value))
        case ast.UnaryOp(op=ast.Not(), operand=operand):
            return Value("bool", ["not", _contract_bool(_contract_value(operand, env))])
        case ast.BoolOp(op=op, values=terms):
            terms = [_contract_bool(_contract_value(term, env)) for term in terms]
            operator = "and" if isinstance(op, ast.And) else "or"
            return Value("bool", reduce(lambda a, b: [operator, a, b], terms))
        case ast.Compare(left=lhs, ops=[op], comparators=[rhs]) if type(op) in _CONTRACT_COMPARE:
            left, right = (_contract_value(term, env) for term in (lhs, rhs))
            operator, reverse = _COMPARE[_CONTRACT_COMPARE[type(op)]]
            a, b = (right, left) if reverse else (left, right)
            ints = all(re.fullmatch(_INTEGER, val.type_ref or "") for val in (a, b))
            if a.expr is None or b.expr is None or not (ints or a.type_ref == b.type_ref == "bool" and operator == "eq"):
                raise MissingFact("source.contract.comparison_type")
            out = [operator, a.expr, b.expr]
            return Value("bool", ["not", out] if isinstance(op, ast.NotEq) else out)
        case ast.Call(func=ast.Name(id="live"), args=[ast.Name(id=name)], keywords=[]):
            if name not in env or env[name].resource is None:
                raise MissingFact("kir.ownership.live_binding")
            return Value("bool", env[name].resource.live)
        case ast.Call(func=ast.Name(id="is_ok" | "is_some" as test), args=[arg], keywords=[]):
            value = _contract_value(arg, env)
            key = test.removeprefix("is_")
            if value.cases is None or key not in value.cases:
                raise MissingFact("kir.contract.variant.discriminant")
            return Value("bool", value.cases[key].predicate)
        case _:
            raise MissingFact("source.contract.expression")


def _contract_bool(value):
    if value.type_ref != "bool" or value.expr is None:
        raise MissingFact("source.contract.boolean_expression")
    return value.expr


def _contract_expr(text, env):
    try:
        parsed = ast.parse(text, mode="eval")
    except SyntaxError as exc:
        raise MissingFact("source.contract.expression") from exc
    return _contract_bool(_contract_value(parsed.body, env))


_COMPARE = {
    "<": ("lt", False), "<=": ("le", False), ">": ("lt", True), ">=": ("le", True),
    "==": ("eq", False), "!=": ("eq", False), "&&": ("and", False), "||": ("or", False),
}
# Layout and trap conventions of the KIR 2 slice opcodes in llvm_backend.cpp
# and llvm_templates.inc. Only the recognized slice opcodes select this profile.
_BOUNDS = {"SLICE_BYTE": "index.bounds", "SLICE_RANGE": "slice.bounds"}
_INTOPS = {
    "checked_add": ("checked", "add"), "checked_sub": ("checked", "sub"),
    "wrapping_add": ("wrapping", "add"), "wrapping_sub": ("wrapping", "sub"),
}
_SOURCE_TRIVIA = re.compile(rb'//[^\n]*|/\*.*?\*/|"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'', re.S)


def _mask_source(data):
    """Keep byte offsets while excluding comments and quoted contents."""
    return _SOURCE_TRIVIA.sub(lambda match: re.sub(rb"[^\n]", b" ", match[0]), data)


def _span(source, file, start, end):
    return {
        "file": file["path"], "source_id": file["id"], "offset": start, "end_offset": end,
        "line": source.count(b"\n", 0, start) + 1, "col": start - source.rfind(b"\n", 0, start),
        "end_line": source.count(b"\n", 0, end) + 1, "end_col": end - source.rfind(b"\n", 0, end),
    }


def _atom_pattern(term):
    match term:
        case ["var", str(name)] if re.fullmatch(r"[A-Za-z_]\w*", name):
            return rb"\b" + re.escape(name.encode()) + rb"\b"
        case ["scalar", _, str(number)] if re.fullmatch(r"-?[0-9]+", number):
            return rb"(?<!\w)" + re.escape(number.encode()) + rb"(?!\w)"
        case _:
            raise MissingFact("kir.operation.span")


def _grouped_atom_pattern(term):
    return rb"(?:\(\s*)*" + _atom_pattern(term) + rb"(?:\s*\))*"


def _premise(basis, ref, expr):
    return {"basis": basis, "ref": ref, "expr": expr}


class _Function:
    def __init__(self, function, report, source, file, build_id, output):
        self.function = function
        self.report = report
        self.source = source
        self.file = file
        self.build_id = build_id
        self.output = output
        self.input_digest = function_input_digest(source, function, report)
        self.symbols = {}
        self.semantics = []
        self.preconditions = []

    def symbol(self, name, sort):
        if name in self.symbols:
            raise MissingFact("kir.symbol.identity")
        self.symbols[name] = sort
        return var(name)

    def input_value(self, name, type_ref):
        if type_ref == "bool":
            return Value(type_ref, self.symbol(name, "Bool"))
        if (type_ref or "").startswith(("slice:", "slice_mut:")):
            length = self.symbol(f"{name}_len", "Int")
            self.semantics.append(_premise("semantics", f"kir:SLICE_LEN:{name}",
                                           _range(length, 0, 2**63 - 1)))
            return Value(type_ref, length)
        if re.fullmatch(_INTEGER, type_ref or ""):
            expr = self.symbol(name, "Int")
            lo, hi = _int_limits(type_ref, self.report.get("pointer_bytes"))
            self.semantics.append(_premise("semantics", f"kir:param:{name}:{type_ref}",
                                           _range(expr, lo, hi)))
            return Value(type_ref, expr)
        if (type_ref or "").startswith("opt:"):
            tag = self.symbol(f"{name}_some", "Bool")
            payload = self.input_value(f"{name}_payload", type_ref.removeprefix("opt:"))
            return Value(type_ref, cases={
                "some": Variant(tag, "Some", payload), "none": Variant(["not", tag], "None"),
            })
        result = _result_types(type_ref)
        if result:
            ok, err = result
            tag = self.symbol(f"{name}_ok", "Bool")
            return Value(type_ref, cases={
                "ok": Variant(tag, "Ok", self.input_value(f"{name}_payload", ok)),
                "err": Variant(["not", tag], "Err", self.input_value(f"{name}_error", err)),
            })
        if (type_ref or "").startswith("(errunion:"):
            return self.union_value(name, type_ref)
        profile = self.resource_profile(type_ref)
        if profile == "unique":
            # Ownership of a unique by-value parameter requires an explicit
            # move receiver/parameter (or the compiler's consuming destroy).
            if self.is_owned_parameter(name):
                return Value(type_ref, resource=Resource(f"param:{name}", boolean(True), True))
        if profile == "live_field":
            return Value(type_ref, resource=Resource(f"param:{name}", self.symbol(f"{name}_live", "Bool"), False))
        return Value(type_ref)

    def resource_profile(self, type_ref):
        for struct in self.report.get("structs", []):
            if struct.get("type_ref") != type_ref:
                continue
            if any(a.get("name") == "unique" for a in struct.get("annotations", [])):
                return "unique"
            if [(f.get("name"), f.get("type_ref")) for f in struct.get("fields", [])] == [("live", "bool")]:
                close = f"$method.{struct['link_name']}.close"
                if any(f.get("link_name") == close for f in self.report["functions"]):
                    return "live_field"
        return None

    def is_owned_parameter(self, name):
        span = self.function.get("span")
        if span is None:
            raise MissingFact("analysis.functions.span", "ownership.parameter")
        header = _mask_source(self.source[span["offset"]:span["end_offset"]]).split(b"{", 1)[0]
        return re.search(rb"\bmove\s+" + re.escape(name.encode()) + rb"\b", header) is not None

    def union_value(self, name, type_ref):
        members = type_ref.removeprefix("(errunion:").removesuffix(")").split(",")
        member_id = self.symbol(f"{name}_member", "Int")
        cases = {}
        for index, member in enumerate(members):
            records = [e for e in self.report.get("enums", []) if e.get("link_name") == member]
            if len(records) != 1 or not records[0].get("variants"):
                return Value(type_ref, missing_variant_field="analysis.enums.variants")
            enum_id = self.symbol(f"{name}_tag_{index}", "Int")
            for variant in records[0]["variants"]:
                tag = variant.get("tag")
                types = variant.get("payload_type_refs")
                if type(tag) is not int:
                    return Value(type_ref, missing_variant_field="analysis.enums.variants.tag")
                if not isinstance(types, list):
                    return Value(type_ref, missing_variant_field="analysis.enums.variants.payload_type_refs")
                case = ("errunion", str(index), member, str(tag))
                predicate = ["and", ["eq", member_id, integer(index)], ["eq", enum_id, integer(tag)]]
                payload = self.input_value(f"{name}_{index}_{tag}_payload", types[0]) if len(types) == 1 else None
                cases[case] = Variant(predicate, "." + variant["name"], payload)
        self.semantics.append(_premise("semantics", f"kir:errunion:{type_ref}",
                                       _any(v.predicate for v in cases.values())))
        return Value(type_ref, cases=cases)

    def operation_id(self, path):
        return f"{self.function['qualified_name']}:{'.'.join(map(str, path))}"

    def origin(self, path, span):
        return {
            "build_id": self.build_id,
            "input_digest": self.input_digest,
            "file_digest": self.file["content_sha256"],
            "operation_ids": [self.operation_id(path)],
            "source": span,
        }

    def find_span(self, pattern, *, term=None, path=None):
        span = self.function.get("span")
        if not span or span["source_id"] != self.file["id"]:
            raise MissingFact("analysis.functions.span")
        first, last = span["offset"], span["end_offset"]
        hits = list(re.finditer(pattern, _mask_source(self.source[first:last])))
        if term is None:
            if path is not None or len(hits) != 1:
                raise MissingFact("kir.operation.span")
            hit = hits[0]
        else:
            if path is None:
                raise MissingFact("kir.operation.span")
            occurrences = [at for node, at in _terms(self.function.get("kir_body")) if node == term]
            if len(hits) != len(occurrences) or path not in occurrences:
                raise MissingFact("kir.operation.span")
            hit = hits[occurrences.index(path)]
        return _span(self.source, self.file, first + hit.start(), first + hit.end())

    def source_for_term(self, term, path):
        body = self.function.get("kir_body")
        occurrences = [at for node, at in _terms(body) if node == term]
        calls = [c["span"] for c in self.function.get("calls", [])
                 if c.get("term") == term and c.get("dispatch") == "direct" and c.get("span")]
        if len(calls) != len(occurrences) or path not in occurrences:
            raise MissingFact("analysis.functions.calls.term/span")
        span = sorted(calls, key=lambda item: item["offset"])[occurrences.index(path)]
        if span["source_id"] != self.file["id"]:
            raise MissingFact("analysis.functions.calls.span.source_id")
        return span

    def return_span(self, path):
        span = self.function.get("span")
        if not span or span["source_id"] != self.file["id"]:
            raise MissingFact("analysis.functions.span")
        first, last = span["offset"], span["end_offset"]
        occurrences = [
            at for node, at in _terms(self.function.get("kir_body"))
            if isinstance(node, list) and node and node[0] in ("RET", "ret")
        ]
        hits = list(re.finditer(rb"\breturn\b", _mask_source(self.source[first:last])))
        if len(hits) != len(occurrences) or path not in occurrences:
            raise MissingFact("kir.operation.span")
        hit = hits[occurrences.index(path)]
        return _span(self.source, self.file, first + hit.start(), first + hit.end())

    def emit(self, kind, path, branches, goal, span, *, semantics=(), contracts=(), contract_ref=None):
        origin = self.origin(path, span)
        if contract_ref is not None:
            origin["contract_ref"] = contract_ref
        vc_id = f"{self.operation_id(path)}:{kind}"
        if branches:
            path_id = _digest(json.dumps(branches, sort_keys=True).encode())[:16]
            vc_id += f":{path_id}"
        premises = [*self.semantics, *semantics, *self.preconditions, *branches, *contracts]
        self.output.vcs.append({
            "version": 1, "id": vc_id, "scope": "program", "profile": "QF_LIA",
            "origin": origin, "symbols": dict(self.symbols),
            "premises": [{"id": f"p{i}", **p} for i, p in enumerate(premises)],
            "goal": goal, "bound": None,
        })

    def unsupported(self, failure, path, obligation):
        # The containing span remains useful when the producer lost the operation span.
        origin = self.origin(path, self.function.get("span"))
        kind = failure.obligation or obligation
        self.output.diagnostics.append({
            "version": 1, "vc_id": f"{self.operation_id(path)}:{kind}", "scope": "program",
            "status": "unsupported",
            "reason": f"{kind} requires {failure.field}",
            "evidence": {"origin": origin, "missing_field": failure.field, "obligation": kind},
        })

    def assume_bounds(self, branches, path, kind, check):
        """Add a successful bounds check to the caller's normal continuation."""
        branches.append(_premise("path", f"{self.operation_id(path)}:{kind}:normal", check))

    def bounds(self, term, env, branches, path):
        op = term[0]
        kind = _BOUNDS[op]
        try:
            fields = ("base", "index") if op == "SLICE_BYTE" else ("base", "lo", "hi")
            if len(term) <= len(fields):
                raise MissingFact(f"kir.{op}.{fields[len(term) - 1]}")
            if len(term) != len(fields) + 1:
                raise MissingFact(f"kir.{op}.arity")
            _, base_term, *indices = term
            base = self.value(base_term, env, branches, (*path, 1))
            if not (base.type_ref or "").startswith(("slice:", "slice_mut:")) or base.expr is None:
                raise MissingFact("kir.slice.length_and_endpoint_convention")
            operands = [self.value(index, env, branches, (*path, n))
                        for n, index in enumerate(indices, 2)]
            if any(operand.type_ref != "i64" or operand.expr is None for operand in operands):
                raise MissingFact("kir.slice.index.type_ref.i64")
            pattern = (_grouped_atom_pattern(base_term) + rb"\s*\[\s*" +
                       rb"\s*\.\.\s*".join(map(_grouped_atom_pattern, indices)) + rb"\s*\]")
            span = self.find_span(pattern, term=term, path=path)
            if op == "SLICE_BYTE":
                index, = operands
                check = in_bounds(index.expr, base.expr)
                self.emit(kind, path, branches, check, span)
                self.assume_bounds(branches, path, kind, check)
                return Value(base.type_ref.split(":", 1)[1])
            lo, hi = operands
            check = in_slice(lo.expr, hi.expr, base.expr)
            self.emit(kind, path, branches, check, span)
            self.assume_bounds(branches, path, kind, check)
            return Value(base.type_ref, ["sub", hi.expr, lo.expr])
        except MissingFact as failure:
            self.unsupported(failure, path, kind)
            raise _UnmodeledPath from failure

    def intop(self, term, env, branches, path):
        kind = "arithmetic.operation"
        try:
            if len(term) != 4 or not isinstance(term[1], str) or term[1] not in _INTOPS:
                raise MissingFact("kir.intop.overflow_mode_and_operator")
            _, spelling, lhs, rhs = term
            mode, op = _INTOPS[spelling]
            kind = f"arithmetic.{spelling}"
            left = self.value(lhs, env, branches, (*path, 2))
            right = self.value(rhs, env, branches, (*path, 3))
            lo, hi = _int_limits(left.type_ref, self.report.get("pointer_bytes"))
            if right.type_ref != left.type_ref or left.expr is None or right.expr is None:
                raise MissingFact("kir.intop.operand_type_ref")
            span = self.find_span(_atom_pattern(lhs) + rb"\s*\.\s*" + spelling.encode() +
                                  rb"\s*\(\s*" + _atom_pattern(rhs) + rb"\s*\)")
            raw = [op, left.expr, right.expr]
            if mode == "checked":
                fits = _range(raw, lo, hi)
                self.emit(kind, path, branches, fits, span)
                return Value(f"opt:{left.type_ref}", cases={
                    "some": Variant(fits, "Some", Value(left.type_ref, raw)),
                    "none": Variant(["not", fits], "None"),
                })

            # With two width-bounded operands, add/sub needs at most one
            # correction by 2**width. Model the machine result by congruence
            # and representability, then check its exact normalization.
            modulus = integer(hi - lo + 1)
            below = ["add", raw, modulus]
            above = ["sub", raw, modulus]
            exact = ["ite", ["lt", raw, integer(lo)], below,
                     ["ite", ["lt", integer(hi), raw], above, raw]]
            suffix = "_".join(map(str, path))
            if branches:
                suffix += "_" + _digest(json.dumps(branches, sort_keys=True).encode())[:16]
            machine = self.symbol(f"wrap_{suffix}", "Int")
            relation = ["and", _range(machine, lo, hi),
                        ["or", ["eq", machine, raw],
                         ["or", ["eq", machine, below], ["eq", machine, above]]]]
            premise = _premise("semantics", f"kir:intop:{spelling}:{suffix}", relation)
            self.emit(kind, path, branches, ["eq", machine, exact], span, semantics=[premise])
            return Value(left.type_ref, exact)
        except MissingFact as failure:
            self.unsupported(failure, path, kind)
            raise _UnmodeledPath from failure

    def match_variant(self, target, pattern, kind):
        parts = pattern.split(":") if isinstance(pattern, str) else []
        match parts:
            case ["none"]:
                if target.cases is not None and "none" in target.cases:
                    return target.cases["none"], "_"
                raise MissingFact("kir.match_expr.scrutinee.discriminant", kind)
            case ["some" | "ok" | "err" as key, binding, *types] if types:
                pass
            case ["errunion", member_id, member, tag, binding, *types] if types:
                key = ("errunion", member_id, member, tag)
            case _:
                raise MissingFact("kir.match_expr.arm.discriminant", kind)
        if target.cases is None:
            raise MissingFact(target.missing_variant_field or "kir.match_expr.scrutinee.discriminant", kind)
        if key not in target.cases:
            raise MissingFact("kir.match_expr.arm.discriminant", kind)
        case = target.cases[key]
        if case.payload is None or case.payload.type_ref != ":".join(types):
            raise MissingFact("kir.match_expr.arm.payload_type_ref", kind)
        return case, binding

    def projection(self, subject, pattern, payload, env, branches, path, binding):
        kind = "variant.payload"
        try:
            target = self.value(subject, env, branches, (*path, 2))
            variant, pattern_binding = self.match_variant(target, pattern, kind)
            if payload != ["var", pattern_binding] or not binding:
                raise MissingFact("kir.match_expr.arm.payload_binding")
            span = self.find_span(re.escape(variant.spelling.encode()) + rb"\s*\(\s*" +
                                  re.escape(binding.encode()) + rb"\s*\)")
            self.emit(kind, path, branches, variant.predicate, span)
            return variant.payload
        except MissingFact as failure:
            self.unsupported(failure, path, kind)
            raise _UnmodeledPath from failure

    def wrap(self, constructor, ty, payload):
        ty = _type_ref(ty)
        if (ty or "").startswith("opt:"):
            types = {"some": ty.removeprefix("opt:"), "none": None}
        else:
            result = _result_types(ty)
            if result is None:
                raise MissingFact("kir.wrap.type_ref", "variant.constructor")
            types = dict(zip(("ok", "err"), result))
        if constructor not in types:
            raise MissingFact("kir.wrap.discriminant", "variant.constructor")
        if payload is not None and payload.type_ref != types[constructor]:
            raise MissingFact("kir.wrap.payload.type_ref", "variant.constructor")
        return Value(ty, cases={name: Variant(boolean(name == constructor), name.capitalize(),
                                             payload if name == constructor else Value(ty))
                                for name, ty in types.items()})

    def ptr_load(self, type_ref, address, offset, env, branches, path):
        kind = "null.dereference"
        try:
            base = self.value(address, env, branches, (*path, 2))
            if self.report.get("pointer_bytes") != 8:
                raise MissingFact("analysis.pointer_bytes (64-bit storage address)")
            if base.type_ref != "i64" or base.expr is None:
                raise MissingFact("kir.PTR_LOAD.address.type_ref.i64")
            if self.value(offset, env, branches, (*path, 3)).expr != integer(0):
                raise MissingFact("kir.PTR_LOAD.zero_index")
            pattern = (rb"\b(?:keel_typed_ptr_load|ptr_load)\s*\[\s*" + re.escape(type_ref.encode()) +
                       rb"\s*\]\s*\(\s*" + _atom_pattern(address) +
                       rb"\s*,\s*" + _atom_pattern(offset) + rb"\s*\)")
            self.emit(kind, path, branches, ["not", ["eq", base.expr, integer(0)]],
                      self.find_span(pattern))
            return Value(type_ref)
        except MissingFact as failure:
            self.unsupported(failure, path, kind)
            raise _UnmodeledPath from failure

    def expression_branch(self, term, env, branches, path):
        if term[:1] != ["block"]:
            return self.value(term, env, branches, path)
        env = dict(env)
        for i, statement in enumerate(term[1:], 1):
            match statement:
                case ["let", name, ty, expr]:
                    env[name] = self.local(name, ty, expr, env, branches, (*path, i, 3))
                case ["tail", expr] if i == len(term) - 1:
                    return self.value(expr, env, branches, (*path, i, 1))
                case _:
                    raise MissingFact("kir.block.expression_control_flow")
        raise MissingFact("kir.block.tail")

    def select(self, predicate, yes, no):
        if yes.type_ref != no.type_ref or yes.expr is None or no.expr is None:
            raise MissingFact("kir.branch.result_type_and_value")
        return Value(yes.type_ref, ["ite", predicate, yes.expr, no.expr])

    def value(self, term, env, branches, path, binding=None):
        match term:
            case ["var", name] if name in env:
                return env[name]
            case ["scalar", type_ref, number]:
                lo, hi = _int_limits(type_ref, self.report.get("pointer_bytes"))
                if not re.fullmatch(r"-?[0-9]+", number) or not lo <= int(number) <= hi:
                    raise MissingFact("kir.scalar.literal")
                return Value(type_ref, integer(int(number)))
            case ["bool", "0" | "1" as bit]:
                return Value("bool", boolean(bit == "1"))
            case ["SLICE_LEN", base_term]:
                base = self.value(base_term, env, branches, (*path, 1))
                if not (base.type_ref or "").startswith(("slice:", "slice_mut:")) or base.expr is None:
                    raise MissingFact("kir.slice.length")
                return Value("i64", base.expr)
            case [str(op), *_] if op in _BOUNDS:
                return self.bounds(term, env, branches, path)
            case ["SLICE_SUB", *_]:
                raise MissingFact("kir.slice.endpoint_convention", "slice.bounds")
            case ["intop", *_]:
                return self.intop(term, env, branches, path)
            case ["wrap", "none", ty]:
                return self.wrap("none", ty, None)
            case ["wrap", constructor, ty, payload]:
                return self.wrap(constructor, ty, self.value(payload, env, branches, (*path, 3)))
            case ["wrap", *_]:
                raise MissingFact("kir.wrap.discriminant_and_payload", "variant.constructor")
            case ["PTR_LOAD", str(ty), address, offset]:
                return self.ptr_load(ty, address, offset, env, branches, path)
            case ["match_expr", "bool", subject, ["arm", pattern, ["bool", "0" | "1" as bit]], ["default", ["bool", fallback]]] if fallback in ("0", "1") and fallback != bit:
                target = self.value(subject, env, branches, (*path, 2))
                case, _ = self.match_variant(target, pattern, "variant.payload")
                return Value("bool", case.predicate if bit == "1" else ["not", case.predicate])
            case ["match_expr", _, subject, ["arm", pattern, payload], ["default", ["call", str(trap)]]] if trap.startswith("$pattern.unreachable."):
                return self.projection(subject, pattern, payload, env, branches, path, binding)
            case ["catch", subject, name, err_type, block]:
                target = self.value(subject, env, branches, (*path, 1))
                if target.cases is None or not {"ok", "err"} <= target.cases.keys():
                    raise MissingFact("kir.catch.scrutinee.discriminant", "variant.catch")
                ok, err = (target.cases[case] for case in ("ok", "err"))
                if err.predicate == boolean(False):
                    return ok.payload
                if err.payload is None or err.payload.type_ref != _type_ref(err_type):
                    raise MissingFact("kir.catch.error_binding.type_ref", "variant.catch")
                refined = self.branch(branches, (*path, 1), ok.predicate, False)
                recovered = self.expression_branch(block, {**env, name: err.payload}, refined, (*path, 4))
                if ok.predicate == boolean(False):
                    return recovered
                return self.select(ok.predicate, ok.payload, recovered)
            case ["ifexpr", _, condition, yes, no]:
                predicate = self.as_bool(self.value(condition, env, branches, (*path, 2)))
                positive = self.branch(branches, (*path, 2), predicate, True)
                negative = self.branch(branches, (*path, 2), predicate, False)
                return self.select(predicate, self.expression_branch(yes, env, positive, (*path, 3)),
                                   self.expression_branch(no, env, negative, (*path, 4)))
            case ["with_expr", _, "none", block]:
                return self.expression_branch(block, env, branches, (*path, 3))
            case ["bin", op, lhs, rhs] if op in _COMPARE:
                left = self.value(lhs, env, branches, (*path, 2))
                # KIR short-circuits these operators.
                right_branches = branches
                if op in ("&&", "||"):
                    predicate = self.as_bool(left)
                    right_branches = self.branch(branches, (*path, 2), predicate, op == "&&")
                right = self.value(rhs, env, right_branches, (*path, 3))
                if left.expr is None or right.expr is None or left.type_ref != right.type_ref:
                    raise MissingFact("kir.comparison.operand_type_and_value")
                operator, reverse = _COMPARE[op]
                if operator in ("lt", "le"):
                    _int_limits(left.type_ref, self.report.get("pointer_bytes"))
                elif operator in ("and", "or"):
                    self.as_bool(right)
                elif left.type_ref != "bool":
                    _int_limits(left.type_ref, self.report.get("pointer_bytes"))
                a, b = (right.expr, left.expr) if reverse else (left.expr, right.expr)
                expr = [operator, a, b]
                return Value("bool", ["not", expr] if op == "!=" else expr)
            case _:
                raise MissingFact("kir.expression.semantics")

    @staticmethod
    def as_bool(value):
        if value.type_ref != "bool" or value.expr is None:
            raise MissingFact("kir.branch.condition")
        return value.expr

    def branch(self, branches, path, expr, positive):
        ref = self.operation_id(path) + (":true" if positive else ":false")
        return [*branches, _premise("path", ref, expr if positive else ["not", expr])]

    def local(self, name, ty, term, env, branches, path):
        value = self.value(term, env, branches, path, binding=name)
        if value.type_ref != _type_ref(ty):
            raise MissingFact("kir.local.type_ref")
        return value

    def resource_creation(self, name, fields, env, branches, path):
        type_ref = f"struct:{name}"
        profile = self.resource_profile(type_ref)
        if profile is None:
            raise MissingFact("analysis.structs.annotations.unique_or_live_field", "ownership.create")
        values = {}
        for i in range(0, len(fields), 2):
            values[fields[i].removesuffix("=")] = self.value(fields[i + 1], env, branches, (*path, i + 3))
        if profile == "unique":
            live = boolean(True)
        elif "live" in values:
            live = self.as_bool(values["live"])
        else:
            raise MissingFact("kir.struct.live.initializer", "ownership.create")
        return Value(type_ref, resource=Resource(self.operation_id(path), live, profile == "unique"))

    def bind_local(self, name, ty, term, env, branches, path):
        if name in env:
            raise MissingFact("kir.local.shadowing_identity")
        match term:
            case ["struct", nominal, *fields] if len(fields) % 2 == 0:
                value = self.resource_creation(nominal, fields, env, branches, path)
            case _:
                value = self.local(name, ty, term, env, branches, path)
        if value.type_ref != _type_ref(ty):
            raise MissingFact("kir.local.type_ref")
        if value.resource is not None and term[:1] == ["var"]:
            if not value.resource.unique:
                raise MissingFact("kir.ownership.alias_identity", "ownership.alias")
            old = term[1]
            binding = rb"\b" + re.escape(name.encode()) + rb"\s*(?::[^=\n]+)?=\s*"
            spell = rb"\bmove\s+" + _atom_pattern(term)
            try:
                span = self.find_span(binding + spell)
            except MissingFact as failure:
                raise MissingFact("source.move.binding_span", "ownership.move") from failure
            # The binding prefix disambiguates the spelling. Report the move itself.
            start = span["offset"]
            match = re.search(spell, _mask_source(self.source[start:span["end_offset"]]))
            span = _span(self.source, self.file, start + match.start(), span["end_offset"])
            self.emit("ownership.move", path, branches, value.resource.live, span)
            env = {**env, old: self.mark_closed(value)}
        return {**env, name: value}

    @staticmethod
    def mark_closed(value):
        return replace(value, resource=replace(value.resource, live=boolean(False)))

    def call(self, term, env, branches, path, *, deferred=False):
        _, link, *args = term
        declaring_link = link.removesuffix(".$place")
        method = link.startswith("$method.")
        callee = next((f for f in self.report["functions"] if f["link_name"] == declaring_link), None)
        if callee is None or callee.get("file") != self.file["path"]:
            field = "kir.cleanup.callback.body" if deferred or "keel_cleanup_" in link else "analysis.functions.calls.callee"
            raise MissingFact(field, "ownership.cleanup" if field.startswith("kir.cleanup") else "contract.call")
        source = self.source_for_term(term, path)
        params = callee.get("params", [])
        values = [self.value(arg, env, branches, (*path, i)) for i, arg in enumerate(args, 2)]
        if [value.type_ref for value in values] != [param.get("type_ref") for param in params]:
            raise MissingFact("analysis.functions.calls.argument_type_refs", "contract.call")
        if callee.get("effects", {}).get("may_suspend") is not False:
            raise MissingFact("kir.cleanup.cancellation_edges", "ownership.cleanup")
        bindings = {param["name"]: value for param, value in zip(params, values)}
        close = method and callee["name"] in ("close", "destroy") and len(args) == 1 and args[0][:1] == ["var"]
        kind = "ownership.cleanup.close" if deferred else "ownership.close"
        if close:
            receiver = args[0][1]
            # Analysis starts the method call's span at its name.
            before = self.source[self.function["span"]["offset"]:source["offset"]]
            prefix = re.search(rb"\b" + re.escape(receiver.encode()) + rb"\s*\.\s*$", _mask_source(before))
            if prefix is None:
                raise MissingFact("analysis.functions.calls.span.receiver", kind)
            source = _span(self.source, self.file, source["offset"] - len(prefix[0]), source["end_offset"])
        for i, (ref, contract) in enumerate(_contracts(self.source, callee, "requires")):
            self.emit(f"contract.call.requires.{i}", path, branches,
                      _contract_expr(contract, bindings), source, contract_ref=ref)
        if close:
            value, = values
            if value.resource is None:
                raise MissingFact("analysis.structs.annotations.unique_or_live_field", kind)
            if value.resource.unique:
                span = callee.get("span")
                if span is None:
                    raise MissingFact("analysis.functions.span", kind)
                signature = self.source[span["offset"]:span["end_offset"]].split(b"{", 1)[0]
                if callee["name"] == "close":
                    if not re.search(rb"\bmove\s+self\b", _mask_source(signature)):
                        raise MissingFact("kir.ownership.receiver_mode.move_self", kind)
                    body = callee.get("kir_body")
                    destroy = declaring_link.removesuffix(".close") + ".destroy"
                    if not body or body[1:] != [["EXPR", ["call", destroy, ["var", "self"]]]]:
                        raise MissingFact("kir.ownership.close.destroy_transition", kind)
            else:
                symbol = next((s for s in self.report.get("symbols", []) if s.get("link_name") == link), {})
                body = symbol.get("kir_body")
                expected = [["EXPR", ["with_expr", "void", "none", ["block",
                             ["set", ["field", ["var", "self"], "live", "0"], ["bool", "0"]]]]]]
                if not link.endswith(".$place") or not body or body[1:] != expected:
                    raise MissingFact("kir.ownership.close.place_transition", kind)
            self.emit(kind, path, branches, value.resource.live, source)
            return {**env, receiver: self.mark_closed(value)}
        if deferred or any(v.resource is not None or (v.type_ref or "").startswith("struct:") for v in values):
            raise MissingFact("kir.ownership.call.alias_and_effects",
                              "ownership.cleanup" if deferred else "ownership.call")
        if callee.get("kir_body") != [["FN", declaring_link, "void", *[
            f"{param['name']}:{param['type_ref']}" for param in params
        ]]]:
            raise MissingFact("kir.call.effect_summary", "contract.call")
        return env

    def run_defers(self, env, branches, defers):
        for term, path, receiver, identity in reversed(defers):
            resource = env[receiver].resource
            if resource is None or resource.identity != identity:
                raise MissingFact("kir.cleanup.capture_identity", "ownership.cleanup")
            env = self.call(term, env, branches, path, deferred=True)
        return env

    def try_value(self, term, env, branches, path, defers):
        kind = "variant.propagation"
        try:
            target = self.value(term, env, branches, (*path, 1))
            if target.cases is None:
                raise MissingFact("kir.try.scrutinee.discriminant")
            success, failure = ("some", "none") if "some" in target.cases else ("ok", "err")
            if not {success, failure} <= target.cases.keys():
                raise MissingFact("kir.try.scrutinee.discriminant")
            if target.type_ref != self.function.get("return_type_ref"):
                raise MissingFact("kir.try.error_widening.member_map")
            good, bad = (target.cases[case] for case in (success, failure))
            operand = _atom_pattern(term)
            span = self.find_span(rb"(?:\btry\s+" + operand + rb"|" + operand + rb"\s*\?)")
            failed = self.branch(branches, path, good.predicate, False)
            self.emit(kind, path, failed, bad.predicate, span)
            exited = self.run_defers(env, failed, defers)
            self.on_return(self.wrap(failure, target.type_ref, bad.payload), exited, failed, path, span)
            succeeded = self.branch(branches, path, good.predicate, True)
            self.emit("variant.try_payload", path, succeeded, good.predicate, span)
            return good.payload, succeeded
        except MissingFact as failure:
            self.unsupported(failure, path, kind)
            raise _UnmodeledPath from failure

    def on_return(self, value, env, branches, path, span=None):
        resources = [v.resource for v in env.values() if v.resource is not None]
        contracts = _contracts(self.source, self.function, "ensures")
        if not resources and not contracts:
            return
        if span is None:
            span = self.return_span(path)
        if value.resource is not None:
            raise MissingFact("kir.ownership.return.transfer", "ownership.exit_cleanup")
        if resources:
            closed = [["not", resource.live] for resource in resources]
            self.emit("ownership.exit_cleanup", path, branches,
                      reduce(lambda a, b: ["and", a, b], closed), span)
        for i, (ref, contract) in enumerate(contracts):
            self.emit(f"contract.return.ensures.{i}", path, branches,
                      _contract_expr(contract, {**env, "result": value}), span, contract_ref=ref)

    def loop(self, cond, body, env, branches, path):
        annotations = _contracts(self.source, self.function, "invariant")
        if not annotations:
            raise MissingFact("source.contract.invariant", "contract.loop")
        spans = self.function.get("effects", {}).get("while_spans", [])
        if len(spans) != 1 or spans[0]["source_id"] != self.file["id"]:
            raise MissingFact("analysis.functions.effects.while_spans", "contract.loop")
        source, = spans
        assigned = set()
        for stmt in body:
            match stmt:
                case ["SET", ["var", name], _] if name in env:
                    if env[name].type_ref == "bool" or re.fullmatch(_INTEGER, env[name].type_ref or ""):
                        assigned.add(name)
                    else:
                        raise MissingFact("kir.loop.assignment.scalar_type", "contract.loop.preservation")
                case _:
                    raise MissingFact("kir.loop.body.effects", "contract.loop.preservation")
        arbitrary = dict(env)
        identity = self.operation_id(path)
        for name in sorted(assigned):
            arbitrary[name] = self.input_value(f"{name}@{identity}", env[name].type_ref)

        for i, (ref, annotation) in enumerate(annotations):
            self.emit(f"contract.loop.initiation.{i}", path, branches,
                      _contract_expr(annotation, env), source, contract_ref=ref)
        guard = self.as_bool(self.value(cond, arbitrary, branches, (*path, 1)))
        body_path = self.branch(branches, (*path, 1), guard, True)
        hypotheses = [_premise("contract", ref, _contract_expr(annotation, arbitrary))
                      for ref, annotation in annotations]
        diagnostics = len(self.output.diagnostics)
        outgoing_states = list(self.walk(body, arbitrary, body_path, path[:-1], path[-1] + 1))
        if len(self.output.diagnostics) != diagnostics:
            raise _UnmodeledPath
        for outgoing, effects in outgoing_states:
            for i, (ref, annotation) in enumerate(annotations):
                self.emit(f"contract.loop.preservation.{i}", path, effects,
                          _contract_expr(annotation, outgoing), source,
                          contracts=hypotheses, contract_ref=ref)
        return arbitrary, self.branch(branches, (*path, 1), guard, False)

    def walk(self, statements, env, branches, prefix, start=0, *, defers=(), base=0):
        try:
            yield from self._walk(statements, env, branches, prefix, start, defers, base)
        except _UnmodeledPath:
            pass
        except MissingFact as failure:
            if not failure.obligation and failure.field.startswith("kir.slice."):
                bounds = [(term[0], path) for term, path in _terms(statements)
                          if term and isinstance(term[0], str) and term[0] in _BOUNDS]
                if bounds:
                    for op, (offset, *site) in bounds:
                        self.unsupported(failure, (*prefix, start + offset, *site), _BOUNDS[op])
                    return
            self.unsupported(failure, (*prefix, start), "function.control_flow")

    def _walk(self, statements, env, branches, prefix, start, defers, base):
        if not statements:
            yield self.run_defers(env, branches, defers[base:]), branches
            return
        statement, *rest = statements
        path = (*prefix, start)
        next_start = start + 1
        match statement:
            case ["RET" | "ret", term]:
                value = self.value(term, env, branches, (*path, 1))
                self.on_return(value, self.run_defers(env, branches, defers), branches, path)
                return
            case ["RET" | "ret"]:
                self.on_return(Value("void"), self.run_defers(env, branches, defers), branches, path)
                return
            case ["IF", cond]:
                yes, no, no_offset, rest_offset = _flat_if(rest)
                condition = (*path, 1)
                predicate = self.as_bool(self.value(cond, env, branches, condition))
                for take, block, offset in ((True, yes, 0), (False, no, no_offset)):
                    refined = self.branch(branches, condition, predicate, take)
                    for state, outgoing in self.walk(block, env, refined, prefix, start + 1 + offset,
                                                     defers=defers, base=len(defers)):
                        yield from self.walk(rest[rest_offset:], state, outgoing, prefix, start + 1 + rest_offset,
                                             defers=defers, base=base)
                return
            case ["EXPR", ["ifexpr", "void", cond, ["block", *yes], ["block", *no]]]:
                expr = self.as_bool(self.value(cond, env, branches, (*path, 1, 2)))
                for take, block, index in ((True, yes, 3), (False, no, 4)):
                    refined = self.branch(branches, (*path, 1, 2), expr, take)
                    for state, outgoing in self.walk(block, env, refined, (*path, 1, index), 1,
                                                     defers=defers, base=len(defers)):
                        yield from self.walk(rest, state, outgoing, prefix, next_start,
                                             defers=defers, base=base)
                return
            case ["EXPR" | "expr", ["with_expr", "void", "none", ["block", *block]]]:
                for state, outgoing in self.walk(block, env, branches, (*path, 1, 3), 1,
                                                 defers=defers, base=len(defers)):
                    yield from self.walk(rest, state, outgoing, prefix, next_start,
                                         defers=defers, base=base)
                return
            case ["LET", name, type_ref, ["try", operand]]:
                value, branches = self.try_value(operand, env, branches, (*path, 3), defers)
                if value.type_ref != _type_ref(type_ref):
                    raise MissingFact("kir.try.payload_type_ref", "variant.try_payload")
                env = {**env, name: value}
            case ["LET" | "let", name, type_ref, term]:
                env = self.bind_local(name, type_ref, term, env, branches, (*path, 3))
            case ["EXPR" | "expr", ["call", *_] as term]:
                env = self.call(term, env, branches, (*path, 1))
            case ["SET" | "set", ["var", name], term] if name in env and env[name].expr is not None:
                env = {**env, name: self.local(name, env[name].type_ref, term, env, branches, (*path, 2))}
            case ["SET" | "set", ["field", ["var", name], "live", "0"], ["bool", "0"]] if name in env and env[name].resource is not None and not env[name].resource.unique:
                env = {**env, name: self.mark_closed(env[name])}
            case ["DEFER"]:
                match rest:
                    case [["EXPR", ["call", _, ["var", receiver]] as term], ["ENDDEFER"], *tail]:
                        if receiver not in env or env[receiver].resource is None:
                            raise MissingFact("kir.defer.capture_resource_identity", "ownership.cleanup")
                        defers = (*defers, (term, (*prefix, start + 1, 1), receiver, env[receiver].resource.identity))
                        rest = tail
                        next_start += 2
                    case _:
                        raise MissingFact("kir.defer.close_body/ENDDEFER", "ownership.cleanup")
            case ["WHILE", condition]:
                try:
                    end = rest.index(["ENDWHILE"])
                except ValueError as failure:
                    raise MissingFact("kir.while.ENDWHILE", "contract.loop") from failure
                env, branches = self.loop(condition, rest[:end], env, branches, path)
                rest = rest[end + 1:]
                next_start += end + 1
            case ["EXPR" | "expr", term]:
                self.value(term, env, branches, (*path, 1))
            case _:
                raise MissingFact("kir.statement.control_flow")
        yield from self.walk(rest, env, branches, prefix, next_start, defers=defers, base=base)

    def lower(self):
        body = self.function.get("kir_body")
        if not body or body[0][:1] != ["FN"]:
            raise MissingFact("analysis.functions.kir_body")
        env = {p["name"]: self.input_value(p["name"], p.get("type_ref")) for p in self.function["params"]}
        for ref, annotation in _contracts(self.source, self.function, "requires"):
            self.preconditions.append(_premise("contract", ref, _contract_expr(annotation, env)))
        for outgoing, branches in self.walk(body[1:], env, [], (), 1):
            if any(v.resource is not None for v in outgoing.values()) or _contracts(self.source, self.function, "ensures"):
                span = self.function.get("span")
                if not span or self.source[span["end_offset"] - 1:span["end_offset"]] != b"}":
                    raise MissingFact("analysis.functions.span.implicit_return", "ownership.exit_cleanup")
                end = span["end_offset"]
                self.on_return(Value("void"), outgoing, branches, (len(body),),
                               _span(self.source, self.file, end - 1, end))


def lower_analysis(report, source):
    """Return VCV1 records and ResultV1 unsupported diagnostics for one source."""
    _check_schema(report)
    source = Path(source)
    contents = source.read_bytes()
    records = [f for f in report["sources"] if f["path"] == source.name]
    if len(records) != 1 or records[0]["content_sha256"] != _digest(contents):
        raise ValueError("source bytes do not match the compiler analysis source record")
    file, = records
    build_id = _digest(json.dumps(report, sort_keys=True, separators=(",", ":")).encode())
    output = Lowering([], [])
    for function in report["functions"]:
        if function.get("file") != file["path"]:
            continue
        lowerer = _Function(function, report, contents, file, build_id, output)
        try:
            lowerer.lower()
        except _UnmodeledPath:
            pass
        except MissingFact as failure:
            lowerer.unsupported(failure, (), "function.control_flow")
    return output


_WHY3_OPS = {
    "and": "/\\", "or": "\\/", "implies": "->", "eq": "=", "lt": "<", "le": "<=",
    "add": "+", "sub": "-",
}


def _why3(expr, names):
    match expr:
        case ["v", name]:
            return names[name]
        case ["int", number]:
            return f"(0 - {number[1:]})" if number.startswith("-") else number
        case ["bool", value]:
            return "true" if value else "false"
        case ["not", operand]:
            return f"(not {_why3(operand, names)})"
        case ["ite", test, yes, no]:
            return f"(if {_why3(test, names)} then {_why3(yes, names)} else {_why3(no, names)})"
        case (["mul_const", (str() | int() | ["int", str()]) as coefficient, list() as operand] |
              ["mul_const", list() as operand, (str() | int() | ["int", str()]) as coefficient]):
            number = coefficient[1] if isinstance(coefficient, list) else coefficient
            return f"({_why3(integer(int(number)), names)} * {_why3(operand, names)})"
        case (["in_bounds" as predicate, _, _] | ["in_slice" as predicate, _, _, _]):
            args = expr[1:]
            return f"(Rfc12Bounds.{predicate} {' '.join(_why3(arg, names) for arg in args)})"
        case [op, left, right] if op in _WHY3_OPS:
            return f"({_why3(left, names)} {_WHY3_OPS[op]} {_why3(right, names)})"
        case _:
            raise ValueError(f"unknown VCV1 expression: {expr!r}")


def _why3_goal(expr, names):
    # Recognize the expanded bounds formulas without adding operators to VCV1.
    match expr:
        case ["and", ["le", ["int", "0"], index], ["lt", _, length]] if expr == in_bounds(index, length):
            args = (index, length)
            predicate = "in_bounds"
        case ["and", ["le", ["int", "0"], lo], ["and", ["le", _, hi], ["le", _, length]]] if expr == in_slice(lo, hi, length):
            args = (lo, hi, length)
            predicate = "in_slice"
        case _:
            return _why3(expr, names)
    return f"Rfc12Bounds.{predicate} " + " ".join(_why3(arg, names) for arg in args)


def render_mlw(vcs):
    """Co-emit Why3 goals from the same expanded typed premises and goals."""
    lines = ["module Rfc12Program", "  use int.Int", "  use bool.Bool",
             f"  use {RFC12_BOUNDS_MODULE}"]
    for index, vc in enumerate(vcs):
        names = {name: f"v{i}" for i, name in enumerate(vc["symbols"])}
        bindings = ", ".join(f"{names[name]}: {sort.lower()}" for name, sort in vc["symbols"].items())
        quantifier = f"forall {bindings}. " if bindings else ""
        terms = [_why3(p["expr"], names) for p in vc["premises"]]
        terms.append(_why3_goal(vc["goal"], names))
        implication = " -> ".join(terms)
        lines.append(f"  goal vc_{index}: {quantifier}{implication}")
    return "\n".join([*lines, "end", ""])
