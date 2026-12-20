"""Run with python3 tests/cli/test_c8_d3_diag.py path/to/kova."""

import json
import os
from unittest.mock import patch
from bundled_sdk import stage_sdk
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from tests.migrated_l3.test_tooling_ffi import lsp_frame, lsp_responses
from test_diag_agent_format import CONFORMANCE, Compiler, ndjson


def test_d3_repairs(kova):
    tail = kova.source("borrowed_tail.kova", """
fn leak() -> []i64 {
    let items: [2]i64 = [10, 20]
    items[..]
}
""")
    parameter = kova.source("borrowed_parameter.kova", """
struct Payload { value: i64 }
fn slice(input: []u8) -> []u8 {
    let alias = input[0..1]
    return alias
}
fn reference(input: ref Payload) -> ref Payload { return input }
fn owned(input: ref Payload) -> ref Payload { return new Payload { value: input.value } }
""")
    cases = [
        ("E0712", CONFORMANCE / "v02_neg_array_slice_escape.kova",
         ("Store or return", "Span", "ValidatedFrame", "SharedBuffer[u8].slice(offset, len)")),
        ("E0712", tail, ("Span", "ValidatedFrame")),
        ("E0712", parameter, ("Span", "ValidatedFrame")),
        ("E0906", CONFORMANCE / "v1_hardening_s1_bounded_containers_e0906.kova",
         ("struct or enum", "Vec", "Bytes", "String", "[T; N]", "borrow", "view", "mutating", "evacuating")),
        ("E0920", CONFORMANCE / "v05_neg_view_struct_retired_e0936.kova",
         ("immutable value binding",)),
    ]
    for code, source, terms in cases:
        records, _ = ndjson(kova.run("check", "--format=agent", source, status=1))
        matching = [d for d in records if d["code"] == code]
        assert matching and all(term in matching[0]["hint"] for term in terms), records
        legacy = kova.diagnostics(source)
        diagnostic = next(d for d in legacy if d["code"] == code)
        if code == "E0920":
            assert not diagnostic.get("hint"), diagnostic
        else:
            assert diagnostic["hint"] == matching[0]["hint"], diagnostic
        assert all(d["code"] != "E0980" for d in legacy), legacy
    assert [d["code"] for d in kova.diagnostics(parameter)] == ["E0712"]


def test_reason_scoped_channels(kova):
    source = kova.source("scope.kova", """
pub fn escape() -> []i64 {
    let items: [i64; 2] = [10, 20]
    return items[..]
}
pub fn invalidate() -> u8 {
    let mut s = "abc"
    let bytes = s.as_bytes()
    s = "x"
    return bytes[0]
}
""")
    full = kova.diagnostics(source)
    assert [d["reason"] for d in full] == ["borrow_return", "owner_mutation"], full
    hint = full[0]["hint"]
    assert "ValidatedFrame" in hint and not full[1]["hint"], full
    for args in ((), ("--diagnostic-page=1",)):
        records, summary = ndjson(kova.run("check", "--format=agent", *args, source, status=1))
        while args and "next_page" in summary:
            page, summary = ndjson(kova.run("check", "--format=agent",
                                            f"--diagnostic-page={summary['next_page']}", source, status=1))
            records.extend(page)
        assert [(r["reason"], r.get("hint") or None) for r in records] == [
            ("borrow_return", hint), ("owner_mutation", None)], records

    pattern = kova.source("pattern.kova", "fn f(n: u8) -> bool { return match n { 256 => true, _ => false } }")
    def identity(d):
        return tuple(d.get(key) or "" for key in ("code", "reason", "origin_code", "hint"))

    for path, expected in ((source, full), (pattern, kova.diagnostics(pattern))):
        result = kova.run("lint", "--format=json", path, status=1)
        errors = json.loads(result.stdout)["errors"]
        assert list(map(identity, errors)) == list(map(identity, expected)), errors
        records, summary = ndjson(kova.run("lint", "--format=agent", path, status=1))
        assert summary["total_errors"] == len(expected), summary
        # Previews prioritize syntax errors and show representatives of each group.
        preview = [identity(d) for d in records if d.get("sev") != "warn"]
        assert preview and all(item in list(map(identity, expected)) for item in preview), records
        expanded = []
        page = 1
        while True:
            records, summary = ndjson(kova.run(
                "lint", "--format=agent", f"--diagnostic-page={page}", path, status=1))
            expanded.extend(d for d in records if d.get("sev") != "warn")
            if summary["complete"]:
                break
            assert summary["next_page"] == page + 1 and page < 16, summary
            page += 1
        assert list(map(identity, expanded)) == list(map(identity, expected)), expanded

    human = kova.run("check", source, status=1)
    lines = (human.stdout + human.stderr).decode().splitlines()
    errors = [line for line in lines if "[E0712]" in line]
    assert len(errors) == 2 and hint in errors[0] and "hint:" not in errors[1], lines

    path = kova.directory / source
    session = (lsp_frame("initialize", request_id=1, params={})
               + lsp_frame("initialized", params={})
               + lsp_frame("textDocument/didOpen", params={"textDocument": {
                   "uri": path.as_uri(), "version": 1, "languageId": "kova", "text": path.read_text()}})
               + lsp_frame("shutdown", request_id=2) + lsp_frame("exit"))
    result = subprocess.run([kova.executable, "lsp"], cwd=kova.directory, input=session,
                            capture_output=True, timeout=90, check=True)
    messages = [d["message"] for reply in lsp_responses(result.stdout)
                if reply.get("method") == "textDocument/publishDiagnostics"
                for d in reply["params"]["diagnostics"] if d["code"] == "E0712"]
    assert len(messages) == 2 and hint in messages[0] and "hint:" not in messages[1], messages


