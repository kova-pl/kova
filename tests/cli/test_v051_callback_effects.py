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


def program(consumer, call, body, *, arity=2, preamble="", promise="", contract=""):
    compiler, module = consumer
    params = "".join(f"n{i}: i64, " for i in range(arity - 1))
    module.write_text(f"""package std.effect_probe
{promise}@effects_of(action)
pub fn apply({params}action: {contract}fn(i64) -> i64) -> i64 {{ return action(42) }}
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
