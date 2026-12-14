"""Run with python3 tests/cli/test_diag_agent_format.py path/to/kova or set KOVA_BIN."""

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path


CONFORMANCE = Path(__file__).resolve().parents[1] / "stage1_conformance"
SUCCESS = b'{"schema":"kova.agent/1","ok":true,"success":true,"clean":true,"complete":true,"warning_count":0,"total_errors":0,"shown":0,"suppressed":0}\n'
RULES = (
    "E0101", "E0151", "E0201", "E0202", "E0203", "E0208", "E0209", "E0212", "E0219",
    "E0220", "E0238", "E0707", "E0709", "E0710", "E0711", "E0713", "E0714", "E0844",
    "E0846", "E0850", "E0851", "E0852", "E0853", "E0854", "E0907", "E0935", "E0973", "E0975",
)


class Compiler:
    def __init__(self, executable, directory):
        self.executable = executable
        self.directory = directory

    def source(self, name, text):
        (self.directory / name).write_text(text, encoding="utf-8")
        return name

    def run(self, *args, status=0):
        result = subprocess.run(
            [self.executable, *args], cwd=self.directory, capture_output=True, timeout=90,
        )
        if status is None:
            assert result.returncode != 0, (args, result.stdout, result.stderr)
        else:
            assert result.returncode == status, (args, result.returncode, result.stdout, result.stderr)
        return result

    def diagnostics(self, source):
        result = self.run("check", "--format=json", source, status=1)
        return json.loads(result.stdout)["targets"][0]["diagnostics"]


def strict_json(text):
    def unique(pairs):
        result = dict(pairs)
        assert len(result) == len(pairs), pairs
        return result

    return json.loads(text, object_pairs_hook=unique)


def ndjson(result):
    assert not result.stderr, result.stderr
    assert 0 < len(result.stdout) <= 1024 and result.stdout.endswith(b"\n"), result.stdout
    *records, summary = map(strict_json, result.stdout.decode("utf-8").split("\n")[:-1])
    assert summary["schema"] == "kova.agent/1" and summary["shown"] == len(records), summary
    assert "suppressed" in summary and "derived_count" not in summary, summary
    assert ("next_page" in summary) == (summary["suppressed"] > 0), summary
    assert summary["success"] is summary["ok"], summary
    assert summary["complete"] is ("next_page" not in summary), summary
    assert summary["clean"] is (summary["success"] and summary["warning_count"] == 0), summary
    return records, summary


def test_native_messages(kova):
    view = kova.diagnostics(CONFORMANCE / "v05_neg_bind_escape_e0707.kova")
    assert any(d["code"] == "E0920" and "bind" in d["message"] for d in view), view

    arena = kova.diagnostics(CONFORMANCE / "core_i37_neg_ref_escape.kova")
    assert any(d["code"] == "E0712" for d in arena), arena

    copied = kova.source("copied_slice_value.kova", """
struct Count { value: i64 }
fn count(items: []i64) -> Count { return Count { value: items.len() } }
fn copy_count() -> Count {
    let items: [2]i64 = [10, 20]
    let view = items[..]
    return count(view)
}
""")
    kova.run("check", copied)

    borrowed = kova.source("escaping_slice.kova", """
struct View { items: []i64 }
fn wrap(items: []i64) -> View { return View { items: items } }
fn leak() -> View {
    let items: [2]i64 = [10, 20]
    return wrap(items[..])
}
""")
    # Wrapping the caller-owned input is valid. Only the local array escapes.
    assert [(d["code"], d["line"]) for d in kova.diagnostics(borrowed)] == [("E0712", 6)]

    source = kova.source("optional_move.kova", """
@unique
struct Handle { value: i64 }
impl Handle { fn consume(move self) -> i64 { return self.value } }
fn f(move opt: Option[Handle]) { opt?.consume() }
""")
    move = [d["message"] for d in kova.diagnostics(source) if d["code"] == "E0713"]
    assert move and all("cannot move borrowed" in m and "`?.`" not in m for m in move), move

    guard_source = CONFORMANCE / "v05_neg_sync_lock_guard_suspend_e0975.kova"
    guard = kova.diagnostics(guard_source)
    violations = [d["message"] for d in guard if d["code"] == "E0975"]
    assert any("`_g`" in m for m in violations), guard
    assert all(
        "@sync_lock_guard" in m and "`async_rpc_fetch`" in m
        and "end the guard's lexical scope or unlock it before this call" in m
        and m.endswith("; suspend chain: async_rpc_fetch")
        for m in violations
    ), guard
    assert all("trace" not in d for d in guard), guard

    for sources in ((guard_source,), (guard_source, source)):
        result = kova.run(
            "check", "--format=agent", "--explain-trace=E0975", *sources, status=1,
        )
        assert len(result.stdout) <= 1024
        traces = strict_json(result.stdout)
        assert traces["truncated"] is True, traces
        assert traces["schema"] == "kova.agent-trace/1" and traces["code"] == "E0975", traces
        assert traces["traces"] and all(
            entry["trace"] == "async_rpc_fetch" and guard_source.name + ":" in entry["loc"]
            for entry in traces["traces"]
        ), traces
    assert kova.diagnostics(guard_source) == guard
    records, _ = ndjson(kova.run("check", "--format=agent", guard_source, status=1))
    assert any(r.get("callee") == "async_rpc_fetch" for r in records), records

    # Expanded records must preserve the multi-target hint exactly once.
    clean = kova.source("clean_hint.kova", "pub fn clean() {}")
    expanded, _ = ndjson(kova.run(
        "check", "--format=agent", "--diagnostic-page=1",
        borrowed, clean, status=1,
    ))
    assert expanded[0]["code"] == "E0712" and expanded[0]["hint"], expanded


