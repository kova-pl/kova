#!/usr/bin/env python3
"""FV3-05 (KOV-911): Read-Only `std/` Autoharness Scanner & Fine-Grained Projection Proof CAS.

1. Scans `std/math/math.kova` in strict READ-ONLY mode (`0` bytes modified under `std/**`),
   extracts pure `i64`/`u64` scalar functions (`abs_i64`, `min_i64`, `max_i64`, `clamp_i64`,
   `unsigned_magnitude`), and synthesizes universal `BV64` no-overflow / no-panic harnesses!
2. Implements `ProjectionProofCas`: hashes normalized `(fn_sig, contracts, body_ast, direct_callee_specs)`
   so comments, docstrings, blank lines, and sibling function edits achieve 100% CAS hit, while
   operator or callee-contract mutations deterministically trigger `cas_miss_reverify`.
"""

from __future__ import annotations

import hashlib
import re
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import z3

from tools.fv_verify.lean4_replay_checker import replay_lean4_file

I64_MIN_VAL = -(1 << 63)
I64_MAX_VAL = (1 << 63) - 1


def extract_readonly_std_math_fns(repo_root: Path) -> dict[str, Any]:
    """Read `std/math/math.kova` without touching it, returning extracted pure scalar functions."""
    math_path = repo_root / "std/math/math.kova"
    source = math_path.read_bytes()
    file_sha256 = hashlib.sha256(source).hexdigest()
    raw = source.decode("utf-8")

    target_names = ("abs_i64", "min_i64", "max_i64", "clamp_i64", "unsigned_magnitude")
    extracted: dict[str, str] = {}
    lines = raw.splitlines()
    i = 0
    while i < len(lines):
        ln = lines[i].strip()
        for name in target_names:
            if re.match(rf"^(?:pub\s+)?fn\s+{name}\s*\(", ln):
                block = [lines[i]]
                depth = lines[i].count("{") - lines[i].count("}")
                j = i + 1
                while j < len(lines) and depth > 0:
                    block.append(lines[j])
                    depth += lines[j].count("{") - lines[j].count("}")
                    j += 1
                extracted[name] = "\n".join(block)
                i = j - 1
                break
        i += 1
    return {
        "file_path": "std/math/math.kova",
        "file_sha256": file_sha256,
        "functions": extracted,
    }


