"""One task may loan several views. It must prove every source independently."""

import os
from pathlib import Path

import pytest

from test_diag_agent_format import Compiler
from tests.v051_baseline.cases import CANCEL, EVENTS, SCOPED


def two_views(source):
    return source.replace("let source = items[..]", """let source = items[..]
        let more: [2]i64 = [0, 22]
        let right = more[..]""").replace("source[1]", "right[1]")


@pytest.mark.parametrize("opt", [0, 2])
@pytest.mark.parametrize("template,expected", [
    (SCOPED, ("read 42", "child released", "drained")),
    (CANCEL, EVENTS),
])
def test_independent_reads_survive_timer_and_drain(tmp_path, opt, template, expected):
    compiler = Compiler(Path(os.environ["KOVA_BIN"]).resolve(), tmp_path)
    text = two_views(template)
    source = compiler.source("views.kova", text)
    compiler.run("check", source)
    run = compiler.run("run", source, "--verify-llvm", f"--opt={opt}", status=42)
    assert tuple(run.stdout.decode().splitlines()) == expected


@pytest.mark.parametrize("old,new", [
    ("let more:", "let mut more:"),
    ("let items:", "let mut items:"),
    ("let right =", "let mut right ="),
    ("let right = more[..]", "let untracked = more[..]\n        let right = untracked"),
    ("wait_for_timer()\n            println", "wait_for_timer()\n            let alias = right\n            println"),
    ("children.spawn", "manager.spawn"),
])
def test_one_valid_capture_cannot_admit_an_unproved_peer(tmp_path, old, new):
    compiler = Compiler(Path(os.environ["KOVA_BIN"]).resolve(), tmp_path)
    text = two_views(SCOPED)
    assert old in text
    errors = compiler.diagnostics(compiler.source("bad.kova", text.replace(old, new)))
    assert any(row["code"] == "E0712" for row in errors), errors
