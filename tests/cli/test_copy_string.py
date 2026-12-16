"""The explicit text snapshot must survive its source, and may allocate."""
from pathlib import Path

import pytest


@pytest.mark.parametrize("mode", ["--sanitize=mem", "--opt=2"])
def test_copy_string_destination_owns_bytes(kova, mode):
    fixture = Path(__file__).parents[1] / "conformance" / "text_copy_string.kova"
    source = kova.source(fixture.name, fixture.read_text(encoding="utf-8"))
    kova.run("run", source, "--verify-llvm", mode)


def test_copy_string_not_implicitly_free(kova):
    source = kova.source("noalloc.kova", """
import std.text.{copy_string}

@no_alloc
fn snapshot(s: String) -> String { return copy_string(s) }

fn main() {}
""")
    errors = kova.diagnostics(source)
    assert any(e["code"] == "E0219" and "copy_string" in e["message"] for e in errors), errors
