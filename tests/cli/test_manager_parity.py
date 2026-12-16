"""Check the same source in an application and the compiler distribution."""
import pytest

from bundled_sdk import stage_sdk
from test_diag_agent_format import Compiler


@pytest.fixture
def consumers(kova, tmp_path, monkeypatch):
    binary, std, env = stage_sdk(kova.executable, tmp_path)
    root = std.parent
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("KEEL_FRONTEND_CACHE", "0")
    for directory in (root / "compiler", root / "app"):
        directory.mkdir()
    return Compiler(binary, root / "compiler"), Compiler(binary, root / "app")


def test_source_location_does_not_grant_raw_views(consumers):
    for driver in consumers:
        path = driver.source("input.kova", """package kova_stage1
fn head(xs: []u8) -> u8 { return xs[0] }
""")
        driver.run("check", path)
        path = driver.source("borrow.kova", """package kova_stage1
fn leak(xs: []u8) -> Option[[]u8] { return Some(xs) }
""")
        assert [d["code"] for d in driver.diagnostics(path)] == ["E0712"], driver.directory
