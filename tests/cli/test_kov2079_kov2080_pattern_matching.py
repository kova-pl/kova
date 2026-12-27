"""Comprehensive test suite for KOV-2079 (Unified Pattern Type Checking & Structural
Destructuring) and KOV-2080 (Static Exhaustiveness, Counterexamples, Unreachable Arms,
Redundant OR Alternatives, Budget Conservatism, and Independent Small-Domain Oracle).
"""

from concurrent.futures import ThreadPoolExecutor
import itertools
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[2]


def _compiler_exe() -> Path:
    return Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


def _base_env() -> dict[str, str]:
    env = dict(os.environ)
    env["NO_COLOR"] = "1"
    env["KEEL_FRONTEND_CACHE"] = "0"
    env.setdefault("KOVA_STD_DIR", str(ROOT / "std"))
    env.setdefault("KOVA_SOURCE_ROOT", str(ROOT))
    return env


def _run_kova(args: list[str], cwd: Path, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(_compiler_exe()), *args],
        cwd=cwd,
        env=_base_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _check_one_json(name: str, src: str, workdir: Path) -> tuple[str, list[dict]]:
    sub = workdir / name
    sub.mkdir(parents=True, exist_ok=True)
    p = sub / f"{name}.kova"
    p.write_text(src, encoding="utf-8", newline="\n")
    proc = _run_kova(["check", "--format=json", str(p)], cwd=sub, timeout=120)
    self_out = proc.stdout.strip()
    if not self_out:
        raise AssertionError(f"{name}: empty json output (rc={proc.returncode}): stderr={proc.stderr}")
    report = json.loads(self_out)
    diags: list[dict] = []
    if "targets" in report:
        for target in report["targets"]:
            diags.extend(target.get("diagnostics", []))
    else:
        diags.extend(report.get("diagnostics", []))
    return name, diags


def _check_batch_json(cases: dict[str, str], workdir: Path) -> dict[str, list[dict]]:
    workers = max(1, min(8, len(cases)))
    result: dict[str, list[dict]] = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(_check_one_json, name, src, workdir) for name, src in cases.items()]
        for fut in futs:
            name, diags = fut.result()
            result[name] = diags
    return result


# ── Independent Small-Domain Oracle (KOV-2080) ────────────────────────────────
# Evaluates Kova pattern syntax against enumerated concrete values without
# sharing any logic with the compiler.

def _split_top_level(text: str, sep: str) -> list[str]:
    parts = []
    depth = 0
    cur = []
    for ch in text:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == sep and depth == 0:
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur).strip())
    return [p for p in parts if p != ""]


def _oracle_matches(pat: str, val) -> bool:
    pat = pat.strip()
    if pat in ("_", "x", "y", "a", "b", "c", "v", "h", "t", "first", "last", "mid"):
        return True
    # Top-level OR
    or_parts = _split_top_level(pat, "|")
    if len(or_parts) > 1:
        return any(_oracle_matches(p, val) for p in or_parts)
    # Parenthesized grouping vs tuple
    if pat.startswith("(") and pat.endswith(")"):
        inner = pat[1:-1].strip()
        if inner == "":
            return val == ()
        elems = _split_top_level(inner, ",")
        if len(elems) == 1 and not inner.endswith(","):
            return _oracle_matches(elems[0], val)
        if not isinstance(val, tuple) or len(val) != len(elems):
            return False
        return all(_oracle_matches(ep, ev) for ep, ev in zip(elems, val))
    # Bool
    if pat == "true":
        return val is True
    if pat == "false":
        return val is False
    # Option / Result / Tri
    if pat == "None":
        return val == ("None",)
    if pat.startswith("Some(") and pat.endswith(")"):
        return isinstance(val, tuple) and val[0] == "Some" and _oracle_matches(pat[5:-1], val[1])
    if pat.startswith("Ok(") and pat.endswith(")"):
        return isinstance(val, tuple) and val[0] == "Ok" and _oracle_matches(pat[3:-1], val[1])
    if pat.startswith("Err(") and pat.endswith(")"):
        return isinstance(val, tuple) and val[0] == "Err" and _oracle_matches(pat[4:-1], val[1])
    if pat in ("Tri.X", ".X"):
        return val == ("Tri", "X")
    if pat in ("Tri.Y", ".Y"):
        return val == ("Tri", "Y")
    if pat in ("Tri.Z", ".Z"):
        return val == ("Tri", "Z")
    # Struct Pair { a: ..., b: ... }
    if pat.startswith("Pair") and "{" in pat and pat.endswith("}"):
        if not isinstance(val, dict) or val.get("__struct__") != "Pair":
            return False
        body = pat[pat.index("{") + 1 : -1].strip()
        fields = _split_top_level(body, ",")
        for f in fields:
            if f == "..":
                continue
            if ":" in f:
                k, vp = f.split(":", 1)
                if not _oracle_matches(vp.strip(), val[k.strip()]):
                    return False
            # Shorthand binding always matches
        return True
    # Slice / fixed array [p0, p1, .., pk]
    if pat.startswith("[") and pat.endswith("]"):
        if not isinstance(val, list):
            return False
        inner = pat[1:-1].strip()
        if inner == "":
            return len(val) == 0
        elems = _split_top_level(inner, ",")
        rest_idx = next((i for i, e in enumerate(elems) if e.startswith("..")), None)
        if rest_idx is None:
            if len(val) != len(elems):
                return False
            return all(_oracle_matches(ep, ev) for ep, ev in zip(elems, val))
        prefix = elems[:rest_idx]
        suffix = elems[rest_idx + 1 :]
        if len(val) < len(prefix) + len(suffix):
            return False
        for ep, ev in zip(prefix, val[: len(prefix)]):
            if not _oracle_matches(ep, ev):
                return False
        if suffix:
            for ep, ev in zip(suffix, val[len(val) - len(suffix) :]):
                if not _oracle_matches(ep, ev):
                    return False
        return True
    # Fallback identifier binding
    if re.fullmatch(r"[a-z_][a-zA-Z0-9_]*", pat):
        return True
    raise ValueError(f"oracle cannot parse pattern: {pat!r}")


