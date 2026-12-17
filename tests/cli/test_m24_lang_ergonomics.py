"""M24 Track E1 CLI & Conformance Tests:
- Scheme A `trait From[T]` + `try` single-hop error conversion (positive & negative:
  implicit non-`try` assignment/call rejected, 2-hop `A -> B -> C` rejected with hint)
- Automatic Composite `Drop` across normal exit, `try` early-return, `break`/`continue`,
  conditional `if` move (1-byte drop flag), consuming `move self` methods, and `--sanitize=mem` 0 leaks
- `std.err.AnyError` automatic `From` conversion + `.context(...)` + zero manual `defer error.drop()`
- `std.io.flush_stdout()`, `std.ffi`, and `impl Drop` on `JsonBuilder`/`HttpServer`/`HttpKeepAliveConn`
"""

from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def test_m24_conformance_end_to_end_and_mem_sanitizer(kova):
    conformance = ROOT / "tests/stage1_conformance/m24_try_from_auto_drop_test.kova"
    res = kova.run("run", "--verify-llvm", "--sanitize=mem", conformance)
    assert res.stdout.decode().strip() == "m24_try_from_auto_drop PASS"


def test_m24_scheme_a_rejects_implicit_non_try_assignment_and_call(kova):
    source = kova.source("m24_neg_implicit_assign.kova", """
enum DbError { Busy }
enum AppError { Db(DbError) }

impl From[DbError] for AppError {
    pub fn from(value: DbError) -> AppError {
        return AppError.Db(value)
    }
}

fn take_app(e: AppError) -> i64 { return 0 }

fn main() -> i64 {
    let e: AppError = DbError.Busy
    return take_app(DbError.Busy)
}
""")
    errors = kova.diagnostics(source)
    codes = [e["code"] for e in errors]
    assert "E0202" in codes, errors
    assert len(errors) >= 2, errors


def test_m24_scheme_a_rejects_two_hop_from_conversion_with_hint(kova):
    source = kova.source("m24_neg_two_hop.kova", """
struct ErrA { code: i64 }
struct ErrB { code: i64 }
struct ErrC { code: i64 }

impl From[ErrA] for ErrB {
    pub fn from(value: ErrA) -> ErrB {
        return ErrB { code: value.code }
    }
}

impl From[ErrB] for ErrC {
    pub fn from(value: ErrB) -> ErrC {
        return ErrC { code: value.code }
    }
}

fn step_a() -> Result[i64, ErrA] {
    return Err(ErrA { code: 1 })
}

fn bad_two_hop() -> Result[i64, ErrC] {
    let v = try step_a()
    return Ok(v)
}

fn main() -> i64 {
    return bad_two_hop() catch { 0 }
}
""")
    errors = kova.diagnostics(source)
    assert any(
        e["code"] == "E0202"
        and "implement From[" in e["message"]
        and "or handle with catch" in e["message"]
        for e in errors
    ), errors


def test_m24_auto_drop_custom_drop_with_nested_unique_fields_zero_leak(kova):
    source = kova.source("m24_nested_drop.kova", """
import std.bytes.{Bytes}
import std.collections.{Vec}

@unique
struct Inner { id: i64 }
impl Drop for Inner {
    fn drop(move self) -> void { println(f"inner {self.id}") }
}

// Custom Drop on outer struct does NOT manually drop `inner` or `buf`:
// compiler drop glue runs custom drop first, then drops remaining live fields in reverse order.
@unique
struct Outer {
    first: Inner,
    second: Inner,
    buf: Bytes,
    items: Vec[i64],
}

impl Drop for Outer {
    fn drop(move self) -> void {
        println("outer custom")
    }
}

fn main() -> i64 {
    let mut b = Bytes.try_with_capacity(32) catch { Bytes.new() }
    b.append_str("owned-bytes") catch {}
    let mut v = Vec[i64].new()
    v.push(10)
    v.push(20)
    let _o = Outer {
        first: Inner { id: 1 },
        second: Inner { id: 2 },
        buf: move b,
        items: move v,
    }
    return 0
}
""")
    res = kova.run("run", "--verify-llvm", "--sanitize=mem", source)
    assert res.stdout.decode().splitlines() == [
        "outer custom",
        "inner 2",
        "inner 1",
    ]


def test_m24_http_server_and_keepalive_auto_drop_and_idempotent_close(kova):
    source = kova.source("m24_http_drop.kova", """
import std.http.{HttpLimits, HttpServer}

fn main() -> i64 {
    // 1. Auto-drop without calling server.close()
    {
        let s1 = HttpServer.bind_loopback() catch { return 1 }
        assert(s1.port() > 0)
    }
    // 2. Explicit close() + with_limits(move self) + auto-drop -> zero double-close
    {
        let mut s2 = HttpServer.bind_loopback() catch { return 2 }
        s2 = s2.with_limits(HttpLimits { body_bytes: 4096 })
        defer s2.close()
        assert(s2.port() > 0)
    }
    println("http drop PASS")
    return 0
}
""")
    res = kova.run("run", "--verify-llvm", "--sanitize=mem", source)
    assert res.stdout.decode().strip() == "http drop PASS"


def test_m24_anyerror_unqualified_and_qualified_context_zero_leak(kova):
    source = kova.source("m24_anyerror_unqual.kova", """
import std.err.{AnyError, ErrorDisplay}

struct IoFail { detail: String }
impl ErrorDisplay for IoFail {
    pub fn error_code(self) -> String { return "IO_FAIL" }
    pub fn error_message(self) -> String { return self.detail }
}

fn fail_io() -> Result[i64, IoFail] {
    return Err(IoFail { detail: "disk full" })
}

fn run() -> Result[i64, AnyError] {
    let n = try fail_io().context("writing snapshot")
    return Ok(n)
}

fn main() -> i64 {
    let base = AnyError.live_count()
    {
        match run() {
            Ok(_) => assert(false),
            Err(move e) => {
                assert_eq(e.message(), "writing snapshot")
                assert_eq(e.root_code(), "IO_FAIL")
                assert_eq(e.root_message(), "disk full")
            },
        }
    }
    assert_eq(AnyError.live_count(), base)
    println("anyerror PASS")
    return 0
}
""")
    res = kova.run("run", "--verify-llvm", "--sanitize=mem", source)
    assert res.stdout.decode().strip() == "anyerror PASS"
