"""Run with python3 tests/cli/test_c8_d3_diag.py path/to/kova."""

import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from test_diag_agent_format import CONFORMANCE, Compiler, ndjson


def test_d3_repairs(kova):
    tail = kova.source("borrowed_tail.keel", """
fn leak() -> []i64 {
    let items: [2]i64 = [10, 20]
    items[..]
}
""")
    parameter = kova.source("borrowed_parameter.keel", """
struct Payload { value: i64 }
fn slice(input: []u8) -> []u8 {
    let alias = input[0..1]
    return alias
}
fn reference(input: ref Payload) -> ref Payload { return input }
fn owned(input: ref Payload) -> ref Payload { return new Payload { value: input.value } }
""")
    cases = [
        ("E0712", CONFORMANCE / "v02_neg_array_slice_escape.keel",
         ("Span", "ValidatedFrame", "SharedBuffer[u8].slice(offset, len)")),
        ("E0712", tail, ("Span", "ValidatedFrame")),
        ("E0712", parameter, ("Span", "ValidatedFrame")),
        ("E0906", CONFORMANCE / "v1_hardening_s1_bounded_containers_e0906.keel",
         ("borrow", "view", "mutating", "evacuating")),
        ("E0936", CONFORMANCE / "v05_neg_view_struct_retired_e0936.keel",
         ("@unique", "defer cap.destroy()", "cap.release()")),
    ]
    for code, source, terms in cases:
        records, _ = ndjson(kova.run("check", "--format=agent", source, status=1))
        matching = [d for d in records if d["code"] == code]
        assert matching and all(term in matching[0]["hint"] for term in terms), records
        legacy = kova.diagnostics(source)
        assert any(d["code"] == code and "hint" not in d for d in legacy), legacy
        assert all(d["code"] != "E0980" for d in legacy), legacy
    assert [d["code"] for d in kova.diagnostics(parameter)] == ["E0712", "E0712"]


def test_rule_cards(kova):
    for code in ("E0712", "E0906", "E0936", "E0981", "E0982", "E0948"):
        result = kova.run("explain", "--diagnostic", code)
        assert len(result.stdout) <= 1024, result.stdout
        card = json.loads(result.stdout)
        assert card["schema"] == "kova.diag-explain.v1" and card["code"] == code, card
        assert all(card[key] for key in ("invariant", "wrong", "right")), card
    assert json.loads(kova.run("explain", "--diagnostic", "E0980", status=1).stdout)["error"] == "unknown diagnostic code"


def test_aggregate_parameter_returns(kova):
    # Check each return independently so another error cannot mask a bypass.
    for borrowed_type in ("[]u8", "ref Payload"):
        for result_type, expression in (
            (f"Option[{borrowed_type}]", "Some(input)"),
            (f"Result[{borrowed_type}, i64]", "Ok(input)"),
            (f"Result[i64, {borrowed_type}]", "Err(input)"),
            (f"({borrowed_type}, i64)", "(input, 1)"),
            ("Wrapped", "Wrapped { item: input }"),
            ("Option[Wrapped]", "Some(Wrapped { item: input })"),
        ):
            for explicit in (True, False):
                body = f"return {expression}" if explicit else expression
                source = kova.source("aggregate_return.keel", f"""
struct Payload {{ value: i64 }}
struct Wrapped {{ item: {borrowed_type} }}
fn leak(input: {borrowed_type}) -> {result_type} {{ {body} }}
""")
                errors = kova.diagnostics(source)
                assert [d["code"] for d in errors] == ["E0712"], (body, result_type, errors)


def test_capsule_moves(kova):
    prefix = "import std.bytes.verified_frame.{ExternalBufferCapsule}\n"
    lost = kova.source("lost_capsule.keel", prefix + """
fn lose(move cap: ExternalBufferCapsule) {}
""")
    copied = kova.source("copied_capsule.keel", prefix + """
fn copy(move cap: ExternalBufferCapsule) {
    let duplicate = cap
    cap.destroy()
    duplicate.destroy()
}
""")
    for source, code in ((lost, "E0709"), (copied, "E0713")):
        errors = kova.diagnostics(source)
        assert any(d["code"] == code for d in errors), errors

    cleanup = kova.source("deferred_capsule.keel", prefix + """
fn cleanup(move cap: ExternalBufferCapsule) {
    defer cap.destroy()
}
""")
    kova.run("check", cleanup)


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        compiler = Compiler(Path(sys.argv[1]).resolve(), Path(directory))
        test_d3_repairs(compiler)
        test_aggregate_parameter_returns(compiler)
        test_rule_cards(compiler)
        test_capsule_moves(compiler)
    print("C8 D3 diagnostic CLI tests passed")