def _oracle_analyze(domain: list, arms: list[tuple[str, bool]]):
    """Return (uncovered_values, unreachable_arm_indices, redundant_top_or_count)."""
    covered_idx: set[int] = set()
    unreachable: list[int] = []
    redundant_or = 0
    for arm_idx, (pat, has_guard) in enumerate(arms):
        arm_hits = {i for i, v in enumerate(domain) if i not in covered_idx and _oracle_matches(pat, v)}
        if not arm_hits:
            unreachable.append(arm_idx)
        else:
            # Check top-level OR alternatives
            or_alts = _split_top_level(pat, "|")
            if len(or_alts) > 1:
                seen_in_or = set(covered_idx)
                for alt in or_alts:
                    alt_hits = {i for i, v in enumerate(domain) if i not in seen_in_or and _oracle_matches(alt, v)}
                    if not alt_hits:
                        redundant_or += 1
                    else:
                        seen_in_or |= alt_hits
            if not has_guard:
                covered_idx |= arm_hits
    uncovered = [v for i, v in enumerate(domain) if i not in covered_idx]
    return uncovered, unreachable, redundant_or


class Kov2079PatternTypecheckTests(unittest.TestCase):
    def test_positive_destructuring_const_shadowing_generics_and_runtime(self):
        with TemporaryDirectory(prefix="kova-kov2079-pos-") as tmp:
            work = Path(tmp)
            src = work / "positive_patterns.kova"
            src.write_text(
                """package kov2079_pos

const TAG_A: i64 = 10
const TAG_HEX: i64 = 0x10
const FLAG_ON: bool = true
const MARK_X: char = 'x'
const GREET: String = "hello"

struct Point {
    x: i64,
    y: i64,
}

struct Boxed[T] {
    item: T,
    tag: i64,
}

enum Either[L, R] {
    Left(L),
    Right(R),
}

enum Event {
    Quit,
    Move(i64, i64),
    Click { x: i64, y: i64, btn: i64 },
}

fn match_consts(n: i64, b: bool, c: char, s: String) -> i64 {
    let r1 = match n {
        TAG_A => 1,
        TAG_HEX => 2,
        _ => 3,
    }
    let r2 = match b {
        FLAG_ON => 10,
        false => 20,
    }
    let r3 = match c {
        MARK_X => 100,
        _ => 200,
    }
    let r4 = match s {
        GREET => 1000,
        _ => 2000,
    }
    return r1 + r2 + r3 + r4
}

fn shadowed_const_by_local(x: i64) -> i64 {
    // Plain `let TAG_A` binds a local variable shadowing `const TAG_A`.
    let TAG_A: i64 = 99
    let kept = TAG_A
    // In `match`, shadowed `TAG_A` acts as a binding pattern (NOT const 10).
    let matched = match x {
        TAG_A => TAG_A + 1,
    }
    return kept + matched
}

fn shadowed_const_by_param(TAG_A: i64, x: i64) -> i64 {
    let from_param = TAG_A
    let from_match = match x {
        TAG_A => TAG_A * 2,
    }
    return from_param + from_match
}

fn mut_binding_ignores_const(x: i64) -> i64 {
    return match x {
        mut TAG_A => {
            TAG_A = TAG_A + 5
            TAG_A
        },
    }
}

fn destructure_generic_nested(e: Either[Option[i64], Boxed[(bool, i64)]]) -> i64 {
    return match e {
        Either.Left(Some(v)) => v,
        Either.Left(None) => -1,
        Either.Right(Boxed { item: (true, n), tag }) => n + tag,
        Either.Right(Boxed { item: (false, n), .. }) => n,
    }
}

fn destructure_struct_variant_and_rest(ev: Event) -> i64 {
    return match ev {
        .Quit => 0,
        .Move(x, y) => x + y,
        .Click { x, btn: 1, .. } => x * 10,
        .Click { y, .. } => y,
    }
}

fn destructure_tuples_and_or(t: (i64, i64, i64)) -> i64 {
    let ((a, b)) = (t.0, t.1)
    let (first, ..) = t
    let (.., last) = t
    let (head, .., tail) = t
    let or_res = match t.0 {
        1 | 2 | 3 => 100,
        _ => 0,
    }
    return a + b + first + last + head + tail + or_res
}

fn destructure_or_mut(e: Either[i64, i64]) -> i64 {
    return match e {
        Either.Left(mut v) | Either.Right(mut v) => {
            v = v + 1
            v
        },
    }
}

fn test_refutable_control_flow(opt: Option[(i64, i64)]) -> i64 {
    let mut acc: i64 = 0
    if let Some((a, b)) = opt {
        acc = a + b
    }
    let Some((x, y)) = opt else {
        return acc + 1000
    }
    let mut cur: Option[i64] = Some(3)
    while let Some(n) = cur {
        acc += n
        if n > 1 {
            cur = Some(n - 1)
        } else {
            cur = None
        }
    }
    return acc + x * 10 + y
}

fn main() -> i64 {
    assert_eq(match_consts(10, true, 'x', "hello"), 1111)
    assert_eq(match_consts(16, false, 'y', "bye"), 2222)
    assert_eq(shadowed_const_by_local(41), 99 + 42)
    assert_eq(shadowed_const_by_param(7, 20), 7 + 40)
    assert_eq(mut_binding_ignores_const(10), 15)
    assert_eq(mut_binding_ignores_const(3), 8)

    let e1 = Either[Option[i64], Boxed[(bool, i64)]].Left(Some(7))
    let e2 = Either[Option[i64], Boxed[(bool, i64)]].Left(None)
    let e3 = Either[Option[i64], Boxed[(bool, i64)]].Right(Boxed[(bool, i64)] { item: (true, 4), tag: 5 })
    let e4 = Either[Option[i64], Boxed[(bool, i64)]].Right(Boxed[(bool, i64)] { item: (false, 4), tag: 5 })
    assert_eq(destructure_generic_nested(e1), 7)
    assert_eq(destructure_generic_nested(e2), -1)
    assert_eq(destructure_generic_nested(e3), 9)
    assert_eq(destructure_generic_nested(e4), 4)

    assert_eq(destructure_struct_variant_and_rest(Event.Quit), 0)
    assert_eq(destructure_struct_variant_and_rest(Event.Move(3, 4)), 7)
    assert_eq(destructure_struct_variant_and_rest(Event.Click { x: 6, y: 2, btn: 1 }), 60)
    assert_eq(destructure_struct_variant_and_rest(Event.Click { x: 6, y: 2, btn: 2 }), 2)

    assert_eq(destructure_tuples_and_or((2, 3, 5)), 2 + 3 + 2 + 5 + 2 + 5 + 100)
    let o1 = Either[i64, i64].Left(9)
    let o2 = Either[i64, i64].Right(19)
    assert_eq(destructure_or_mut(o1), 10)
    assert_eq(destructure_or_mut(o2), 20)

    assert_eq(test_refutable_control_flow(Some((2, 4))), 6 + 6 + 24)
    assert_eq(test_refutable_control_flow(None), 1000)

    let Point { x: px, y: py } = Point { x: 11, y: 22 }
    assert_eq(px + py, 33)
    let Point { x, .. } = Point { x: 44, y: 55 }
    assert_eq(x, 44)
    return 0
}
""",
                encoding="utf-8",
                newline="\n",
            )
            chk = _run_kova(["check", str(src)], cwd=work)
            self.assertEqual(chk.returncode, 0, f"check failed:\n{chk.stdout}\n{chk.stderr}")
            run = _run_kova(["run", str(src)], cwd=work)
            self.assertEqual(run.returncode, 0, f"run failed:\n{run.stdout}\n{run.stderr}")

    def test_slice_and_array_pattern_typechecking_positive(self):
        with TemporaryDirectory(prefix="kova-kov2079-slices-") as tmp:
            work = Path(tmp)
            cases = {
                "slice_valid": """package s_valid
fn inspect_dyn(xs: []i64) -> i64 {
    let [..all] = xs
    let _ = all
    return match xs {
        [] => 0,
        [only] => only,
        [a, b] => a + b,
        [first, ..mid, last] => first + last,
    }
}
fn inspect_fixed(arr: [3]bool) -> i64 {
    let [a, b, c] = arr
    let [head, ..] = arr
    let [.., tail] = arr
    let _ = (a, b, c, head, tail)
    return match arr {
        [true, _, _] => 1,
        [false, _, _] => 2,
    }
}
""",
            }
            res = _check_batch_json(cases, work)
            errors = [d for d in res["slice_valid"] if d["severity"] == "error"]
            warns = [d for d in res["slice_valid"] if d["code"] == "W0105"]
            self.assertEqual(errors, [], f"unexpected errors: {errors}")
            self.assertEqual(warns, [], f"unexpected W0105: {warns}")

    def test_negative_pattern_typecheck_and_destructuring_diagnostics(self):
        with TemporaryDirectory(prefix="kova-kov2079-neg-") as tmp:
            work = Path(tmp)
            cases = {
                # Refutable plain let & for
                "let_refutable_opt": "package t\nfn f(o: Option[i64]) { let Some(x) = o\n let _ = x }\n",
                "let_refutable_lit": "package t\nfn f(n: i64) { let 1 = n }\n",
                "let_refutable_bool": "package t\nfn f(b: bool) { let true = b }\n",
                "let_refutable_enum": "package t\nenum E { A, B }\nfn f(e: E) { let E.A = e }\n",
                "let_refutable_slice": "package t\nfn f(s: []i64) { let [a, b] = s\n let _ = a + b }\n",
                "let_refutable_struct_lit": "package t\nstruct P { x: i64, y: i64 }\nfn f(p: P) { let P { x: 1, y } = p\n let _ = y }\n",
                "for_refutable": "package t\nfn f(xs: []Option[i64]) { for Some(x) in xs { let _ = x } }\n",
                # let ... else errors
                "let_else_irrefutable_bind": "package t\nfn f(n: i64) -> i64 { let x = n else { return 0 }\n return x }\n",
                "let_else_irrefutable_tuple": "package t\nfn f(p: (i64, i64)) -> i64 { let (a, b) = p else { return 0 }\n return a + b }\n",
                "let_else_irrefutable_slice_rest": "package t\nfn f(s: []i64) -> i64 { let [..rest] = s else { return 0 }\n let _ = rest\n return 1 }\n",
                "let_else_non_diverging": "package t\nfn f(o: Option[i64]) -> i64 { let Some(x) = o else { let y = 1\n let _ = y }\n return x }\n",
                "let_else_user_todo_opt": "package t\nfn todo() {}\nfn f(o: Option[i64]) -> i64 { let Some(x) = o else { todo() }\n return x }\n",
                "let_else_user_todo_bool": "package t\nfn todo() {}\nfn f(v: bool) -> i64 { let true = v else { todo() }\n return 1 }\n",
                "let_else_user_panic": "package t\nfn panic(msg: String) {}\nfn f(o: Option[i64]) -> i64 { let Some(x) = o else { panic(\"no\") }\n return x }\n",
                "let_else_user_unreachable": "package t\nfn unreachable() {}\nfn f(o: Option[i64]) -> i64 { let Some(x) = o else { unreachable() }\n return x }\n",
                "let_else_user_assert": "package t\nfn assert(b: bool) {}\nfn f(o: Option[i64]) -> i64 { let Some(x) = o else { assert(false) }\n return x }\n",
                "let_else_scope_leak": "package t\nfn f(o: Option[i64]) -> i64 { let Some(x) = o else { return x }\n return x }\n",
                # Struct pattern errors
                "struct_missing_field": "package t\nstruct P { x: i64, y: i64 }\nfn f(p: P) -> i64 { let P { x } = p\n return x }\n",
                "struct_unknown_field": "package t\nstruct P { x: i64, y: i64 }\nfn f(p: P) -> i64 { let P { x, z, .. } = p\n return x + z }\n",
                "struct_dup_field": "package t\nstruct P { x: i64, y: i64 }\nfn f(p: P) -> i64 { let P { x: a, x: b, y } = p\n return a + b + y }\n",
                "struct_dup_rest": "package t\nstruct P { x: i64, y: i64 }\nfn f(p: P) -> i64 { let P { x, .., .. } = p\n return x }\n",
                "struct_named_rest": "package t\nstruct P { x: i64, y: i64 }\nfn f(p: P) -> i64 { let P { x, ..rest } = p\n return x }\n",
                "struct_wrong_type": "package t\nstruct A { x: i64 }\nstruct B { x: i64 }\nfn f(a: A) -> i64 { let B { x } = a\n return x }\n",
                # Struct-payload enum variant errors
                "svar_missing_field": "package t\nenum Ev { Click { x: i64, y: i64 } }\nfn f(e: Ev) -> i64 { return match e { Ev.Click { x } => x } }\n",
                "svar_unknown_field": "package t\nenum Ev { Click { x: i64, y: i64 } }\nfn f(e: Ev) -> i64 { return match e { Ev.Click { x, z, .. } => x + z } }\n",
                "svar_dup_field": "package t\nenum Ev { Click { x: i64, y: i64 } }\nfn f(e: Ev) -> i64 { return match e { Ev.Click { x: a, x: b, y } => a + b + y } }\n",
                "svar_dup_rest": "package t\nenum Ev { Click { x: i64, y: i64 } }\nfn f(e: Ev) -> i64 { return match e { Ev.Click { x, .., .. } => x } }\n",
                # Variant & tuple errors
                "variant_unknown": "package t\nenum E { A, B }\nfn f(e: E) -> i64 { return match e { E.Nope => 1, _ => 0 } }\n",
                "variant_wrong_enum": "package t\nenum A { X }\nenum B { X }\nfn f(a: A) -> i64 { return match a { B.X => 1, _ => 0 } }\n",
                "variant_arity": "package t\nenum E { Pair(i64, i64) }\nfn f(e: E) -> i64 { return match e { E.Pair(a) => a } }\n",
                "tuple_arity": "package t\nfn f(p: (i64, i64)) -> i64 { let (a, b, c) = p\n return a + b + c }\n",
                "tuple_non_tuple": "package t\nfn f(n: i64) -> i64 { let (a, b) = n\n return a + b }\n",
                "tuple_dup_rest": "package t\nfn f(p: (i64, i64, i64)) -> i64 { let (a, .., ..) = p\n return a }\n",
                "tuple_named_rest": "package t\nfn f(p: (i64, i64, i64)) -> i64 { let (a, ..rest) = p\n return a }\n",
                # Slice & array errors
                "slice_non_slice": "package t\nfn f(n: i64) -> i64 { return match n { [a] => a, _ => 0 } }\n",
                "slice_dup_rest": "package t\nfn f(s: []i64) -> i64 { return match s { [a, .., .., b] => a + b, _ => 0 } }\n",
                "array_len_mismatch": "package t\nfn f(a: [2]i64) -> i64 { return match a { [x, y, z] => x + y + z, _ => 0 } }\n",
                "array_rest_too_long": "package t\nfn f(a: [2]i64) -> i64 { return match a { [x, y, z, ..] => x + y + z, _ => 0 } }\n",
                "slice_bad_byte_width": "package t\nfn f(s: []i64) -> i64 { return match s { [head: 4, ..] => 1, _ => 0 } }\n",
                # Literal & constant errors
                "lit_str_on_int": "package t\nfn f(n: i64) -> i64 { return match n { \"a\" => 1, _ => 0 } }\n",
                "lit_bool_on_int": "package t\nfn f(n: i64) -> i64 { return match n { true => 1, _ => 0 } }\n",
                "lit_u8_overflow": "package t\nfn f(b: u8) -> i64 { return match b { 256 => 1, _ => 0 } }\n",
                "lit_u8_negative": "package t\nfn f(b: u8) -> i64 { return match b { -1 => 1, _ => 0 } }\n",
                "const_type_mismatch": "package t\nconst C: bool = true\nfn f(n: i64) -> i64 { return match n { C => 1, _ => 0 } }\n",
                "const_u8_range": "package t\nconst BIG: i64 = 300\nfn f(b: u8) -> i64 { return match b { BIG => 1, _ => 0 } }\n",
                # OR pattern & duplicate binding errors
                "or_missing_bind": "package t\nenum E { A(i64), B }\nfn f(e: E) -> i64 { return match e { E.A(x) | E.B => 1 } }\n",
                "or_type_mismatch": "package t\nenum E { A(i64), B(bool) }\nfn f(e: E) -> i64 { return match e { E.A(x) | E.B(x) => 1 } }\n",
                "or_mut_mismatch": "package t\nenum E { A(i64), B(i64) }\nfn f(e: E) -> i64 { return match e { E.A(mut x) | E.B(x) => x } }\n",
                "or_move_mismatch": "package t\nenum E { A(String), B(String) }\nfn f(e: E) -> i64 { return match e { E.A(move s) | E.B(s) => 1 } }\n",
                "dup_bind_tuple": "package t\nfn f(p: (i64, i64)) -> i64 { let (x, x) = p\n return x }\n",
                "dup_bind_struct": "package t\nstruct P { x: i64, y: i64 }\nfn f(p: P) -> i64 { let P { x: a, y: a } = p\n return a }\n",
            }
            expected_codes = {
                "let_refutable_opt": "E0844",
                "let_refutable_lit": "E0844",
                "let_refutable_bool": "E0844",
                "let_refutable_enum": "E0844",
                "let_refutable_slice": "E0844",
                "let_refutable_struct_lit": "E0844",
                "for_refutable": "E0844",
                "let_else_irrefutable_bind": "E0847",
                "let_else_irrefutable_tuple": "E0847",
                "let_else_irrefutable_slice_rest": "E0847",
                "let_else_non_diverging": "E0844",
                "let_else_user_todo_opt": "E0844",
                "let_else_user_todo_bool": "E0844",
                "let_else_user_panic": "E0844",
                "let_else_user_unreachable": "E0844",
                "let_else_user_assert": "E0844",
                "let_else_scope_leak": "E0200",
                "struct_missing_field": "E0841",
                "struct_unknown_field": "E0841",
                "struct_dup_field": "E0841",
                "struct_dup_rest": "E0842",
                "struct_named_rest": "E0842",
                "struct_wrong_type": "E0844",
                "svar_missing_field": "E0841",
                "svar_unknown_field": "E0841",
                "svar_dup_field": "E0841",
                "svar_dup_rest": "E0842",
                "variant_unknown": "E0201",
                "variant_wrong_enum": "E0844",
                "variant_arity": "E0202",
                "tuple_arity": "E0844",
                "tuple_non_tuple": "E0844",
                "tuple_dup_rest": "E0842",
                "tuple_named_rest": "E0842",
                "slice_non_slice": "E0844",
                "slice_dup_rest": "E0842",
                "array_len_mismatch": "E0844",
                "array_rest_too_long": "E0844",
                "slice_bad_byte_width": "E0843",
                "lit_str_on_int": "E0844",
                "lit_bool_on_int": "E0844",
                "lit_u8_overflow": "E0844",
                "lit_u8_negative": "E0844",
                "const_type_mismatch": "E0202",
                "const_u8_range": "E0202",
                "or_missing_bind": "E0202",
                "or_type_mismatch": "E0202",
                "or_mut_mismatch": "E0202",
                "or_move_mismatch": "E0202",
                "dup_bind_tuple": "E0202",
                "dup_bind_struct": "E0202",
            }
            res = _check_batch_json(cases, work)
            for name, code in expected_codes.items():
                with self.subTest(case=name, expected=code):
                    diags = res[name]
                    self.assertTrue(
                        any(d["severity"] == "error" and d["code"] == code for d in diags),
                        f"{name}: expected error {code}, got: {diags}",
                    )

    def test_let_else_builtin_diverging_calls_accepted(self):
        with TemporaryDirectory(prefix="kova-kov2079-diverge-ok-") as tmp:
            work = Path(tmp)
            cases = {
                "builtin_diverging": """package div_ok
fn f1(o: Option[i64]) -> i64 {
    let Some(x) = o else { builtin.panic("missing") }
    return x
}
fn f2(o: Option[i64]) -> i64 {
    let Some(x) = o else { builtin.unreachable() }
    return x
}
fn f3(o: Option[i64]) -> i64 {
    let Some(x) = o else { assert(false) }
    return x
}
fn f4(o: Option[i64]) -> i64 {
    let Some(x) = o else { builtin.assert(false) }
    return x
}
fn f5(o: Option[i64]) -> i64 {
    let Some(x) = o else { trap("missing") }
    return x
}
fn f6(o: Option[i64]) -> i64 {
    let Some(x) = o else { return 0 }
    return x
}
""",
            }
            res = _check_batch_json(cases, work)
            errors = [d for d in res["builtin_diverging"] if d["severity"] == "error"]
            self.assertEqual(errors, [], f"unexpected errors: {errors}")

    def test_cross_package_private_field_destructuring(self):
        scenarios = [
            ("direct_private_field", "let Invoice { total, secret } = inv\n return total + secret", "E0212"),
            ("omit_private_without_rest", "let Invoice { total } = inv\n return total", "E0212"),
            ("public_with_rest_ok", "let Invoice { total, .. } = inv\n return total", None),
        ]
        for name, body, expect_code in scenarios:
            with self.subTest(scenario=name), TemporaryDirectory(prefix=f"kova-priv-{name}-") as tmp:
                root = Path(tmp)
                (root / "mod.kova").write_text('Mod { name: "app", version: "0.1.0" }\n', encoding="utf-8", newline="\n")
                (root / "lib.kova").write_text(
                    "package billing\npub struct Invoice { pub total: i64, secret: i64 }\n"
                    "pub fn make_inv() -> Invoice { return Invoice { total: 42, secret: 9 } }\n",
                    encoding="utf-8",
                    newline="\n",
                )
                (root / "main.kova").write_text(
                    f"package app\nimport lib\nfn main() -> i64 {{\n    let inv = make_inv()\n    {body}\n}}\n",
                    encoding="utf-8",
                    newline="\n",
                )
                proc = _run_kova(["check", ".", "--format=json"], cwd=root)
                report = json.loads(proc.stdout)
                diags = [d for t in report.get("targets", []) for d in t.get("diagnostics", [])]
                if expect_code is None:
                    self.assertEqual(proc.returncode, 0, f"{name}: unexpected failure: {diags}")
                    self.assertEqual([d for d in diags if d["severity"] == "error"], [])
                else:
                    self.assertEqual(proc.returncode, 1, f"{name}: expected failure, got rc=0: {diags}")
                    self.assertTrue(
                        any(d["severity"] == "error" and d["code"] == expect_code for d in diags),
                        f"{name}: expected {expect_code}, got: {diags}",
                    )