def test_rule_cards(kova):
    guard = json.loads(kova.run("explain", "E0845").stdout)
    for restriction in ("mutation", "mutable borrows", "consuming moves", "suspension"):
        assert restriction in guard["invariant"], guard
    assert "callback" in guard["wrong"], guard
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
                source = kova.source("aggregate_return.kova", f"""
struct Payload {{ value: i64 }}
struct Wrapped {{ item: {borrowed_type} }}
fn leak(input: {borrowed_type}) -> {result_type} {{ {body} }}
""")
                if borrowed_type == "[]u8" and result_type == "Wrapped":
                    kova.run("check", source)
                    continue
                errors = kova.diagnostics(source)
                assert [d["code"] for d in errors] == ["E0712"], (body, result_type, errors)


def test_slice_input_union(kova):
    prefix = """
struct View { bytes: []u8 }
fn identity(v: View) -> View { return v }
fn choose(a: []u8, b: []u8, first: bool) -> []u8 {
    if first { return a }
    return b
}
fn project(v: View) -> []u8 { return identity(v).bytes }
"""
    kova.run("check", kova.source("views.kova", prefix))
    for expr in ("choose(input, local[..], true)", "choose(local[..], input, false)",
                 "project(View { bytes: local[..] })"):
        source = kova.source("local_escape.kova", prefix + """
fn leak(input: []u8) -> []u8 {
    let local: [2]u8 = [1, 2]
    return """ + expr + """
}
""")
        assert "E0712" in [d["code"] for d in kova.diagnostics(source)]


def test_string_bytes_place(kova):
    source = kova.source("bytes_place.kova", """
fn main() -> i64 {
    let mut s = "abc"
    if true {
        let view = s.as_bytes()
        assert_eq(view[1], 98)
    }
    s = "longer than twelve bytes"
    assert_eq(s.as_bytes().len(), 24)
    return 0
}
""")
    kova.run("run", "--sanitize=mem", source)
    ir = kova.run("check", source, "--emit-llvm", "--opt=0").stdout
    assert b"select i1" in ir and b"call ptr @keel_str_value_address(" not in ir
    for statement in ('s = "x"', 'let other = move s', 'replace(mut s)'):
        source = kova.source("invalidated.kova", """
fn replace(mut s: String) { s = "x" }
fn bad() -> u8 {
    let mut s = "abc"
    let view = s.as_bytes()
    """ + statement + """
    return view[0]
}
""")
        assert "E0712" in [d["code"] for d in kova.diagnostics(source)]
    for expr in ('"temp".as_bytes()', 's.as_bytes()'):
        source = kova.source("escape.kova", "fn bad(s: String) -> []u8 { return " + expr + " }")
        assert "E0712" in [d["code"] for d in kova.diagnostics(source)]