def read_pages(kova, originals, *sources):
    recovered = []
    _, preview = ndjson(kova.run("check", "--format=agent", *sources, status=1))
    page = preview.get("next_page", 1)
    assert page == 1
    fragments = []
    for _ in range(256):
        result = kova.run("check", "--format=agent", f"--diagnostic-page={page}", *sources, status=1)
        records, summary = ndjson(result)
        assert records and summary["total_errors"] == len(originals), summary
        for record in records:
            if "fragment" in record:
                assert record["record"] == len(recovered) + 1, record
                assert record["offset"] == sum(len(part.encode()) for part in fragments), record
                fragments.append(record["fragment"])
                if not record["last"]:
                    continue
                record = strict_json("".join(fragments))
                fragments.clear()
            assert not fragments
            assert record.pop("loc") == f"{record['file']}:{record['line']}:{record['col']}", record
            assert record.pop("msg") == record["message"], record
            recovered.append(record)
        if "next_page" not in summary:
            assert not fragments and recovered == originals, (recovered, originals)
            return page
        assert summary["next_page"] == page + 1, summary
        page += 1
    raise AssertionError("pagination did not terminate")


def test_capping_and_pages(kova):
    source = kova.source(
        "cascade.kova", "".join(f"pub fn f{i}() -> i64 {{ return missing_{i} }}\n" for i in range(40)),
    )
    legacy = kova.run("check", "--format=json", source, status=1)
    assert legacy.stdout == kova.run("check", "--json", source, status=1).stdout
    raw = json.loads(legacy.stdout)
    assert raw["checked"] == raw["failed"] == 1
    raw, = raw["targets"]
    originals = raw["diagnostics"]
    assert len(originals) == 40, raw

    result = kova.run("check", "--format=agent", source, status=1)
    records, summary = ndjson(result)
    assert summary == {
        "schema": "kova.agent/1", "ok": False, "total_errors": 40,
        "success": False, "clean": False, "complete": False, "warning_count": 0,
        "shown": 2, "suppressed": 38, "next_page": 1,
    }, summary
    assert records[0]["code"] == records[1]["code"] == "E0201", records
    assert records[0]["suppressed"] == 38 and records[0]["more_lines"] == list(range(3, 11)), records
    assert all("sev" not in record and len(record["msg"].encode()) <= 96 for record in records)
    assert result.stdout == kova.run("check", "--format", "agent", source, status=1).stdout
    assert read_pages(kova, originals, source) > 1

    source = kova.source("oversized.kova", f"pub fn long() -> i64 {{ return {'x' * 3500} }}\n")
    originals = kova.diagnostics(source)
    assert len(originals) == 1 and len(originals[0]["message"].encode()) > 1024, originals
    records, _ = ndjson(kova.run("check", "--format=agent", source, status=1))
    assert len(records) == 1 and records[0]["msg"].endswith("…"), records
    assert len(records[0]["msg"].encode()) <= 96, records
    assert read_pages(kova, originals, source) > 1

    for invalid in ("0", "-1", "1.5", "9223372036854775808"):
        ndjson(kova.run("check", "--format=agent", f"--diagnostic-page={invalid}", source, status=2))


