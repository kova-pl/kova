"""KOV-1596 semantic counterexamples. A parser failure never satisfies a gate."""

import json

import pytest

from bundled_sdk import stage_sdk
from test_diag_agent_format import Compiler


def check(kova, text, error=None, *, frontend=None):
    source = kova.source("probe.kova", text)
    if error is None:
        kova.run("check", source)
    else:
        diagnostics = kova.diagnostics(source)
        assert {d["code"] for d in diagnostics} == {error}, diagnostics
        if frontend is not None:
            assert [(d["line"], d["col"], d["message"]) for d in diagnostics] == [frontend]


GOOD = "return 7"
ALLOC = 'let text = f"{n}"; return n'
WAIT = "return select { tick_ns(0) => 0 }"
IMPURE = "return unrestricted(n)"


@pytest.mark.parametrize("body,error", [(GOOD, None), (ALLOC, "E0219")])
def test_r1_direct_allocation(kova, body, error):
    check(kova, f"""fn helper(n: i64) -> i64 {{ {body} }}
@no_alloc
fn caller() -> i64 {{ return helper(7) }}
""", error)


@pytest.fixture
def bundled(kova, monkeypatch):
    binary, std, env = stage_sdk(kova.executable, kova.directory)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    folder = std / "effect_probe"
    folder.mkdir()
    return Compiler(binary, folder)


@pytest.mark.parametrize("generic", [False, True])
@pytest.mark.parametrize("effect,bad,code", [
    ("no_alloc", ALLOC, "E0219"),
    ("no_suspend", WAIT, "E0220"),
    ("pure", IMPURE, "E0209"),
])
def test_r2_r3_forward_through_unrestricted_body(bundled, generic, effect, bad, code):
    parameter = "[T]" if generic else ""
    ty = "T" if generic else "i64"
    argument = "[i64]" if generic else ""
    for body, error in [(GOOD, None), (bad, code)]:
        # PIR uses the function type for the indirect call ABI. Give the
        # non-suspending control an explicit direct-entry callback type.
        direct = "@no_suspend " if effect == "no_suspend" and not error else ""
        check(bundled, f"""pub fn unrestricted(n: i64) -> i64 {{ return n }}
@{effect}
@effects_of(action)
pub fn apply{parameter}(n: {ty}, action: {direct}fn({ty}) -> i64) -> i64 {{ return action(n) }}
{direct.strip()}
fn target(n: i64) -> i64 {{ {body} }}
fn bridge() -> i64 {{ return apply{argument}(1, target) }}
@{effect}
fn caller() -> i64 {{ return bridge() }}
""", error, frontend=(9, 29, "`@no_suspend` violation: bridge -> target -> select")
              if error == "E0220" else None)


def test_unused_template_suspension(kova):
    check(kova, """@no_suspend
fn unused[T](n: T, action: fn(T) -> i64) -> i64 { return action(n) }
""", "E0220", frontend=(2, 4, "`@no_suspend` violation: unused -> action"))


@pytest.mark.parametrize("assignment", ["cb = wait", "if flag { cb = wait }", ""])
def test_r4_mutable_identity(kova, assignment):
    check(kova, f"""fn wait() -> i64 {{ {WAIT} }}
@no_suspend
fn safe() -> i64 {{ return 1 }}
@no_suspend
fn caller(flag: bool) -> i64 {{
    let mut cb: fn() -> i64 = safe
    {assignment}
    return cb()
}}
""", "E0220")
    check(kova, """@no_suspend
fn safe() -> i64 { return 1 }
@no_suspend
fn caller() -> i64 { let cb = safe; return cb() }
""")


@pytest.mark.parametrize("safe", [True, False])
def test_r5_erased_contract(kova, safe):
    promise = "@no_suspend\n" if safe else ""
    check(kova, f"""trait Work {{
    {promise}    fn run(self) -> i64
}}
@no_suspend
fn call(w: dyn Work) -> i64 {{ return w.run() }}
""", None if safe else "E0886")


