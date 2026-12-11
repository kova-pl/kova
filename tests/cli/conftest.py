"""Shared compiler fixture for CLI modules with standalone entry points."""

import os
from pathlib import Path

import pytest

from test_diag_agent_format import Compiler


@pytest.fixture
def kova(tmp_path):
    return Compiler(Path(os.environ["KOVA_BIN"]).resolve(strict=True), tmp_path)