def test_exact_deduplication(kova):
    kova.source("shared.kova", "package shared\npub fn value() -> i64 { return missing }\n")
    inputs = [
        kova.source(f"{name}.kova", f"package {name}\nimport shared\npub fn f() -> i64 {{ return shared.value() }}\n")
        for name in ("alpha", "beta")
    ]
    legacy = json.loads(kova.run("check", "--format=json", *inputs, status=1).stdout)
    duplicates = [d for target in legacy["targets"] for d in target["diagnostics"]]
    assert len(duplicates) == 2 and duplicates[0] == duplicates[1], duplicates
    records, summary = ndjson(kova.run("check", "--format=agent", *inputs, status=1))
    assert summary["shown"] == summary["suppressed"] == 1 and summary["total_errors"] == 2, summary
    assert records[0]["suppressed"] == 1 and records[0]["more_lines"] == [duplicates[0]["line"]], records
    read_pages(kova, duplicates, *inputs)


def test_selection_and_warnings(kova):
    def check_groups(prefix, expected=None):
        inputs = [
            kova.source(
                f"{prefix}group_{group}.kova",
                "".join(f"pub fn f{i}() -> i64 {{ return missing_{group}_{i} }}\n" for i in range(3)),
            )
            for group in range(4)
        ]
        records, summary = ndjson(kova.run("check", "--format=agent", *inputs, status=1))
        files = [Path(d["loc"].rsplit(":", 2)[0]).name for d in records]
        assert records and summary["total_errors"] == 12, summary
        if expected is not None:
            assert summary["shown"] == expected, summary
        assert summary["suppressed"] == 12 - len(files), summary
        assert files == [*inputs, inputs[0]][:len(files)], files
        if len(files) <= 4:
            assert all(d["suppressed"] == 2 for d in records), records
        return inputs

    # Collection locations are absolute. At the macOS pytest path length
    # four groups fit only without line samples. Another 20 bytes per path
    # leave space for a repeat, but not a fourth group with its count.
    length = len(os.fsencode(kova.directory.resolve()))
    cases = {114: 4, 134: 3}
    inputs = check_groups("", cases.get(length))
    for target, shown in cases.items():
        if length < target:
            check_groups("x" * (target - length), shown)

    invalid = kova.source("syntax.kova", """
fn semantic_first() -> i64 { return missing }
fn syntactically_broken() { let x = }
""")
    assert kova.diagnostics(invalid)[0]["code"] == "E0201"
    records, _ = ndjson(kova.run("check", "--format=agent", invalid, status=1))
    assert records[0]["code"] == "E0101", records
    records, _ = ndjson(kova.run("check", "--format=agent", invalid, inputs[0], status=1))
    assert any(d["code"] == "E0101" and "syntax.kova:" in d["loc"] for d in records), records
    assert any(d["code"] == "E0201" and "group_0.kova:" in d["loc"] for d in records), records

    warning = kova.source("warning.kova", f'''
@deprecated(note: "{'é' * 150}")
fn old() -> i64 {{ return 1 }}
pub fn call() -> i64 {{ return old() }}
''')
    records, summary = ndjson(kova.run("check", "--format=agent", warning))
    assert summary["warning_count"] == 1 and summary["ok"] is True and summary["total_errors"] == 0 and len(records) == 1, (records, summary)
    assert records[0]["code"] == "W0110", records
    assert records[0]["sev"] == "warn" and records[0]["msg"].endswith("…"), records
    assert len(records[0]["msg"].encode()) <= 96, records
    records, _ = ndjson(kova.run("check", "--format=agent", warning, inputs[0], status=1))
    assert [r.get("sev", "error") for r in records] == ["error", "error", "warn"], records


