#!/usr/bin/env bash
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
root="$(cd "$here/../../.." && pwd -P)"
mode="${1:-both}"

if [[ "$mode" != bootstrap && "$mode" != standard && "$mode" != both ]]; then
    echo "usage: $0 [bootstrap|standard|both]" >&2
    exit 2
fi

resolve_compiler() {
    local value="$1"
    if [[ "$value" == */* ]]; then
        [[ -x "$value" ]] || return 1
        printf '%s\n' "$value"
        return 0
    fi

    local found
    found="$(command -v "$value" 2>/dev/null)" || return 1
    printf '%s\n' "$found"
}

if [[ -n "${KEELC:-}" ]]; then
    if ! compiler="$(resolve_compiler "$KEELC")"; then
        echo "error: KEELC is not an executable compiler: $KEELC" >&2
        exit 1
    fi
else
    suffix=""
    case "$(uname -s)" in
        Darwin) preset="macos-arm64" ;;
        Linux) preset="linux-x64" ;;
        MINGW*|MSYS*|CYGWIN*) preset="windows-x64"; suffix=".exe" ;;
        *) preset="" ;;
    esac

    compiler=""
    candidates=("$root/build/keelc")
    if [[ -n "$preset" ]]; then
        candidates+=(
            "$root/build/$preset-release/keelc$suffix"
            "$root/build/$preset-debug/keelc$suffix"
        )
    fi
    for candidate in "${candidates[@]}"; do
        if [[ -x "$candidate" ]]; then
            compiler="$candidate"
            break
        fi
    done
    if [[ -z "$compiler" ]]; then
        echo "error: no checkout keelc found under $root/build" >&2
        echo "build the compiler or set KEELC to an executable compiler" >&2
        exit 1
    fi
fi

work="$(mktemp -d "${TMPDIR:-/tmp}/dwu-001.XXXXXXXX")"
trap 'rm -rf -- "$work"' EXIT
export TMPDIR="$work"
cd "$work"

if [[ "$mode" == bootstrap || "$mode" == both ]]; then
    mkdir bootstrap
    cp "$root"/std/semver/kernel/*.keel "$here"/bootstrap.keel "$here"/*_cases.keel bootstrap/
    "$compiler" test bootstrap/bootstrap.keel
fi

if [[ "$mode" == standard || "$mode" == both ]]; then
    mkdir standard toolchain
    mkdir toolchain/bin
    ln -s "$root/std" toolchain/std
    staged_compiler="toolchain/bin/$(basename "$compiler")"
    cp "$compiler" "$staged_compiler"
    cp "$here"/standard.keel "$here"/*_cases.keel standard/
    "$staged_compiler" test standard/standard.keel
fi