@pytest.mark.parametrize("effect,code", [
    ("no_alloc", "E0219"), ("no_suspend", "E0220"), ("pure", "E0209"),
])
def test_r6_foreign_guarantees(kova, effect, code):
    promised_error = "E0238" if effect == "pure" else None
    for promise, error in [("", code), ("@" + effect + "\n", promised_error)]:
        check(kova, f"""{promise}extern "C" fn opaque() -> i64
@{effect}
fn caller() -> i64 {{ return unsafe {{ opaque() }} }}
""", error)


@pytest.mark.parametrize("promise,mode,error", [
    ("@no_suspend\n", "", None), ("", "", "E0988"),
    ("@no_suspend\n", "mut ", "E0988"), ("@no_suspend\n", "move ", "E0988"),
])
def test_r7_contract_call(kova, promise, mode, error):
    text = f"""@pure
{promise}fn valid({mode}n: i64) -> bool {{ return n > 0 }}
@requires(valid(n))
fn checked(mut n: i64) -> i64 {{ return n }}
"""
    check(kova, text, error)
    if not error:
        kova.run("check", "probe.kova", "--emit-analysis=analysis.json")
        functions = json.loads((kova.directory / "analysis.json").read_text())["functions"]
        target = next(fn for fn in functions if fn["name"] == "checked")
        assert target["annotations"][0]["typed_expr"][0] == "call"


@pytest.mark.parametrize("visibility", ["", "pub "])
def test_main_allows_io(kova, visibility):
    source = kova.source("main.kova", visibility + 'fn main() { println("ok") }\n')
    assert kova.run("run", source).stdout == b"ok\n"


@pytest.mark.parametrize("visibility", ["", "pub "])
def test_pure_main_rejects_io(kova, visibility):
    source = kova.source("main.kova", '@pure\n' + visibility + 'fn main() { println("ok") }\n')
    codes = {d["code"] for d in kova.diagnostics(source)}
    assert codes and codes <= {"E0238", "E0209"}


@pytest.mark.parametrize("call", ["main()", "let cb = main; cb()"])
def test_public_main_effects_reach_callers(kova, call):
    check(kova, f"""pub fn caller() {{ {call} }}
pub fn main() {{ println("ok") }}
""", "E0238")
    source = kova.source("probe.kova", f"""@pure
fn caller() {{ {call} }}
pub fn main() {{ println("ok") }}
""")
    codes = {d["code"] for d in kova.diagnostics(source)}
    assert codes and codes <= {"E0238", "E0209"}


@pytest.mark.parametrize("call", ["main()", "let cb = main; cb()"])
@pytest.mark.parametrize("effect,body,error", [
    ("no_alloc", 'let n = 1; let text = f"{n}"', "E0219"),
    ("no_suspend", "let n = select { tick_ns(0) => 0 }", "E0220"),
])
def test_public_main_body_guarantees(kova, call, effect, body, error):
    for statement, expected in [("", None), (body, error)]:
        check(kova, f"""@{effect}
fn caller() {{ {call} }}
pub fn main() {{ {statement} }}
""", expected)


@pytest.mark.parametrize("prefix,contract,error", [
    ("", "", "E0238"), ("@io\n", "", None), ("", "@pure ", None),
])
def test_r8_public_callback(kova, prefix, contract, error):
    check(kova, f"""{prefix}pub fn apply(cb: {contract}fn() -> i64) -> i64 {{ return cb() }}
""", error)


def test_r8_metadata_io(kova):
    source = kova.source("provider.kova", """package provider
@io
pub fn emit() { println("event") }
""")
    metadata = kova.run("check", source, "--emit-bmeta").stdout
    (kova.directory / "provider.bmeta").write_bytes(metadata)
    (kova.directory / source).unlink()
    for prefix, error in [("", "E0238"), ("@io\n", None)]:
        check(kova, f"""package consumer
import provider.{{emit}}
{prefix}pub fn forward() {{ emit() }}
""", error)