def test_lint_warnings(kova):
    source = kova.source("unused.kova", "pub fn main() -> i64 { let unused = 1; return 0 }")
    for command in ("lint", "check"):
        records, summary = ndjson(kova.run(command, "--format=agent", source))
        assert summary["warning_count"] == 1 and not summary["clean"], summary
        assert summary["total_errors"] == 0 and summary["ok"], summary
        warning, = records
        assert warning["code"] == "W0102" and warning["sev"] == "warn", warning
    expected, = json.loads(kova.run("check", "--format=json", source).stdout)["targets"][0]["lints"]
    records, _ = ndjson(kova.run("check", "--format=agent", "--diagnostic-page=1", source))
    assert expected.items() <= records[0].items(), records


def test_reason_groups(kova):
    source = kova.source("groups.kova", """
pub fn a() -> i64 { return true }
pub fn b() -> i64 { return true }
pub fn c() -> i64 { return true }
pub fn id[T](x: T) -> T { return x }
pub fn d() -> i64 { return id[i64, bool](1) }
pub fn e() -> i64 { return id[i64, bool](2) }
pub fn f() -> i64 { return id[i64, bool](3) }
""")
    full = kova.diagnostics(source)
    assert [d["reason"] for d in full] == ["type_mismatch"] * 3 + ["generic_arity"] * 3, full
    records, summary = ndjson(kova.run("check", "--format=agent", source, status=1))
    assert [r["reason"] for r in records] == ["type_mismatch", "generic_arity"] * 2, records
    assert all(r["code"] == "E0202" and "origin_code" not in r for r in records)
    assert [r.get("more_lines") for r in records] == [[4], [8], None, None], records
    assert summary["suppressed"] == 2


def test_reason_and_origin(kova):
    pattern = kova.source("pattern.kova", "fn f(n: u8) -> bool { return match n { 256 => true, _ => false } }")
    # A recursive declaration trips cycle detection before the VM depth limit.
    depth = kova.source("depth.kova", "".join(
        f"comptime fn f{i}() -> i64 {{ return f{i+1}() }}\n" for i in range(66)
    ) + "comptime fn f66() -> i64 { return 1 }\nconst DEEP = comptime f0()\n")
    unknown = kova.source("unknown.kova", "fn f(x: Missing) {}")
    receiver = kova.source("receiver.kova", """
struct Value { n: i64 }
impl Value { fn get(self) -> i64 { return self.n } }
fn f() -> i64 { return Value.get() }
""")
    array = kova.source("array.kova", "fn f() { let xs: [2]i64 = [1] }")
    recursive = kova.source("recursive.kova", "struct Node { next: Node }")
    overflow = kova.source("overflow.kova", "const BIG = comptime 9223372036854775807 + 1")
    tuple_shape = kova.source("tuple_shape.kova", """
struct Myoperand { value: i64 }
fn f(x: Myoperand) { let (a, b) = x }
""")
    member = kova.source("member.kova", "fn f() { let x = meta.representation }")
    annotation = kova.source("annotation.kova", "fn f() { let x = meta.annotation }")
    unary = kova.source("unary.kova", "fn f() { let x = -true }")
    parameter = kova.source("void_parameter.kova", "fn f(x: void) {}")
    callback = kova.source("void_callback.kova", "fn f(cb: fn(void) -> i64) {}")
    cases = [
        (parameter, "E0202", "invalid_void", None),
        (callback, "E0202", "invalid_void", None),
        (tuple_shape, "E0202", "tuple_shape", None),
        (member, "E0815", "unknown_member", None),
        (annotation, "E0815", "unknown_member", None),
        (unary, "E0202", "invalid_operand", None),
        (unknown, "E0202", "unknown_type", None),
        (receiver, "E0202", "receiver_mismatch", None),
        (array, "E0202", "array_length", None),
        (recursive, "E0202", "recursive_value", None),
        (overflow, "E0813", "overflow", None),
        (CONFORMANCE / "wb56_neg_comptime_quota.kova", "E0813", "storage_quota", None),
        (pattern, "E0844", "literal_range", "E0202"),
        (CONFORMANCE / "v02_neg_array_slice_escape.kova", "E0712", "borrow_return", None),
        (CONFORMANCE / "core_i7_neg_repr_transparent.kova", "E0815", "invalid_representation", None),
        (CONFORMANCE / "core_i7_neg_comptime_arithmetic.kova", "E0813", "division_by_zero", None),
        (depth, "E0813", "depth_limit", None),
        (CONFORMANCE / "wb56_neg_comptime_index_bounds.kova", "E0813", "index_bounds", None),
    ]
    clean = kova.source("clean_reasons.kova", "pub fn clean() {}")
    for source, code, reason, origin in cases:
        compact, _ = ndjson(kova.run("check", "--format=agent", source, status=1))
        expanded, _ = ndjson(kova.run("check", "--format=agent", "--diagnostic-page=1", clean, source, status=1))
        for records in (kova.diagnostics(source), compact, expanded):
            assert any(d["code"] == code and d.get("reason") == reason and d.get("origin_code") == origin
                       for d in records), records


