#!/usr/bin/env bash
# M11.6 uses the same build for bootstrap, cross-package tests and the UI.
set -euo pipefail
if [[ $# -ne 2 ]]; then
    echo "Usage: $0 <native-build-directory> <keel-ui-checkout>" >&2
    exit 2
fi
build="$(cd "$1" && pwd -P)"
ui="$(cd "$2" && pwd -P)"
cd "$(dirname "$0")/.."
test -f "$ui/scripts/verify_ui_inbox.py" || {
    echo "Expected an M11.6 UI checkout in $ui" >&2
    exit 2
}
unset KEEL_INSTALLED_ROOT KEEL_SOURCE_ROOT KEEL_STD_DIR KOVA_STD_DIR KEEL_BACKEND_RSP
export KEEL_GLOBAL_CACHE_DIR="$build/ui-compiler-cache"
export KOVA_BIN="$build/kova" KOVA="$build/kova"
bash scripts/verify_manager_bootstrap.sh "$build"
python3 -m pytest -q --tb=short \
    tests/cli/test_{method_associated_bounds,projected_trait_receiver,std_package_provenance}.py \
    tests/cli/test_{domain_payload_paths,domain_factory,sdk_buffer_effects,v2_pipeline,v051_dyn_clients}.py
python3 "$ui/scripts/verify_ui_inbox.py" "$KOVA_BIN"
