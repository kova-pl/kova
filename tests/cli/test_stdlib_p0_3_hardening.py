"""Check ownership diagnostics with KOVA_BIN set to a staged Stage-1 compiler."""

import os
from pathlib import Path

import pytest

from test_diag_agent_format import Compiler
from bundled_sdk import stage_sdk


TOKENS = [
    ("ExternalBufferCapsule", "std.sys.verified_frame",
     "ExternalBufferCapsule.import_immutable(1, 64, false) catch { return 1 }"),
    ("PageLease", "std.sys.mmap",
     "PageLease.map_readonly_checked(1, 4096, 4096, false) catch { return 1 }"),
    ("SuspendFrameCancelLedger", "std.sys.mmap",
     "SuspendFrameCancelLedger.new(1, true)"),
]


@pytest.mark.parametrize("type_name,module,constructor", TOKENS, ids=[token[0] for token in TOKENS])
@pytest.mark.parametrize("mode,code", [("copy", "E0713"), ("lost", "E0709"), ("moved", "E0208")])
def test_authorization_token_ownership(tmp_path, type_name, module, constructor, mode, code, monkeypatch):
    binary, std, env = stage_sdk(Path(os.environ["KOVA_BIN"]).resolve(), tmp_path)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    kova = Compiler(binary, std)
    if mode == "copy":
        body = ["    let duplicate = token", "    token.destroy()", "    duplicate.destroy()"]
        line, column, expression = 5, 21, "token"
    elif mode == "lost":
        body = []
        line, column, expression = 5, 5, "return"
    else:
        consume = {
            "ExternalBufferCapsule": ["    let released = token.release_once() catch { return 1 }"],
            "PageLease": [
                "    let (move successor, outcome) = token.finalize_unmap_once()",
                "    successor.destroy()",
                "    let _ = outcome catch { false }",
            ],
            "SuspendFrameCancelLedger": ["    token.destroy()"],
        }
        body = consume[type_name] + ["    token.destroy()"]
        line, column, expression = 4 + len(body), 5, "token"
    text = "\n".join([
        f"import {module}.{{{type_name}}}", "", "fn main() -> i64 {",
        f"    let token = {constructor}", *body, "    return 0", "}", "",
    ])
    source = kova.source("consumer.kova", text)
    diagnostics = kova.diagnostics(source)
    # A single diagnostic rules out accidental syntax/type failures masking the
    # ownership failure. Check the exact offending token and its complete span.
    assert len(diagnostics) == 1, diagnostics
    diagnostic = diagnostics[0]
    assert diagnostic["code"] == code, diagnostic
    assert "`token`" in diagnostic["message"], diagnostic
    assert Path(diagnostic["file"]).name == source, diagnostic
    assert (diagnostic["line"], diagnostic["col"]) == (line, column), diagnostic
    assert (diagnostic["end_line"], diagnostic["end_col"]) == (line, column + len(expression)), diagnostic
    assert text.splitlines()[line - 1][column - 1:column - 1 + len(expression)] == expression


def test_optimized_front_removals(tmp_path):
    kova = Compiler(Path(os.environ["KOVA_BIN"]).resolve(), tmp_path)
    source = Path(__file__).resolve().parents[1] / "conformance" / "stdlib_p0_3_a0_baseline.kova"
    output = kova.run("run", source, "--opt=3").stdout.decode()
    elapsed = next(line for line in output.splitlines() if line.startswith("front_remove_ns="))
    assert 0 <= int(elapsed.split("=", 1)[1]) < 10_000_000, output


@pytest.mark.parametrize("entry", ["decode", "from_string"])
def test_json_cursor_rejects_suspending_reader(tmp_path, entry):
    kova = Compiler(Path(os.environ["KOVA_BIN"]).resolve(), tmp_path)
    source = kova.source("cursor_callback.kova", f"""
import std.json
extern "C" fn keel_coro_yield()
fn read(cursor: JsonCursor) -> Result[i64, JsonDecodeErr] {{
    unsafe {{ keel_coro_yield() }}
    return cursor.read_i64()
}}
fn main() -> i64 {{
    let value = {entry}[i64]("42", read) catch {{ return 1 }}
    return value - 42
}}
""")
    errors = kova.diagnostics(source)
    assert [error["code"] for error in errors] == ["E0729"], errors
