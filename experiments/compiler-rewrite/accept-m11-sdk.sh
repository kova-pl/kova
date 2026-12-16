#!/usr/bin/env bash
# Use a paired checkout compiler, runtime and SDK. Never resolve kova from PATH.
set -euo pipefail
cd "$(dirname "$0")/../.."
exec python3 tests/v051_sdk/run.py "${KOVA_BIN:-$PWD/build/kova}" "$@"
