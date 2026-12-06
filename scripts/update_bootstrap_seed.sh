#!/usr/bin/env bash
# Roll the seed forward from the configured build and verify the new seed cold.
set -euo pipefail
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
exec bash "$ROOT_DIR/scripts/extract_bootstrap_seed.sh" "$@"
