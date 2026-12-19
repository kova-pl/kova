"""Scoped moves share the manager's admission, rejection and ownership rules."""
from pathlib import Path

import pytest

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures/m117/scoped_transfer.kova"


@pytest.mark.parametrize("level", ["--opt=0", "--opt=2"])
def test_scope_owns_both_accepted_and_rejected_environments(kova, level):
    result = kova.run("run", FIXTURE, "--verify-llvm", level)
    assert result.stdout.splitlines() == [
        b"released 8", b"released 7", b"released 42", b"ran"
    ]


@pytest.mark.parametrize("owner", ["first", "second", "third"])
def test_move_is_final_before_scope_admission(kova, owner):
    source = FIXTURE.read_text().replace("assert(mgr.join", f"{owner}.drop()\n    assert(mgr.join")
    errors = kova.diagnostics(kova.source("consumed.kova", source))
    assert {e["code"] for e in errors} == {"E0208"}, errors
