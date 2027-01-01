"""M5. Exercise conditional effects at the SDK/application boundary."""

import pytest

from bundled_sdk import stage_sdk
from test_diag_agent_format import Compiler


@pytest.fixture
def consumer(kova, monkeypatch):
    binary, std, env = stage_sdk(kova.executable, kova.directory)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return Compiler(binary, kova.directory), std / "effect_probe.kova"


def program(consumer, call, body, *, arity=2, preamble=""):
    compiler, module = consumer
    params = "".join(f"n{i}: i64, " for i in range(arity - 1))
    module.write_text(f"""package std.effect_probe
@effects_of(action)
pub fn apply({params}action: fn(i64) -> i64) -> i64 {{ return action(42) }}
""", encoding="utf-8")
    args = "1, " * (arity - 1)
    return compiler.source("main.kova", f"""package demo
import std.effect_probe.{{apply}}
fn target(n: i64) -> i64 {{ {body} }}
{preamble}pub fn caller() -> i64 {{ {call}({args}target) }}
fn main() -> i64 {{ return caller() }}
""")


@pytest.mark.parametrize("call,arity", [
    ("return apply", 1),
    ("let alias = apply; return alias", 2),
    ("let alias = apply; let next = alias; return next", 16),
])
def test_alias_io(consumer, call, arity):
    compiler, _ = consumer
    source = program(consumer, call, 'println("event"); return n', arity=arity)
    errors = compiler.diagnostics(source)
    assert [(e["code"], e["line"]) for e in errors] == [("E0238", 4)], errors
    assert "caller -> target -> println" in errors[0]["message"]
    for body, preamble, output in [
        ("return n", "", b""),
        ('println("event"); return n', "@io\n", b"event\n"),
    ]:
        source = program(consumer, call, body, arity=arity, preamble=preamble)
        compiler.run("check", source)
        assert compiler.run("run", source, status=42).stdout == output


@pytest.mark.parametrize("known_pure", [False, True])
def test_dependent_callback_as_argument(consumer, known_pure):
    compiler, module = consumer
    contract = "@pure " if known_pure else ""
    mark = "@pure\n" if known_pure else ""
    body = "" if known_pure else 'println("event"); '
    module.write_text(f"""package std.effect_probe
@effects_of(action)
pub fn apply(action: {contract}fn(i64) -> i64) -> i64 {{ return action(42) }}
@effects_of(run)
pub fn outer(run: fn({contract}fn(i64) -> i64) -> i64) -> i64 {{ return run(mark) }}
{mark}fn mark(n: i64) -> i64 {{ {body}return n }}
""", encoding="utf-8")
    text = """package demo
import std.effect_probe.{apply, outer}
pub fn caller() -> i64 { return outer(apply) }
fn main() -> i64 { return caller() }
"""
    source = compiler.source("main.kova", text)
    if not known_pure:
        errors = compiler.diagnostics(source)
        assert [(e["code"], e["line"]) for e in errors] == [("E0238", 3)], errors
        source = compiler.source("main.kova", text.replace("pub fn", "@io\npub fn"))
    compiler.run("check", source)
    expected = b"" if known_pure else b"event\n"
    assert compiler.run("run", source, status=42).stdout == expected


@pytest.mark.parametrize("call", ["return apply", "let alias = apply; return alias"])
def test_suspension_through_bridge(consumer, call):
    compiler, module = consumer
    for unsafe in (True, False):
        contract = "" if unsafe else "@no_suspend\n"
        module.write_text(f"""package std.effect_probe
@no_suspend
@effects_of(action)
pub fn apply(action: {contract}fn(i64) -> i64) -> i64 {{ return action(42) }}
""", encoding="utf-8")
        body = "return select { tick_ns(0) => 42 }" if unsafe else "return n"
        source = compiler.source("main.kova", f"""package demo
import std.effect_probe.{{apply}}
{contract}fn target(n: i64) -> i64 {{ {body} }}
fn bridge() -> i64 {{ {call}(target) }}
@no_suspend
pub fn caller() -> i64 {{ return bridge() }}
fn main() -> i64 {{ return caller() }}
""")
        if unsafe:
            errors = compiler.diagnostics(source)
            assert [(e["code"], e["line"]) for e in errors] == [("E0220", 6)], errors
            assert "bridge -> " in errors[0]["message"]
            if call == "return apply":
                assert "target -> select" in errors[0]["message"]
            compiler.run("build", source, "-o", "rejected", status=1)
            assert not (compiler.directory / "rejected").exists()
        else:
            compiler.run("check", source)
            compiler.run("run", source, status=42)


