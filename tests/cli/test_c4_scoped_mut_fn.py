"""Run with KOVA_BIN pointing at the Stage-1 compiler."""

import json
import os
from pathlib import Path

import pytest

from test_diag_agent_format import Compiler


@pytest.fixture
def kova(tmp_path):
    return Compiler(Path(os.environ["KOVA_BIN"]).resolve(), tmp_path)


def test_metadata_round_trip(kova):
    (kova.directory / "producer").mkdir()
    library = kova.source("producer/c4_api.keel", """package c4_api
pub struct Item {
    pub count: i64,
    pub padding: [1024]i64,
}
pub fn visit(callback: fn(mut Item, i64) -> i64) -> i64 {
    let mut item = Item { count: 2, padding: [0; 1024] }
    let result = callback(mut item, 3)
    assert_eq(item.count, 5)
    return result
}
""")
    raw = kova.run("check", library, "--emit-bmeta").stdout
    document = json.loads(raw)
    summary = document["summary"]
    [signature] = summary["fns"]
    assert signature["params"] == ["@no_suspend fn(mut Item,i64)->i64"]
    assert signature["scoped_mut_cb_mask"] == [1]
    assert "scoped_mut_callbacks_v2" in summary["required_features"]

    metadata = kova.directory / "c4_api.bmeta"
    metadata.write_bytes(raw)
    consumer = kova.source("consumer.keel", """package c4_consumer
import c4_api.{visit}
fn main() -> i64 {
    assert_eq(visit(|item, delta| {
        item.count += delta
        return item.count
    }), 5)
    return 0
}
""")
    kova.run("check", consumer)
    kova.run("build", library, "--emit-obj", "--export-only", "-o", "c4_api.o")
    kova.run("run", consumer, "--link-lib=c4_api.o")

    negative = kova.source("negative.keel", """package c4_consumer
import c4_api.{visit}
fn may_suspend() -> i64 { return 0 }
fn main() -> i64 { return visit(|item, delta| may_suspend()) }
""")
    assert any(d["code"] == "E0943" for d in kova.diagnostics(negative))
    signature["scoped_mut_cb_mask"] = [0]
    metadata.write_text(json.dumps(document), encoding="utf-8")
    assert any(d["code"] == "E0891" for d in kova.diagnostics(consumer))
