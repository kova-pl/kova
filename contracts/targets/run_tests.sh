#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
export PYTHONDONTWRITEBYTECODE=1
export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"

python3 "$ROOT/verify.py" --verbose
python3 -m unittest discover -s "$ROOT/tests" -p 'test_*.py'