def run_bv64_autoharness_on_std_math(repo_root: Path) -> dict[str, Any]:
    """Verify universal 64-bit two's-complement safety on live `std/math/math.kova` functions."""
    scan = extract_readonly_std_math_fns(repo_root)
    fns = scan["functions"]
    required = {"abs_i64", "min_i64", "max_i64", "clamp_i64", "unsigned_magnitude"}
    missing = sorted(required - set(fns.keys()))
    if missing:
        return {"accepted": False, "reason": f"missing_std_fns:{missing}"}

    # The BV expressions below model these exact implementations. Reject any
    # unmodeled body instead of proving a detached copy of the original.
    modeled = {
        "abs_i64": """pub fn abs_i64(value: i64) -> i64 {
            if value == -9223372036854775807 - 1 { return 9223372036854775807 }
            return if value < 0 { -value } else { value }
        }""",
        "min_i64": "pub fn min_i64(a: i64, b: i64) -> i64 { return if a < b { a } else { b } }",
        "max_i64": "pub fn max_i64(a: i64, b: i64) -> i64 { return if a > b { a } else { b } }",
        "clamp_i64": """pub fn clamp_i64(value: i64, lower: i64, upper: i64) -> i64 {
            assert_eq(if lower <= upper { 1 } else { 0 }, 1)
            if value < lower { return lower }
            return if value > upper { upper } else { value }
        }""",
        "unsigned_magnitude": """fn unsigned_magnitude(value: i64) -> u64 {
            return if value < 0 { builtin.bitcast[u64](-(value + 1)) + 1 } else { builtin.bitcast[u64](value) }
        }""",
    }
    for name, reference in modeled.items():
        if _strip_comments_and_ws(fns[name]) != _strip_comments_and_ws(reference):
            return {"accepted": False, "reason": f"unsupported_std_body:{name}"}

    ctx = z3.Context()
    i64_min = z3.BitVecVal(I64_MIN_VAL, 64, ctx)
    i64_max = z3.BitVecVal(I64_MAX_VAL, 64, ctx)
    zero = z3.BitVecVal(0, 64, ctx)
    one = z3.BitVecVal(1, 64, ctx)

    # 1. `abs_i64(v)` BV64 universal check: no signed negation overflow (`v != INT64_MIN` when `-v` runs) & result >= 0
    v = z3.BitVec("v", 64, ctx)
    abs_res = z3.If(v == i64_min, i64_max, z3.If(v < zero, -v, v))
    neg_overflow_when_evaluated = z3.And(v != i64_min, v < zero, (-v) < zero)
    s_abs = z3.Solver(ctx=ctx)
    s_abs.add(z3.Or(neg_overflow_when_evaluated, abs_res < zero))
    abs_ok = s_abs.check() == z3.unsat

    # 2. `min_i64` & `max_i64` universal relational postconditions
    a = z3.BitVec("a", 64, ctx)
    b = z3.BitVec("b", 64, ctx)
    min_res = z3.If(a < b, a, b)
    max_res = z3.If(a > b, a, b)
    s_mm = z3.Solver(ctx=ctx)
    s_mm.add(z3.Or(min_res > a, min_res > b, max_res < a, max_res < b, min_res > max_res))
    mm_ok = s_mm.check() == z3.unsat

    # 3. `clamp_i64(v, lo, hi)` under synthesized precondition `lo <= hi`
    lo = z3.BitVec("lo", 64, ctx)
    hi = z3.BitVec("hi", 64, ctx)
    clamp_res = z3.If(v < lo, lo, z3.If(v > hi, hi, v))
    s_clamp = z3.Solver(ctx=ctx)
    s_clamp.add(lo <= hi, z3.Or(clamp_res < lo, clamp_res > hi))
    clamp_ok = s_clamp.check() == z3.unsat

    # 4. `unsigned_magnitude(v)`: when `v < 0`, `v + 1` does NOT signed-overflow, `-(v + 1)` does NOT signed-overflow,
    # and `u64` result matches exact mathematical `|v|` in BV65!
    v65 = z3.SignExt(1, v)
    umag_bv64 = z3.If(v < zero, (-(v + one)) + one, v)
    umag_zext65 = z3.ZeroExt(1, umag_bv64)
    math_abs65 = z3.If(v65 < z3.BitVecVal(0, 65, ctx), -v65, v65)
    s_umag = z3.Solver(ctx=ctx)
    add1_ovf = z3.And(v < zero, v == i64_max)
    neg_ovf = z3.And(v < zero, (v + one) == i64_min)
    s_umag.add(z3.Or(add1_ovf, neg_ovf, umag_zext65 != math_abs65))
    umag_ok = s_umag.check() == z3.unsat

    # Verify read-only invariant: file SHA-256 unchanged after scan!
    post_sha256 = hashlib.sha256((repo_root / "std/math/math.kova").read_bytes()).hexdigest()
    readonly_preserved = post_sha256 == scan["file_sha256"]

    lean_path = Path(__file__).resolve().parent / "lean4/KovarAutoharnessCas.lean"
    lean_res = replay_lean4_file(
        lean_path,
        [
            "KovarAutoharnessCas.std_abs_i64_no_overflow",
            "KovarAutoharnessCas.std_unsigned_mag_exact",
            "KovarAutoharnessCas.proj_cas_hit_sound",
        ],
    )
    accepted = bool(abs_ok and mm_ok and clamp_ok and umag_ok and readonly_preserved and lean_res["accepted"])
    return {
        "accepted": accepted,
        "evidence_kind": "smt_verdict" if accepted else "unsupported",
        "std_file_sha256": scan["file_sha256"],
        "readonly_preserved": readonly_preserved,
        "harnesses_proved": {
            "abs_i64": abs_ok,
            "min_max_i64": mm_ok,
            "clamp_i64": clamp_ok,
            "unsigned_magnitude": umag_ok,
        },
        "lean4_kernel_replay": lean_res,
    }