def test_check_json_bytes(kova):
    source = kova.source("simple.kova", "fn f() -> i64 { return missing }\n")
    result = kova.run("check", "--format=json", source, status=1)
    assert not result.stderr
    target, = json.loads(result.stdout)["targets"]
    assert Path(target["path"]).name == source
    assert target["status"] == "fail"
    assert target["diagnostics"][0]["code"] == "E0201"
    assert result.stdout == kova.run("check", "--json", source, status=1).stdout
    snapshot = json.loads(kova.run("check", "--emit-sema-json", source, status=1).stdout)
    assert snapshot["diagnostics"][0]["code"] == "E0201" and "targets" not in snapshot


def test_entry_points(kova):
    valid = kova.source("valid.kova", "fn main() -> i64 { return 0 }\n")
    invalid = kova.source("invalid.kova", "fn main() -> i64 { return missing }\n")
    tests = kova.source("sample_test.kova", """
@test("passes")
fn passes() { assert(true) }
""")
    failed_test = kova.source("failed_test.kova", """
fn helper() {
    assert(true)
    assert(false)
}
@test("first case")
fn first() { assert(true) }
@test("fails in helper")
fn fails() { helper() }
""")
    for command, source in (("check", valid), ("build", valid), ("test", tests)):
        assert kova.run(command, "--format=agent", source).stdout == SUCCESS
        records, summary = ndjson(kova.run(command, "--format=agent", invalid, status=1))
        assert records[0]["code"] == "E0201" and summary["total_errors"] == 1, (records, summary)

    for path, status in [(tests, 0), (invalid, 1), (failed_test, None)]:
        result = kova.run("test", "--json", path, status=status)
        report = json.loads(result.stdout)
        assert report["data"]["exit_code"] == result.returncode
        assert report["success"] is (path == tests), report
        assert (report["status"] == "ok") == (path == tests), report
        if path == invalid:
            diagnostic, = report["data"]["diagnostics"]
            assert diagnostic["code"] == "E0201" and diagnostic["line"] == 1, diagnostic
            assert Path(diagnostic["file"]).name == invalid and "missing" in diagnostic["message"]
        else:
            assert not report["data"]["diagnostics"], report

    legacy = kova.run("test", "--format=json", failed_test, status=None)
    assert legacy.returncode != 0
    records, summary = ndjson(kova.run("test", "--format=agent", failed_test, status=legacy.returncode))
    assert records[0]["code"] == "E0000" and summary["total_errors"] == 1, (records, summary)

    assert "fails in helper" in records[0]["msg"] and "assertion failed" in records[0]["msg"], records
    assert records[0]["loc"].endswith("failed_test.kova:4:5"), records

    for assertion, message in [('assert_msg(false, "custom failure")', "custom failure"),
                               ("assert_eq(1, 2)", "assertion failed")]:
        path = kova.source("assert_test.kova", f'@test("named case")\nfn example() {{\n    {assertion}\n}}\n')
        records, _ = ndjson(kova.run("test", "--format=agent", path, status=legacy.returncode))
        assert records[0]["loc"].endswith("assert_test.kova:3:5"), records
        assert "named case" in records[0]["msg"] and message in records[0]["msg"], records

    envelope = json.dumps({
        "file": "fixture.kova", "error_count": 1, "diagnostics": [{
            "code": "E1234", "severity": "error", "file": "fixture.kova", "line": 1,
            "col": 2, "message": "fixture output that looks like a compiler error",
        }],
    }, separators=(",", ":"))
    printing_test = kova.source("printing_test.kova", f'''
@test("prints a diagnostic fixture")
fn print_fixture() {{ println({json.dumps(envelope)}) }}
''')
    legacy = kova.run("test", "--format=json", printing_test)
    assert envelope.encode() in legacy.stdout, legacy.stdout
    assert kova.run("test", "--format=agent", printing_test).stdout == SUCCESS
    data = json.loads(kova.run("test", "--json", printing_test).stdout)["data"]
    assert envelope in data["output"] and not data["diagnostics"], data

    doc = kova.source("sample_doc.kova", "/// ```keel,no_run\n/// assert_eq(1, 1)\n/// ```\nfn documented() {}\n")
    assert kova.run("test", "--format=agent", "--doc", doc).stdout == SUCCESS


