"""A fresh owner cannot adopt a vector just because one of its items was read."""

import pytest


SOURCE = """import std.mem.{ArenaMgr, ByteSize}
import std.collections.{Vec}

struct Job { arena: ArenaMgr }
fn create(width: i64) -> Result[Job, i64] {
    if width < 1 { return Err(1) }
    return Ok(Job { arena: ArenaMgr.new(ByteSize.b(4096)) })
}

fn run(move values: Vec[i64]) -> Result[i64, i64] {
    let job = create(values.index_get(0))?
    job.arena.destroy()
    return Ok(values.index_get(0))
}

fn main() -> i64 {
    let mut v = Vec[i64].new()
    v.push(42)
    return run(move v) catch { 1 }
}
"""


@pytest.mark.parametrize("suffix", ["?", " catch e { return Err(e) }"])
def test_scalar_arg_is_not_an_owner(kova, suffix):
    body = SOURCE.replace("))?", "))" + suffix)
    source = kova.source("factory.kova", body)
    kova.run("run", "--verify-llvm", "--sanitize=mem", source, status=42)


@pytest.mark.parametrize("suffix", ["?", " catch e { return Err(e) }"])
def test_fresh_nested_owner_still_retires(kova, suffix):
    body = SOURCE.replace("))?", "))" + suffix).replace(
        "return Ok(values.index_get(0))", "return Ok(job.arena.limit_bytes())"
    )
    errors = kova.diagnostics(kova.source("stale.kova", body))
    assert {error["code"] for error in errors} == {"E0707"}, errors
    assert any("limit_bytes" in body.splitlines()[error["line"] - 1] for error in errors)