def check_naive_abs_i64_overflow_caught() -> dict[str, Any]:
    """Negative test: naive `if v < 0 { -v } else { v }` overflows at `INT64_MIN`."""
    ctx = z3.Context()
    v = z3.BitVec("v", 64, ctx)
    zero = z3.BitVecVal(0, 64, ctx)
    naive_res = z3.If(v < zero, -v, v)
    s = z3.Solver(ctx=ctx)
    s.add(naive_res < zero)
    is_buggy = s.check() == z3.sat
    witness = s.model()[v].as_signed_long() if is_buggy else None
    return {"overflow_caught": is_buggy, "counterexample_v": witness}


def _strip_comments_and_ws(code: str) -> str:
    tokens = re.findall(
        r'''(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|//[^\n]*|[A-Za-z_][A-Za-z0-9_]*|\d+|==|!=|<=|>=|&&|\|\||->|\S)''',
        code,
    )
    return " ".join(token for token in tokens if not token.startswith("//"))


@dataclass(frozen=True)
class ProjectionKey:
    fn_name: str
    sig_hash: str
    contract_hash: str
    body_norm_hash: str
    callee_spec_hash: str
    lean_kernel_version: str = "4.14.0"


class ProjectionProofCas:
    """Fine-grained Projection Proof CAS Cache avoiding coarse whole-file invalidation."""

    def __init__(self) -> None:
        self._store: dict[ProjectionKey, dict[str, Any]] = {}

    @staticmethod
    def compute_key(
        module_source: str,
        target_fn: str,
        callee_contracts: dict[str, str] | None = None,
    ) -> ProjectionKey:
        # Extract only target_fn's annotations + signature + body, ignoring comments & sibling functions!
        lines = module_source.splitlines()
        annos: list[str] = []
        sig = ""
        body_lines: list[str] = []
        i = 0
        while i < len(lines):
            st = lines[i].strip()
            if st.startswith("@"):
                annos.append(_strip_comments_and_ws(st))
                i += 1
                continue
            m = re.match(r"^(?:pub\s+)?fn\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(", st)
            if m:
                fname = m.group(1)
                depth = lines[i].count("{") - lines[i].count("}")
                blk = [lines[i]]
                j = i + 1
                while j < len(lines) and depth > 0:
                    blk.append(lines[j])
                    depth += lines[j].count("{") - lines[j].count("}")
                    j += 1
                if fname == target_fn:
                    head, _, rest = "\n".join(blk).partition("{")
                    sig = _strip_comments_and_ws(head)
                    body_lines = [_strip_comments_and_ws(rest)]
                    break
                annos.clear()
                i = j
                continue
            if st and not st.startswith("//"):
                annos.clear()
            i += 1

        if not sig:
            raise ValueError(f"Function not found: {target_fn}")

        callee_norm = "|".join(
            f"{k}:{_strip_comments_and_ws(v)}" for k, v in sorted((callee_contracts or {}).items())
        )
        h = lambda s: hashlib.sha256(s.encode("utf-8")).hexdigest()
        return ProjectionKey(
            fn_name=target_fn,
            sig_hash=h(sig),
            contract_hash=h("|".join(annos)),
            body_norm_hash=h(" ".join(body_lines)),
            callee_spec_hash=h(callee_norm),
        )

    def put(self, key: ProjectionKey, cert: dict[str, Any]) -> None:
        self._store[key] = deepcopy(cert)

    def lookup(self, key: ProjectionKey) -> dict[str, Any]:
        if key in self._store:
            return {"cache_hit": True, "verdict": "cas_hit_reuse", "certificate": deepcopy(self._store[key])}
        return {"cache_hit": False, "verdict": "cas_miss_reverify", "certificate": None}
