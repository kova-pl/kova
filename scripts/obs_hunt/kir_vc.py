"""Lower a conservative subset of keel.analysis.v1 KIR to RFC-0012 program VCs.

The producer exports KIR atoms and function/call spans. For inline operations,
we recover the exact spelling inside the compiler's function span and require
an unambiguous match against source bytes authenticated by the report.
"""

from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory


DEFAULT_KEELC = "/Users/jihuayu/code/keel/build/keelc"
ANALYSIS_SCHEMA = "keel.analysis.v1"


def _digest(data):
    return sha256(data).hexdigest()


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


@dataclass
class Lowering:
    vcs: list
    diagnostics: list


class MissingFact(Exception):
    def __init__(self, field, obligation=None):
        super().__init__(field)
        self.field = field
        self.obligation = obligation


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
        self.symbols = {}
        self.semantics = []

    def symbol(self, name, sort):
        if name in self.symbols:
            raise MissingFact("kir.symbol.identity")
        self.symbols[name] = sort
        return var(name)

    def parameter(self, param):
        name, type_ref = param["name"], param.get("type_ref")
        if type_ref == "bool":
            return Value(type_ref, self.symbol(name, "Bool"))
        if (type_ref or "").startswith(("slice:", "slice_mut:")):
            length = self.symbol(f"{name}_len", "Int")
            self.semantics.append(_premise("semantics", f"kir:SLICE_LEN:{name}",
                                           _range(length, 0, 2**63 - 1)))
            return Value(type_ref, length)
        if re.fullmatch(r"[iu](?:8|16|32|64|size)", type_ref or ""):
            expr = self.symbol(name, "Int")
            lo, hi = _int_limits(type_ref, self.report.get("pointer_bytes"))
            self.semantics.append(_premise("semantics", f"kir:param:{name}:{type_ref}",
                                           _range(expr, lo, hi)))
            return Value(type_ref, expr)
        return Value(type_ref)

    def origin(self, path, span):
        return {
            "build_id": self.build_id,
            "input_digest": self.file["content_sha256"],
            "operation_id": f"{self.function['qualified_name']}:{'.'.join(map(str, path))}",
            "span": span,
        }

    def find_span(self, pattern):
        span = self.function.get("span")
        if not span or span["source_id"] != self.file["id"]:
            raise MissingFact("analysis.functions.span")
        first, last = span["offset"], span["end_offset"]
        hits = list(re.finditer(pattern, _mask_source(self.source[first:last])))
        if len(hits) != 1:
            raise MissingFact("kir.operation.span")
        return _span(self.source, self.file, first + hits[0].start(), first + hits[0].end())

    def emit(self, kind, path, branches, goal, span, *, semantics=()):
        origin = self.origin(path, span)
        vc_id = f"{origin['operation_id']}:{kind}"
        if branches:
            path_id = _digest(json.dumps(branches, sort_keys=True).encode())[:16]
            vc_id += f":{path_id}"
        premises = [*self.semantics, *semantics, *branches]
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
            "version": 1, "vc_id": f"{origin['operation_id']}:{kind}", "scope": "program",
            "status": "unsupported",
            "reason": {"missing_field": failure.field, "obligation": kind},
            "evidence": {"origin": origin},
        })

    def bounds(self, term, env, branches, path):
        op, base_term, *indices = term
        kind = _BOUNDS[op]
        try:
            base = self.value(base_term, env, branches, (*path, 1))
            if not (base.type_ref or "").startswith(("slice:", "slice_mut:")) or base.expr is None:
                raise MissingFact("kir.slice.length_and_endpoint_convention")
            operands = [self.value(index, env, branches, (*path, n))
                        for n, index in enumerate(indices, 2)]
            if any(operand.type_ref != "i64" or operand.expr is None for operand in operands):
                raise MissingFact("kir.slice.index.type_ref.i64")
            pattern = (_atom_pattern(base_term) + rb"\s*\[\s*" +
                       rb"\s*\.\.\s*".join(map(_atom_pattern, indices)) + rb"\s*\]")
            span = self.find_span(pattern)
            if op == "SLICE_BYTE":
                index, = operands
                self.emit(kind, path, branches, in_bounds(index.expr, base.expr), span)
                return Value(base.type_ref.split(":", 1)[1])
            lo, hi = operands
            self.emit(kind, path, branches, in_slice(lo.expr, hi.expr, base.expr), span)
            return Value(base.type_ref, ["sub", hi.expr, lo.expr])
        except MissingFact as failure:
            self.unsupported(failure, path, kind)
            return Value(None)

    def intop(self, term, env, branches, path):
        kind = "arithmetic.operation"
        try:
            if len(term) != 4 or term[1] not in _INTOPS:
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
                self.emit(kind, path, branches, _range(raw, lo, hi), span)
                return Value(f"opt:{left.type_ref}")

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
            return Value(None)

    def value(self, term, env, branches, path):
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
            case [op, _, *_] if op in _BOUNDS:
                return self.bounds(term, env, branches, path)
            case ["intop", *_]:
                return self.intop(term, env, branches, path)
            case ["wrap", "none", str(type_ref)] if type_ref.startswith("opt:"):
                return Value(type_ref)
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
        ref = self.origin(path, None)["operation_id"] + (":true" if positive else ":false")
        return [*branches, _premise("path", ref, expr if positive else ["not", expr])]

    def walk(self, statements, env, branches, prefix, start=0):
        if not statements:
            yield env, branches
            return
        statement, *rest = statements
        path = (*prefix, start)
        match statement:
            case ["RET" | "ret", term]:
                self.value(term, env, branches, (*path, 1))
                return
            case ["EXPR", ["ifexpr", "void", cond, ["block", *yes], ["block", *no]]]:
                expr = self.as_bool(self.value(cond, env, branches, (*path, 1, 2)))
                for take, block, index in ((True, yes, 3), (False, no, 4)):
                    refined = self.branch(branches, (*path, 1, 2), expr, take)
                    for _, outgoing in self.walk(block, env, refined, (*path, 1, index), 1):
                        yield from self.walk(rest, env, outgoing, prefix, start + 1)
                return
            case ["LET", name, type_ref, term]:
                value = self.value(term, env, branches, (*path, 3))
                if value.type_ref != type_ref:
                    raise MissingFact("kir.local.type_ref")
                env = {**env, name: value}
            case ["EXPR", term]:
                self.value(term, env, branches, (*path, 1))
            case _:
                raise MissingFact("kir.statement.control_flow")
        yield from self.walk(rest, env, branches, prefix, start + 1)

    def lower(self):
        body = self.function.get("kir_body")
        if not body or body[0][:1] != ["FN"]:
            raise MissingFact("analysis.functions.kir_body")
        env = {p["name"]: self.parameter(p) for p in self.function["params"]}
        for _ in self.walk(body[1:], env, [], (), 1):
            pass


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
        except MissingFact as failure:
            lowerer.unsupported(failure, (), "function.control_flow")
    return output


