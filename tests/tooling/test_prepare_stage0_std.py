"""Seed staging works on hosts without permission to create symlinks."""

from pathlib import Path
import runpy

import pytest


SCRIPT = Path(__file__).resolve().parents[2] / "cmake" / "prepare_stage0_std.py"


@pytest.mark.parametrize("is_directory", [False, True], ids=["file", "directory"])
def test_link_source_copy_fallback(tmp_path, monkeypatch, is_directory):
    link_source = runpy.run_path(str(SCRIPT))["link_source"]
    source = tmp_path / ("runtime" if is_directory else "arch.kova")
    destination = tmp_path / "staged"
    contents = b"package rt.arch\n"
    if is_directory:
        source.mkdir()
        (source / "arch.kova").write_bytes(contents)
    else:
        source.write_bytes(contents)

    def symlink_denied(self, target, target_is_directory=False):
        assert target_is_directory == is_directory
        raise OSError("symlink creation is unavailable")

    monkeypatch.setattr(Path, "symlink_to", symlink_denied)
    link_source(source, destination)

    assert not destination.is_symlink()
    copied = destination / "arch.kova" if is_directory else destination
    assert copied.read_bytes() == contents
