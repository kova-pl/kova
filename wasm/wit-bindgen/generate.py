#!/usr/bin/env python3
"""Run the WIT binding generator from the repository checkout."""

from pathlib import Path
import sys


sys.dont_write_bytecode = True
SUITE = Path(__file__).resolve().parent
sys.path.insert(0, str(SUITE))

from wit_bindgen.cli import main


if __name__ == "__main__":
    raise SystemExit(main())
