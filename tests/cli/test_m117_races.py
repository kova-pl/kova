"""User-visible cancellation and ownership ordering on native task managers."""
import os
from pathlib import Path
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
FIXTURES = ROOT / "tests/fixtures/m117_races"
ROUNDS = 16


def run_fixture(name, mode):
    result = subprocess.run(
        [KOVA, "run", FIXTURES / (name + ".kova"), "--verify-llvm", mode],
        cwd=ROOT, capture_output=True, text=True, timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout.splitlines()


@pytest.mark.parametrize("mode", ["--opt=2", "--sanitize=mem"])
def test_manager_rejection_and_inherited_cancellation(mode):
    expected = []
    for i in range(ROUNDS):
        base = 3 * i
        expected.extend([f"drop {base + 1}", "full", f"drop {base + 2}", "closed",
                         f"drop {base}", "drained"])
    assert run_fixture("manager", mode) == expected


@pytest.mark.parametrize("mode", ["--opt=2", "--sanitize=mem"])
def test_scope_rejection_and_cancellation_before_entry(mode):
    expected = []
    for i in range(ROUNDS):
        base = 4 * i
        expected.extend([f"drop {base + 1}", "full", f"drop {base + 2}", "closed",
                         "canceled", f"drop {base}", "drained", f"drop {base + 3}", "refused"])
    assert run_fixture("scope", mode) == expected


def test_pre_entry_cancellation_also_skips_nonconsuming_bodies():
    assert run_fixture("plain", "--sanitize=mem") == ["drained"]


@pytest.mark.parametrize("mode", ["--opt=2", "--sanitize=mem"])
def test_nested_scopes_wait_for_child_defer_and_drop(mode):
    expected = []
    for i in range(ROUNDS):
        expected.extend(["child entered", "release", "child resumed", "child defer",
                         f"drop {2 * i + 1}", "parent joined child", "parent defer",
                         f"drop {2 * i}", "both joined"])
    assert run_fixture("nested", mode) == expected


@pytest.mark.skipif(os.name == "nt", reason="fixture counts file descriptors with fcntl")
def test_canceled_http_peer_retires_registration_and_socket():
    assert run_fixture("http_peer", "--sanitize=mem") == ["drained"]


def test_http_handler_requires_transferable_state(tmp_path):
    source = (FIXTURES / "http_peer.kova").read_text()
    bound = tmp_path / "bound.kova"
    bound.write_text(source.replace("struct Handler", "@thread_bound\nstruct Handler"))
    result = subprocess.run(
        [KOVA, "check", bound], cwd=ROOT, capture_output=True, text=True, timeout=180,
    )
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert "E0905" in output or "E0210" in output, output
    assert "Handler" in output and "Send" in output, output
