"""Deterministic offline auditing for Kovar workspace locks."""

import sys
from pathlib import Path

# The compiler's standalone authority package lives under this source root.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "compiler/package-authority"))
