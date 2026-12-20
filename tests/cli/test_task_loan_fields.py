"""Read projections must resolve the selected array, not its siblings."""

import os
from pathlib import Path

import pytest

from test_diag_agent_format import Compiler
from tests.v051_baseline.cases import SCOPED


FIELDS = SCOPED.replace("fn main()", """@thread_bound
struct UiAffine { n: i64 }
struct LoanRow[T] { left: [2]T, right: [2]T }
struct LoanTable { row: LoanRow[i64], local: [1]UiAffine }
fn main()""").replace("""let items: [2]i64 = [20, 22]
    let source = items[..]""", """let table = LoanTable {
        row: LoanRow[i64] { left: [20, 0], right: [0, 22] },
        local: [UiAffine { n: 13 }],
    }
    let source = table.row.left[..]
    let right = table.row.right[0..2]""").replace("source[1]", "right[1]")


@pytest.mark.parametrize("opt", [0, 2])
def test_distinct_readonly_fields_keep_independent_origins(tmp_path, opt):
    compiler = Compiler(Path(os.environ["KOVA_BIN"]).resolve(), tmp_path)
    name = compiler.source("fields.kova", FIELDS)
    compiler.run("check", name)
    result = compiler.run("run", name, "--verify-llvm", f"--opt={opt}", status=42)
    assert result.stdout.splitlines() == [b"read 42", b"child released", b"drained"]


@pytest.mark.parametrize("source,code", [
    (FIELDS.replace("let table", "let mut table"), "E0712"),
    (FIELDS.replace("table.row.right[0..2]", "table.local[..]").replace("right[1]", "right[0].n"), "E0905"),
    (FIELDS.replace("table.row.right[0..2]", "if true { table.row.right[..] } else { table.row.left[..] }"), "E0712"),
])
def test_projected_read_requires_stable_sync_source(tmp_path, source, code):
    compiler = Compiler(Path(os.environ["KOVA_BIN"]).resolve(), tmp_path)
    errors = compiler.diagnostics(compiler.source("bad_field.kova", source))
    assert any(row["code"] == code for row in errors), errors