@pytest.mark.parametrize("body,error", [("", None), ('println("drop")', "E0238")])
def test_recursive_destructor(kova, body, error):
    check(kova, f"""@unique
struct Item {{ n: i64 }}
impl Drop for Item {{ fn drop(move self) -> void {{ {body} }} }}
struct Outer {{ item: Item }}
pub fn release(move value: Outer) {{ builtin.drop_in_place[Outer](move value) }}
""", error)


@pytest.mark.parametrize("call", ["cb()", "apply(cb)"])
@pytest.mark.parametrize("promise", ["", "@no_suspend "])
def test_forwarded_guard(bundled, call, promise):
    check(bundled, f"""@no_suspend
@effects_of(action)
fn apply(action: fn() -> bool) -> bool {{ return action() }}
@no_suspend
@effects_of(cb)
fn guarded(n: i64, cb: {promise}fn() -> bool) -> i64 {{
    return match n {{ _ if {call} => 1, _ => 0 }}
}}
""", None if promise else "E0845")


@pytest.mark.parametrize("payload,error", [("cb", None), ("make()", "E0238")])
def test_enum_callback_storage(kova, payload, error):
    check(kova, f"""enum Job {{ Run(fn() -> i64) }}
@io
fn make() -> fn() -> i64 {{ println("make"); return target }}
fn target() -> i64 {{ return 1 }}
pub fn store(cb: fn() -> i64) -> Job {{ return Job.Run({payload}) }}
""", error)


@pytest.mark.parametrize("effect,code", [("no_suspend", "E0220"), ("no_alloc", "E0219")])
@pytest.mark.parametrize("guaranteed", [False, True])
def test_generic_callback_contract(kova, effect, code, guaranteed):
    promise = f"@{effect} " if guaranteed else ""
    check(kova, f"""@{effect}
fn local[T](n: T, first:
    @{effect}
    fn(T) -> i64) -> i64 {{
    let mut cb: {promise}fn(T) -> i64 = first
    return cb(n)
}}
""", None if guaranteed else code)
    check(kova, f"""struct Holder[T] {{ action: {promise}fn(T) -> i64 }}
@{effect}
fn field[T](n: T, h: Holder[T]) -> i64 {{ return h.action(n) }}
""", None if guaranteed else code)


@pytest.mark.parametrize("body,error", [
    ("return move value", None),
    ("if flag { return move value }; return move value", None),
    ("if flag { return move value }; return Item { n: 0 }", "E0238"),
    ("return Item { n: 0 }", "E0238"),
])
def test_armed_destructor_paths(kova, body, error):
    check(kova, f"""@unique
struct Item {{ n: i64 }}
impl Drop for Item {{ fn drop(move self) -> void {{ println("drop") }} }}
pub fn pass(move value: Item, flag: bool) -> Item {{ {body} }}
""", error)


@pytest.mark.parametrize("result,error", [
    ("move value", "E0220"),
    ("Item { n: 0 }", "E0220"),
])
def test_suspending_destructor_transfer(kova, result, error):
    # A transfer disarms one caller, but the implementation itself is invalid.
    check(kova, f"""@unique
struct Item {{ n: i64 }}
impl Drop for Item {{ fn drop(move self) -> void {{ let n = select {{ tick_ns(0) => 0 }} }} }}
@no_suspend
fn make() -> Item {{
    let value = Item {{ n: 1 }}
    return {result}
}}
""", error)


@pytest.mark.parametrize("promise", ["", "@no_suspend ", "@no_alloc "])
def test_generic_immutable_callback_identity(kova, promise):
    check(kova, f"""@no_alloc @no_suspend
fn safe() -> i64 {{ return 1 }}
@no_alloc @no_suspend
fn known[T](n: T) -> i64 {{
    let cb: {promise}fn() -> i64 = safe
    return cb()
}}
@no_alloc @no_suspend
fn forwarded[T](n: T, action: @no_alloc @no_suspend fn() -> i64) -> i64 {{
    let cb: {promise}fn() -> i64 = action
    return cb()
}}
""")