def test_metadata_alias_io(consumer):
    compiler, module = consumer
    provider = module.with_name("provider.kova")
    provider.write_text("""package provider
@effects_of(action)
pub fn apply(action: fn(i64) -> i64) -> i64 { return action(42) }
""", encoding="utf-8")
    raw = compiler.run("check", provider, "--emit-bmeta").stdout
    (compiler.directory / "provider.bmeta").write_bytes(raw)
    provider.unlink()
    for body in ["return n", 'println("event"); return n']:
        source = compiler.source("main.kova", f"""package demo
import provider.{{apply}}
fn target(n: i64) -> i64 {{ {body} }}
pub fn caller() -> i64 {{ let alias = apply; return alias(target) }}
fn main() -> i64 {{ return caller() }}
""")
        if "println" in body:
            errors = compiler.diagnostics(source)
            assert [(e["code"], e["line"]) for e in errors] == [("E0238", 4)], errors
        else:
            compiler.run("check", source)


@pytest.mark.parametrize("call", [
    "return outer(apply)",
    "let alias = apply; return outer(alias)",
    "return apply(((target)))",
    "return apply(get())",
    "return apply(|n| { println(\"event\"); return n })",
])
def test_unused_generic_preserves_callback_io(consumer, call):
    compiler, module = consumer
    module.write_text("""package std.effect_probe
@effects_of(action)
pub fn apply(action: fn(i64) -> i64) -> i64 { return action(42) }
@effects_of(run)
pub fn outer(run: fn(fn(i64) -> i64) -> i64) -> i64 { return run(mark) }
fn mark(n: i64) -> i64 { println("event"); return n }
""", encoding="utf-8")
    text = f"""package demo
import std.effect_probe.{{apply, outer}}
fn target(n: i64) -> i64 {{ println("event"); return n }}
fn get() -> fn(i64) -> i64 {{ return target }}
pub fn unused[T](x: T) -> i64 {{ {call} }}
fn main() -> i64 {{ return 42 }}
"""
    errors = compiler.diagnostics(compiler.source("main.kova", text))
    assert [(e["code"], e["line"]) for e in errors] == [("E0238", 5)], errors
    for safe in ["return apply(|n| n)", "return apply(((identity)))", "return apply(pure_factory())"]:
        positive = text.replace(call, safe) + """
@pure
fn identity(n: i64) -> i64 { return n }
fn pure_factory() -> @pure fn(i64) -> i64 { return identity }
"""
        compiler.run("check", compiler.source("main.kova", positive))


@pytest.mark.parametrize("argument", [
    "((target))",
    "get()",
    "|n| { return select { tick_ns(0) => n } }",
    "|n| { return select biased { tick_ns(0) => n } }",
])
def test_unused_generic_suspension(consumer, argument):
    compiler, module = consumer
    module.write_text("""package std.effect_probe
@no_suspend
@effects_of(action)
pub fn apply(action: fn(i64) -> i64) -> i64 { return action(42) }
""", encoding="utf-8")
    text = f"""package demo
import std.effect_probe.{{apply}}
fn target(n: i64) -> i64 {{ return select {{ tick_ns(0) => n }} }}
fn get() -> fn(i64) -> i64 {{ return target }}
@no_suspend
fn unused[T](x: T) -> i64 {{ return apply({argument}) }}
fn main() -> i64 {{ return 42 }}
"""
    errors = compiler.diagnostics(compiler.source("main.kova", text))
    assert [(e["code"], e["line"]) for e in errors] == [("E0220", 6)], errors
    assert "unused -> " in errors[0]["message"]
    if argument != "get()":
        assert "select" in errors[0]["message"]
    compiler.run("check", compiler.source("main.kova", text.replace(f"apply({argument})", "apply(|n| n)")))


def test_pub_callback_does_not_shadow_imported_specialization_suspend_abi(consumer):
    compiler, module = consumer
    module.write_text("""package std.effect_probe
@effects_of(action)
pub fn apply_gen[T](value: T, action: fn(i64) -> i64) -> i64 {
    let _ = value
    return action(42)
}
""", encoding="utf-8")
    source = compiler.source("main.kova", """package demo
import std.effect_probe.{apply_gen}
pub fn local_pub_cb(action: fn(i64) -> i64) -> i64 { return action(42) }
fn pause_cb(n: i64) -> i64 { return select { tick_ns(0) => n } }
fn main() -> i64 {
    return apply_gen(1, pause_cb)
}
""")
    compiler.run("check", source)
    compiler.run("run", source, status=42)
    compiler.run("run", source, "--release", status=42)