_WHY3_OPS = {
    "and": "/\\", "or": "\\/", "implies": "->", "eq": "=", "lt": "<", "le": "<=",
    "add": "+", "sub": "-", "mul_const": "*",
}


def _why3(expr, names):
    match expr:
        case ["v", name]:
            return names[name]
        case ["int", number]:
            return f"({number})" if number.startswith("-") else number
        case ["bool", value]:
            return "True" if value else "False"
        case ["not", operand]:
            return f"(not {_why3(operand, names)})"
        case ["ite", test, yes, no]:
            return f"(if {_why3(test, names)} then {_why3(yes, names)} else {_why3(no, names)})"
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
    lines = ["theory Rfc12Program", "  use int.Int", "  use keel_prelude.Rfc12Bounds"]
    for index, vc in enumerate(vcs):
        names = {name: f"v{i}" for i, name in enumerate(vc["symbols"])}
        bindings = ", ".join(f"{names[name]}: {sort.lower()}" for name, sort in vc["symbols"].items())
        quantifier = f"forall {bindings}. " if bindings else ""
        terms = [_why3(p["expr"], names) for p in vc["premises"]]
        terms.append(_why3_goal(vc["goal"], names))
        implication = " -> ".join(terms)
        lines.append(f"  goal vc_{index}: {quantifier}{implication}")
    return "\n".join([*lines, "end", ""])