class Kov2080ExhaustivenessAndUnreachabilityTests(unittest.TestCase):
    def test_value_and_void_exhaustiveness_witnesses_guards_or_and_domains(self):
        with TemporaryDirectory(prefix="kova-kov2080-core-") as tmp:
            work = Path(tmp)
            cases = {
                # Value & void non-exhaustive with concrete witness
                "bool_val_missing": "package t\nfn f(b: bool) -> i64 { return match b { true => 1 } }\n",
                "bool_void_missing": "package t\nfn f(b: bool) { match b { false => void } }\n",
                "enum_void_missing": "package t\nenum S { A, B, C }\nfn f(s: S) { match s { S.A => void, S.B => void } }\n",
                "zero_variant_enum_ok": "package t\nenum Never {}\nfn f(n: Never) -> i64 { return match n {} }\n",
                "nested_opt_res_missing": (
                    "package t\nenum E { Bad, Worse }\n"
                    "fn f(v: Option[Result[bool, E]]) -> i64 {\n"
                    "    return match v { Some(Ok(true)) => 1, Some(Err(E.Bad)) => 2, None => 3 }\n"
                    "}\n"
                ),
                "struct_variant_missing": (
                    "package t\nenum Ev { Click { ok: bool, btn: bool }, Quit }\n"
                    "fn f(e: Ev) -> i64 {\n"
                    "    return match e {\n"
                    "        Ev.Click { ok: true, .. } => 1,\n"
                    "        Ev.Click { ok: false, btn: true } => 2,\n"
                    "        Ev.Quit => 3,\n"
                    "    }\n"
                    "}\n"
                ),
                # Guards never cover
                "guard_does_not_cover_bool": (
                    "package t\nfn f(b: bool, c: bool) -> i64 {\n"
                    "    return match b { true if c => 1, false => 2 }\n"
                    "}\n"
                ),
                "guard_does_not_cover_wild": (
                    "package t\nfn f(x: i64) -> i64 {\n"
                    "    return match x { _ if true => 1 }\n"
                    "}\n"
                ),
                "guard_then_same_pat_ok": (
                    "package t\nfn f(b: bool, c: bool) -> i64 {\n"
                    "    return match b { true if c => 1, true => 2, false => 3 }\n"
                    "}\n"
                ),
                "uncond_then_guarded_unreachable": (
                    "package t\nfn f(b: bool, c: bool) -> i64 {\n"
                    "    return match b { true => 1, true if c => 2, false => 3 }\n"
                    "}\n"
                ),
                # Redundant OR alternatives (top-level and nested)
                "redundant_or_top": (
                    "package t\nfn f(b: bool) -> i64 {\n"
                    "    return match b { true | true => 1, false => 2 }\n"
                    "}\n"
                ),
                "redundant_or_after_prev_arm": (
                    "package t\nenum S { A, B, C }\nfn f(s: S) -> i64 {\n"
                    "    return match s { S.A => 1, S.A | S.B => 2, S.C => 3 }\n"
                    "}\n"
                ),
                "redundant_or_nested": (
                    "package t\nfn f(p: (bool, bool)) -> i64 {\n"
                    "    return match p {\n"
                    "        (true, false) => 1,\n"
                    "        (true | false, false) => 2,\n"
                    "        (_, true) => 3,\n"
                    "    }\n"
                    "}\n"
                ),
                # Slice lengths & fixed arrays
                "dyn_slice_missing_empty": (
                    "package t\nfn f(s: []bool) -> i64 {\n"
                    "    return match s { [_, ..] => 1 }\n"
                    "}\n"
                ),
                "dyn_slice_missing_len1": (
                    "package t\nfn f(s: []bool) -> i64 {\n"
                    "    return match s { [] => 0, [_, _, ..] => 2 }\n"
                    "}\n"
                ),
                "dyn_slice_missing_tail_elem": (
                    "package t\nfn f(s: []bool) -> i64 {\n"
                    "    return match s { [] => 0, [true, ..] => 1 }\n"
                    "}\n"
                ),
                "dyn_slice_complete": (
                    "package t\nfn f(s: []bool) -> i64 {\n"
                    "    return match s { [] => 0, [true] => 1, [false] => 2, [_, _, ..] => 3 }\n"
                    "}\n"
                ),
                "dyn_slice_unreachable": (
                    "package t\nfn f(s: []bool) -> i64 {\n"
                    "    return match s { [] => 0, [_, ..] => 1, [true, false] => 2 }\n"
                    "}\n"
                ),
                "fixed_array_missing": (
                    "package t\nfn f(a: [2]bool) -> i64 {\n"
                    "    return match a { [true, _] => 1, [false, true] => 2 }\n"
                    "}\n"
                ),
                "fixed_array_complete": (
                    "package t\nfn f(a: [2]bool) -> i64 {\n"
                    "    return match a { [true, _] => 1, [false, true] => 2, [false, false] => 3 }\n"
                    "}\n"
                ),
                # Literals & constants
                "u8_missing": "package t\nfn f(b: u8) -> i64 { return match b { 0 => 0, 1 => 1 } }\n",
                "char_missing": "package t\nfn f(c: char) -> i64 { return match c { 'a' => 1, 'b' => 2 } }\n",
                "str_missing": "package t\nfn f(s: String) -> i64 { return match s { \"a\" => 1, \"b\" => 2 } }\n",
                "float_missing": "package t\nfn f(x: f64) -> i64 { return match x { 1.0 => 1, 2.5 => 2 } }\n",
                "const_bool_complete": (
                    "package t\nconst T: bool = true\nconst F: bool = false\n"
                    "fn f(b: bool) -> i64 { return match b { T => 1, F => 2 } }\n"
                ),
                "const_hex_dup_unreachable": (
                    "package t\nconst HEX: i64 = 0x10\n"
                    "fn f(n: i64) -> i64 { return match n { 16 => 1, HEX => 2, _ => 3 } }\n"
                ),
                # Large slice split (> 24 default budget) fails conservatively without false W0105
                "large_slice_conservative": (
                    "package t\nfn f(s: []bool) -> i64 {\n"
                    "    return match s {\n"
                    "        [_, _, _, _, _, _, _, _, _, _, _, _, _, _, _, _, _, _, _, _, _, _, _, _, _, _, ..] => 1,\n"
                    "    }\n"
                    "}\n"
                ),
            }
            res = _check_batch_json(cases, work)

            def assert_err(name, code, needle):
                diags = res[name]
                self.assertTrue(
                    any(d["severity"] == "error" and d["code"] == code and needle in d["message"] for d in diags),
                    f"{name}: expected {code} containing {needle!r}, got: {diags}",
                )

            def assert_warn(name, count):
                warns = [d for d in res[name] if d["code"] == "W0105"]
                self.assertEqual(len(warns), count, f"{name}: expected {count} W0105, got: {res[name]}")

            def assert_clean(name):
                errs = [d for d in res[name] if d["severity"] == "error"]
                warns = [d for d in res[name] if d["code"] == "W0105"]
                self.assertEqual(errs, [], f"{name}: unexpected errors: {errs}")
                self.assertEqual(warns, [], f"{name}: unexpected W0105: {warns}")

            assert_err("bool_val_missing", "E0846", "false")
            assert_err("bool_void_missing", "E0846", "true")
            assert_err("enum_void_missing", "E0846", "S.C")
            assert_clean("zero_variant_enum_ok")
            assert_err("nested_opt_res_missing", "E0846", "Some(Ok(false))")
            assert_err("nested_opt_res_missing", "E0846", "Some(Err(E.Worse))")
            assert_err("struct_variant_missing", "E0846", "Ev.Click")
            assert_err("guard_does_not_cover_bool", "E0846", "true")
            assert_err("guard_does_not_cover_wild", "E0846", "_")
            assert_clean("guard_then_same_pat_ok")
            assert_warn("uncond_then_guarded_unreachable", 1)
            assert_warn("redundant_or_top", 1)
            assert_warn("redundant_or_after_prev_arm", 1)
            assert_warn("redundant_or_nested", 1)
            assert_err("dyn_slice_missing_empty", "E0846", "[]")
            assert_err("dyn_slice_missing_len1", "E0846", "[_]")
            assert_err("dyn_slice_missing_tail_elem", "E0846", "[false, ..]")
            assert_clean("dyn_slice_complete")
            assert_warn("dyn_slice_unreachable", 1)
            assert_err("fixed_array_missing", "E0846", "[false, false]")
            assert_clean("fixed_array_complete")
            assert_err("u8_missing", "E0846", "2")
            assert_err("char_missing", "E0846", "'c'")
            assert_err("str_missing", "E0846", '""')
            assert_err("float_missing", "E0846", "_")
            assert_clean("const_bool_complete")
            assert_warn("const_hex_dup_unreachable", 1)
            # Budget/large-slice conservatism: must emit E0846 and NEVER false W0105
            assert_err("large_slice_conservative", "E0846", "non-exhaustive match")
            assert_warn("large_slice_conservative", 0)

    def test_select_desugared_match_not_falsely_flagged_nonexhaustive(self):
        """Regression: compiler-desugared `select` / `select biased` integer dispatch
        must not trigger false E0846 non-exhaustive match diagnostics, while inner
        user `match` expressions inside select arms are still checked.
        """
        with TemporaryDirectory(prefix="kova-kov2080-select-") as tmp:
            work = Path(tmp)
            cases = {
                "select_ok": """package sel_ok
import std.sync.{Channel, SyncErr}
fn wait_one(ch: Channel[i64]) -> bool {
    return select biased {
        received = recv(ch) => {
            match received {
                Err(SyncErr.Canceled) => true,
                _ => false,
            }
        },
        canceled => true,
        tick_ns(1000000) => false,
    }
}
""",
                "select_inner_match_missing": """package sel_bad
import std.sync.{Channel}
enum S { A, B }
fn wait_bad(ch: Channel[i64], s: S) -> bool {
    return select {
        _ = recv(ch) => match s { S.A => true },
        canceled => false,
    }
}
""",
            }
            res = _check_batch_json(cases, work)
            self.assertEqual(
                [d for d in res["select_ok"] if d["severity"] == "error"],
                [],
                f"select_ok must have zero errors, got: {res['select_ok']}",
            )
            self.assertTrue(
                any(d["severity"] == "error" and d["code"] == "E0846" and "S.B" in d["message"]
                    for d in res["select_inner_match_missing"]),
                f"inner match inside select must still enforce E0846, got: {res['select_inner_match_missing']}",
            )

    def test_budget_exhausted_match_with_and_without_catchall(self):
        """R1 P2 regression: a 1,000-arm i64 match exceeding max_matrix_rows/budget MUST
        pass when an unconditional `_` catch-all is present, and MUST still fail
        conservatively with E0846 when `_` is absent or only guarded.
        """
        arms_1000 = "\n".join(f"        {i} => 1," for i in range(1000))
        with TemporaryDirectory(prefix="kova-kov2080-1000-") as tmp:
            work = Path(tmp)
            cases = {
                "many_with_wild": (
                    "package m_wild\n"
                    "fn f(x: i64) -> i64 {\n"
                    "    return match x {\n"
                    f"{arms_1000}\n"
                    "        _ => 2,\n"
                    "    }\n"
                    "}\n"
                ),
                "many_without_wild": (
                    "package m_nowild\n"
                    "fn f(x: i64) -> i64 {\n"
                    "    return match x {\n"
                    f"{arms_1000}\n"
                    "    }\n"
                    "}\n"
                ),
                "many_with_guarded_wild": (
                    "package m_gwild\n"
                    "fn f(x: i64, c: bool) -> i64 {\n"
                    "    return match x {\n"
                    f"{arms_1000}\n"
                    "        _ if c => 2,\n"
                    "    }\n"
                    "}\n"
                ),
            }
            res = _check_batch_json(cases, work)
            errs_wild = [d for d in res["many_with_wild"] if d["severity"] == "error"]
            warns_wild = [d for d in res["many_with_wild"] if d["code"] == "W0105"]
            self.assertEqual(errs_wild, [], f"1000-arm match with `_` must pass, got: {errs_wild}")
            self.assertEqual(warns_wild, [], f"1000-arm match with `_` must not emit false W0105, got: {warns_wild}")

            for neg_name in ("many_without_wild", "many_with_guarded_wild"):
                with self.subTest(case=neg_name):
                    diags = res[neg_name]
                    self.assertTrue(
                        any(d["severity"] == "error" and d["code"] == "E0846" for d in diags),
                        f"{neg_name}: expected conservative E0846, got: {diags}",
                    )
                    self.assertEqual(
                        [d for d in diags if d["code"] == "W0105"],
                        [],
                        f"{neg_name}: must not emit false W0105, got: {diags}",
                    )

    def test_independent_small_domain_enumeration_oracle(self):
        """Cross-check compiler exhaustiveness, concrete witnesses, unreachable arms, and
        redundant OR alternatives against an independent brute-force enumerator over
        closed small domains (bool, tuples, Option, Result, Enum, Struct, [2]bool, []bool).
        """
        bools = [False, True]
        tris = [("Tri", "X"), ("Tri", "Y"), ("Tri", "Z")]
        opt_bool = [("None",)] + [("Some", b) for b in bools]
        opt_res_bool_tri = (
            [("None",)]
            + [("Some", ("Ok", b)) for b in bools]
            + [("Some", ("Err", t)) for t in tris]
        )
        pair_struct = [{"__struct__": "Pair", "a": a, "b": b} for a in bools for b in tris]
        arr2_bool = [[a, b] for a in bools for b in bools]
        # Dynamic []bool up to length 4 (plus len-5 samples for tail check)
        dyn_slice_bool = []
        for k in range(0, 5):
            for tup in itertools.product(bools, repeat=k):
                dyn_slice_bool.append(list(tup))

        preamble = (
            "enum Tri { X, Y, Z }\n"
            "struct Pair { a: bool, b: Tri }\n"
        )

        # (name, subject_type, domain_values, arms: list[(pattern, has_guard)])
        oracle_cases = [
            # 1. bool
            ("o_bool_full", "bool", bools, [("true", False), ("false", False)]),
            ("o_bool_miss_f", "bool", bools, [("true", False)]),
            ("o_bool_unreach", "bool", bools, [("true", False), ("false", False), ("_", False)]),
            ("o_bool_guard_miss", "bool", bools, [("true", True), ("false", False)]),
            ("o_bool_or_full", "bool", bools, [("true | false", False)]),
            ("o_bool_or_red", "bool", bools, [("true | true", False), ("false", False)]),
            # 2. (bool, bool)
            ("o_bb_full", "(bool, bool)", list(itertools.product(bools, bools)),
             [("(true, true)", False), ("(true, false)", False), ("(false, _)", False)]),
            ("o_bb_miss_tf", "(bool, bool)", list(itertools.product(bools, bools)),
             [("(true, true)", False), ("(false, _)", False)]),
            ("o_bb_diag_miss", "(bool, bool)", list(itertools.product(bools, bools)),
             [("(true, true)", False), ("(false, false)", False)]),
            ("o_bb_or_full", "(bool, bool)", list(itertools.product(bools, bools)),
             [("(true, true) | (false, false)", False), ("(true, false) | (false, true)", False)]),
            ("o_bb_unreach_middle", "(bool, bool)", list(itertools.product(bools, bools)),
             [("(true, _)", False), ("(true, false)", False), ("(false, _)", False)]),
            ("o_bb_guard_fallthrough", "(bool, bool)", list(itertools.product(bools, bools)),
             [("(true, _)", True), ("(true, false)", False), ("(true, true)", False), ("(false, _)", False)]),
            # 3. Option[bool]
            ("o_opt_full", "Option[bool]", opt_bool,
             [("Some(true)", False), ("Some(false)", False), ("None", False)]),
            ("o_opt_miss_sf", "Option[bool]", opt_bool,
             [("Some(true)", False), ("None", False)]),
            ("o_opt_or_red", "Option[bool]", opt_bool,
             [("Some(_)", False), ("Some(true) | None", False)]),
            # 4. (bool, Option[bool])
            ("o_bopt_full", "(bool, Option[bool])", list(itertools.product(bools, opt_bool)),
             [("(true, Some(true))", False), ("(true, Some(false))", False), ("(true, None)", False),
              ("(false, Some(_))", False), ("(false, None)", False)]),
            ("o_bopt_miss", "(bool, Option[bool])", list(itertools.product(bools, opt_bool)),
             [("(true, Some(_))", False), ("(false, _)", False)]),
            ("o_bopt_unreach", "(bool, Option[bool])", list(itertools.product(bools, opt_bool)),
             [("(_, None)", False), ("(_, Some(true))", False), ("(_, Some(false))", False), ("(true, Some(true))", False)]),
            # 5. Option[Result[bool, Tri]]
            ("o_optres_full", "Option[Result[bool, Tri]]", opt_res_bool_tri,
             [("None", False), ("Some(Ok(true))", False), ("Some(Ok(false))", False),
              ("Some(Err(Tri.X))", False), ("Some(Err(Tri.Y))", False), ("Some(Err(Tri.Z))", False)]),
            ("o_optres_miss_z", "Option[Result[bool, Tri]]", opt_res_bool_tri,
             [("None", False), ("Some(Ok(_))", False), ("Some(Err(Tri.X)) | Some(Err(Tri.Y))", False)]),
            ("o_optres_or_unreach", "Option[Result[bool, Tri]]", opt_res_bool_tri,
             [("Some(Ok(_)) | None", False), ("Some(Err(_))", False), ("Some(Err(Tri.X))", False)]),
            # 6. struct Pair { a: bool, b: Tri }
            ("o_pair_full", "Pair", pair_struct,
             [("Pair { a: true, b: Tri.X }", False), ("Pair { a: true, b: Tri.Y }", False),
              ("Pair { a: true, b: Tri.Z }", False), ("Pair { a: false, .. }", False)]),
            ("o_pair_miss", "Pair", pair_struct,
             [("Pair { a: true, b: Tri.X }", False), ("Pair { a: false, .. }", False)]),
            ("o_pair_unreach", "Pair", pair_struct,
             [("Pair { a: true, .. }", False), ("Pair { a: true, b: Tri.Y }", False), ("Pair { a: false, .. }", False)]),
            # 7. [2]bool
            ("o_arr2_full", "[2]bool", arr2_bool,
             [("[true, true]", False), ("[true, false]", False), ("[false, _]", False)]),
            ("o_arr2_miss", "[2]bool", arr2_bool,
             [("[true, _]", False), ("[false, true]", False)]),
            ("o_arr2_unreach", "[2]bool", arr2_bool,
             [("[_, true]", False), ("[_, false]", False), ("[true, true]", False)]),
            # 8. []bool dynamic slice
            ("o_sl_full", "[]bool", dyn_slice_bool,
             [("[]", False), ("[true]", False), ("[false]", False), ("[_, _, ..]", False)]),
            ("o_sl_miss_len1_f", "[]bool", dyn_slice_bool,
             [("[]", False), ("[true]", False), ("[_, _, ..]", False)]),
            ("o_sl_miss_tail_f", "[]bool", dyn_slice_bool,
             [("[]", False), ("[true, ..]", False)]),
            ("o_sl_full_head_tail", "[]bool", dyn_slice_bool,
             [("[]", False), ("[true, ..]", False), ("[false, ..]", False)]),
            ("o_sl_unreach_after_rest", "[]bool", dyn_slice_bool,
             [("[]", False), ("[_, ..]", False), ("[true, false]", False)]),
        ]

        with TemporaryDirectory(prefix="kova-kov2080-oracle-") as tmp:
            work = Path(tmp)
            sources: dict[str, str] = {}
            for name, sty, _dom, arms in oracle_cases:
                arm_lines = []
                for idx, (pat, has_guard) in enumerate(arms):
                    g = " if g" if has_guard else ""
                    arm_lines.append(f"        {pat}{g} => {idx},")
                sources[name] = (
                    f"package {name}\n{preamble}"
                    f"fn check_case(v: {sty}, g: bool) -> i64 {{\n"
                    f"    return match v {{\n"
                    + "\n".join(arm_lines)
                    + "\n    }\n}\n"
                )

            results = _check_batch_json(sources, work)
            for name, _sty, dom, arms in oracle_cases:
                with self.subTest(oracle_case=name):
                    uncovered, unreachable, redundant_or = _oracle_analyze(dom, arms)
                    diags = results[name]
                    e0846 = [d for d in diags if d["severity"] == "error" and d["code"] == "E0846"]
                    other_errs = [d for d in diags if d["severity"] == "error" and d["code"] != "E0846"]
                    w0105 = [d for d in diags if d["code"] == "W0105"]
                    self.assertEqual(other_errs, [], f"{name}: unexpected non-E0846 errors: {other_errs}")

                    if uncovered:
                        self.assertEqual(len(e0846), 1, f"{name}: oracle found {len(uncovered)} missing values, compiler gave: {diags}")
                        msg = e0846[0]["message"]
                        self.assertIn("missing witness:", msg)
                        raw_wits = msg.split("missing witness:", 1)[1].strip()
                        if raw_wits.endswith(", ..."):
                            raw_wits = raw_wits[:-5].strip()
                        wits = _split_top_level(raw_wits, ",")
                        self.assertGreater(len(wits), 0, f"{name}: empty witness list in {msg!r}")
                        uncond_pats = [p for p, has_g in arms if not has_g]
                        for wit in wits:
                            # Every concrete witness emitted by the compiler MUST match at least one
                            # uncovered domain value AND must NOT be shadowed by any unconditional arm!
                            matched_uncovered = [v for v in uncovered if _oracle_matches(wit, v)]
                            self.assertTrue(
                                matched_uncovered,
                                f"{name}: witness {wit!r} matched NO uncovered domain value! uncovered={uncovered[:5]}",
                            )
                            for v in matched_uncovered:
                                self.assertFalse(
                                    any(_oracle_matches(p, v) for p in uncond_pats),
                                    f"{name}: witness {wit!r} value {v!r} was already covered by unconditional arms!",
                                )
                    else:
                        self.assertEqual(e0846, [], f"{name}: oracle proved exhaustive, compiler rejected: {e0846}")

                    expected_w0105 = len(unreachable) + redundant_or
                    self.assertEqual(
                        len(w0105),
                        expected_w0105,
                        f"{name}: oracle expected {expected_w0105} W0105 (unreach={unreachable}, red_or={redundant_or}), got: {w0105}",
                    )


if __name__ == "__main__":
    unittest.main()