def test_scalar_parameter_copies(kova):
    source = kova.source("scalar_parameter_copies.kova", """
struct Payload { value: i64 }
struct Copied { value: i64 }
fn make_payload(value: i64) -> ref Payload { return new Payload { value: value } }
fn make_copied(value: Copied) -> ref Payload { return make_payload(value.value) }
fn scalar(input: ref Payload) -> ref Payload { return make_payload(input.value) }
fn tail(input: ref Payload) -> ref Payload { make_payload(input.value) }
fn arithmetic(input: ref Payload) -> ref Payload { return make_payload(input.value + 1) }
fn aggregate(input: ref Payload) -> ref Payload { return make_copied(Copied { value: input.value }) }
fn nested(input: ref Payload) -> Option[ref Payload] { return Some(make_payload(input.value)) }
fn indexed(input: []i64) -> ref Payload { return make_payload(input[0]) }
fn length(input: []i64) -> ref Payload { return make_payload(input.len()) }
fn make_slice(value: i64) -> []i64 { return [value] }
fn slice(input: ref Payload) -> []i64 { return make_slice(input.value) }
fn main() -> i64 {
    let input = new Payload { value: 42 }
    assert_eq(scalar(input).value, 42)
    assert_eq(tail(input).value, 42)
    assert_eq(arithmetic(input).value, 43)
    assert_eq(aggregate(input).value, 42)
    return 0
}
""")
    kova.run("check", source)
    kova.run("run", "--sanitize=mem", source)
    # A scalar argument must not hide a separate pointer-bearing argument.
    for expression in ("input.item", "retain(input.item, input.value)"):
        source = kova.source("retained_parameter_projection.kova", f"""
struct Child {{ value: i64 }}
struct Payload {{ item: ref Child, value: i64 }}
fn retain(item: ref Child, value: i64) -> ref Child {{ return new Child {{ value: value }} }}
fn leak(input: ref Payload) -> ref Child {{ return {expression} }}
""")
        errors = kova.diagnostics(source)
        assert [d["code"] for d in errors] == ["E0712"], (expression, errors)


def test_capsule_moves(kova):
    binary, std, env = stage_sdk(kova.executable, kova.directory)
    with patch.dict(os.environ, env):
        check_capsule_moves(Compiler(binary, std))


def check_capsule_moves(kova):
    prefix = "import std.sys.verified_frame.{ExternalBufferCapsule}\n"
    lost = kova.source("lost_capsule.kova", prefix + """
fn lose(move cap: ExternalBufferCapsule) {}
""")
    copied = kova.source("copied_capsule.kova", prefix + """
fn copy(move cap: ExternalBufferCapsule) {
    let duplicate = cap
    cap.destroy()
    duplicate.destroy()
}
""")
    for source, code in ((lost, "E0709"), (copied, "E0713")):
        errors = kova.diagnostics(source)
        assert any(d["code"] == code for d in errors), errors

    cleanup = kova.source("deferred_capsule.kova", prefix + """
fn cleanup(move cap: ExternalBufferCapsule) {
    defer cap.destroy()
}
""")
    kova.run("check", cleanup)


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        compiler = Compiler(Path(sys.argv[1]).resolve(), Path(directory))
        test_d3_repairs(compiler)
        test_reason_scoped_channels(compiler)
        test_aggregate_parameter_returns(compiler)
        test_slice_input_union(compiler)
        test_string_bytes_place(compiler)
        test_scalar_parameter_copies(compiler)
        test_rule_cards(compiler)
        test_capsule_moves(compiler)
    print("C8 D3 diagnostic CLI tests passed")