def test_structured_project_tests(kova):
    project = kova.directory / "multi"
    (project / "tests").mkdir(parents=True)
    kova.source("multi/mod.kova", 'Mod { name: "multi", }\n')
    kova.source("multi/tests/a_test.kova", """package a_test
@deprecated(note: "use fresh")
fn old() -> bool { return true }
@test("warns")
fn warns() { assert(old()) }
""")
    kova.source("multi/tests/b_test.kova", """package b_test
@test("second case")
fn fails() {
    assert(false)
}
""")
    result = kova.run("test", "--json", project, status=None)
    report = json.loads(result.stdout)
    assert not report["success"] and report["data"]["exit_code"] == result.returncode, report
    assert any(d["code"] == "W0110" and d["file"].endswith("a_test.kova")
               for d in report["data"]["diagnostics"]), report
    records, summary = ndjson(kova.run("test", "--format=agent", project, status=None))
    assert summary["warning_count"] == 1 and summary["total_errors"] == 1, (records, summary)
    error, = [r for r in records if r["code"] == "E0000"]
    assert "second case" in error["msg"] and error["loc"].endswith("b_test.kova:4:5"), error


def test_watch_and_driver_failures(kova):
    source = kova.source("watch.kova", "fn f() -> i64 { return missing }\n")
    records, summary = ndjson(kova.run("check", "--format=agent", "--watch", source, status=2))
    assert summary["total_errors"] == 1 and records[0]["code"] == "E0000", (records, summary)
    assert "--watch-once" in records[0]["msg"], records
    for flag in ("--watch-once", "--watch-cycles=1"):
        records, summary = ndjson(kova.run("check", "--format=agent", "--watch", flag, source, status=1))
        assert summary["total_errors"] == 1 and records[0]["code"] == "E0201", (records, summary)

    (kova.directory / "collection").mkdir()
    kova.source("collection/valid.kova", "fn f() -> i64 { return 0 }\n")
    inputs = ("--target=unknown-unknown-unknown", "collection")
    legacy = kova.run("check", "--format=json", *inputs, status=2)
    assert "unsupported target" in json.loads(legacy.stdout)["targets"][0]["diagnostics"][0]["message"], legacy
    for options in ((), ("--diagnostic-page=1",)):
        records, summary = ndjson(kova.run("check", "--format=agent", *options, *inputs, status=2))
        assert summary["ok"] is False and summary["total_errors"] == 1, summary
        assert records[0]["code"] == "E0000" and "unsupported target" in records[0]["msg"], records
    result = kova.run("check", "--format=agent", "--explain-trace=E0975", *inputs, status=2)
    trace = json.loads(result.stdout)
    assert not result.stderr and trace["traces"] == [] and "unsupported target" in trace["error"], trace


def test_hir_notes(kova):
    source = kova.source("field.kova", "struct UserLayout { borrowed: ref i64 }\n")
    clean = kova.source("other.kova", "pub fn other() {}\n")
    for inputs in ((source,), (source, clean)):
        result = kova.run("check", *inputs, status=1)
        assert any(b"E0901" in line and b"(note: UserLayout.borrowed)" in line
                   for line in (result.stdout + result.stderr).splitlines()), result
        records, _ = ndjson(kova.run("check", "--format=agent", *inputs, status=1))
        field = next(r for r in records if r["code"] == "E0901")
        assert field["note"] == "UserLayout.borrowed" and "callee" not in field, field
    name = "Long" + "a" * 120
    source = kova.source("long_field.kova", f"struct {name} {{ borrowed: ref i64 }}\n")
    records, _ = ndjson(kova.run("check", "--format=agent", source, status=1))
    note = next(r["note"] for r in records if r["code"] == "E0901")
    assert note.endswith("…") and len(note.encode()) <= 96


