#!/usr/bin/env bash
set -euo pipefail

suite=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
exec python3 -B "$suite/run_all.py" "$@"