def test_explain_and_trace(kova):
    for code in RULES:
        result = kova.run("explain", "--diagnostic", code)
        card = json.loads(result.stdout)
        assert set(card) == {"schema", "code", "slug", "category", "status", "invariant", "wrong", "right"}, card
        assert card["schema"] == "kova.diag-explain.v1" and card["code"] == code, card
        assert all(isinstance(card[key], str) and card[key] for key in ("invariant", "wrong", "right")), card
        assert len(re.findall(rb"\w+|[^\w\s]", result.stdout)) <= 160, card
    arena_errors = kova.diagnostics(CONFORMANCE / "v1_hardening_s1_arena_error_e0907.kova")
    assert any(error["code"] == "E0907" for error in arena_errors), arena_errors
    unknown = json.loads(kova.run("explain", "--diagnostic", "E9999", status=1).stdout)
    assert unknown == {
        "schema": "kova.diag-explain.v1", "code": "E9999", "status": "unknown", "error": "unknown diagnostic code",
    }

    metadata = kova.source("a.out.obs-manifest.json", json.dumps({
        "schema": "keel.obs-manifest.v1", "sites": [
            {"symbol": "frame", "coro_frame_bytes": 64},
            {"symbol": "E0707", "coro_frame_bytes": 32},
        ],
    }))
    assert b"explain [--diagnostic] <CODE>" in kova.run("--help").stdout
    assert b"explain [--diagnostic] <CODE>" in kova.run("explain", "--help").stdout
    for code in ("E0707", "W0116", "CLI1234"):
        status = 1 if code == "CLI1234" else 0
        assert kova.run("explain", code, status=status).stdout == kova.run(
            "explain", "--diagnostic", code, status=status,
        ).stdout
    for args in (("frame",), ("E0707", metadata)):
        positional = json.loads(kova.run("explain", *args).stdout)
        assert positional["schema"] == "kova.explain.v1" and positional["symbol"] == args[0], positional

    source = kova.source("effects.kova", """
@io
fn leaf() { println("message") }
fn middle() { leaf() }
pub fn outer() { middle() }
""")
    records, _ = ndjson(kova.run("check", "--format=agent", source, status=1))
    effect = next(record for record in records if record["code"] == "E0238")
    assert effect["callee"] == "middle" and " -> " not in effect["msg"], effect
    traces = json.loads(kova.run("check", "--format=agent", "--explain-trace=E0238", source, status=1).stdout)
    assert traces == {
        "schema": "kova.agent-trace/1", "code": "E0238",
        "traces": [{"loc": effect["loc"], "trace": "outer -> middle -> leaf"}],
    }, traces

    source = kova.source("suspend.kova", """
package runtime.effects
extern "C" fn keel_coro_yield()
fn middle() { unsafe { keel_coro_yield() } }
@no_suspend
@no_sanitize
fn outer() { middle() }
""")
    records, _ = ndjson(kova.run("check", "--format=agent", source, status=1))
    effect = next(record for record in records if record["code"] == "E0922")
    assert effect["callee"] == "middle" and " -> " not in effect["msg"], effect


if __name__ == "__main__":
    args = sys.argv[1:] or [os.environ.get("KOVA_BIN", "")]
    if len(args) != 1 or not args[0]:
        raise SystemExit(__doc__)
    binary = Path(args[0]).resolve(strict=True)
    subprocess.run([binary, "test", "tests/cli/agent_decoder_test.kova"],
                   cwd=CONFORMANCE.parents[1], check=True, timeout=240)
    with tempfile.TemporaryDirectory(prefix="agent-") as directory:
        kova = Compiler(binary, Path(directory))
        test_native_messages(kova)
        test_capping_and_pages(kova)
        test_exact_deduplication(kova)
        test_selection_and_warnings(kova)
        test_lint_warnings(kova)
        test_reason_groups(kova)
        test_reason_and_origin(kova)
        test_check_json_bytes(kova)
        test_entry_points(kova)
        test_structured_project_tests(kova)
        test_watch_and_driver_failures(kova)
        test_hir_notes(kova)
        test_explain_and_trace(kova)
    print("Agent diagnostic CLI regression tests passed")
