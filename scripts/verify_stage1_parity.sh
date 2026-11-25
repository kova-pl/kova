#!/usr/bin/env bash
set -euo pipefail
shopt -s nullglob

usage() {
    printf 'Usage: bash %s <build_dir> [--gate=step12|all] [--stage0-only]\n' "${0##*/}"
}

if [[ ${1:-} == -h || ${1:-} == --help ]]; then
    usage
    exit 0
fi
if [[ -z ${1:-} || $1 == -* ]]; then
    usage >&2
    exit 2
fi

build_arg=$1
shift
gate=step12
stage0_only=false
for arg in "$@"; do
    case "$arg" in
        --gate=step12|--gate=all) gate=${arg#--gate=} ;;
        --stage0-only) stage0_only=true ;;
        *) usage >&2; exit 2 ;;
    esac
done

root_dir="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
if ! build_dir="$(CDPATH= cd -- "$build_arg" && pwd -P)"; then
    exit 2
fi
stage0="$build_dir/keelc"
stage1="$build_dir/keelc-stage1"
fixtures="$root_dir/tests/stage1_conformance"
examples="$root_dir/examples"

require_compiler() {
    local compiler=$1 attempt
    for attempt in 1 2 3 4 5; do
        if [[ -f $compiler && -x $compiler ]]; then
            return
        fi
        sleep 1
    done
    if [[ ! -f $compiler || ! -x $compiler ]]; then
        printf 'Missing executable %s\n' "$compiler" >&2
        exit 2
    fi
}

require_compiler "$stage0"
if ! $stage0_only; then
    require_compiler "$stage1"
fi

# Stage-0 writes fixed-name build artifacts in the current directory.
temp_dir="$(CDPATH= cd -- "${TMPDIR:-/tmp}" && pwd -P)"
work_dir="$(mktemp -d "$temp_dir/keel-stage1-parity.XXXXXXXX")"
trap 'rm -rf -- "$work_dir"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
cd -- "$work_dir"

has_span_diagnostic() {
    local code=$1 stderr=$2
    grep -Fq "error[$code]" "$stderr" &&
        grep -Eq '\.keel:[1-9][0-9]*:[1-9][0-9]*(:|$)' "$stderr"
}

total=0
failures=0
verify() {
    local command=$1 source=$2 expected=$3 code=${4:-}
    local label="${source#"$root_dir"/}" status0=0 status1=0 failed=0 stderr
    ((total += 1))

    if [[ ! -f $source ]]; then
        printf 'FAIL %s %s (source missing)\n' "$command" "$label" >&2
        ((failures += 1))
        return
    fi

    "$stage0" "$command" "$source" >stage0.stdout 2>stage0.stderr || status0=$?
    if ((status0 != expected)); then
        printf '  Stage-0 exit %d, expected %d\n' "$status0" "$expected" >&2
        failed=1
    elif [[ -n $code ]] && ! has_span_diagnostic "$code" stage0.stderr; then
        printf '  Stage-0 missing diagnostic %s with a source span\n' "$code" >&2
        failed=1
    fi

    if ! $stage0_only; then
        "$stage1" "$command" "$source" >stage1.stdout 2>stage1.stderr || status1=$?
        if ((status1 != status0)); then
            printf '  Exit mismatch (Stage-0 %d, Stage-1 %d)\n' "$status0" "$status1" >&2
            failed=1
        elif [[ -n $code ]] && ! has_span_diagnostic "$code" stage1.stderr; then
            printf '  Stage-1 missing diagnostic %s with a source span\n' "$code" >&2
            failed=1
        fi
        if ! cmp -s stage0.stdout stage1.stdout; then
            printf '  Stdout mismatch\n' >&2
            diff -u -L Stage-0 -L Stage-1 stage0.stdout stage1.stdout >&2 || true
            failed=1
        fi
    fi

    if ((failed)); then
        printf 'FAIL %s %s\n' "$command" "$label" >&2
        for stderr in stage0.stderr stage1.stderr; do
            if [[ -s $stderr ]]; then
                printf '  %s\n' "$stderr" >&2
                cat -- "$stderr" >&2
            fi
        done
        ((failures += 1))
    else
        printf 'PASS %s %s\n' "$command" "$label"
    fi
}

if $stage0_only || [[ $gate == all ]]; then
    positives=(
        "$fixtures"/pos_*.keel
        "$fixtures"/pos_*/main.keel
        "$examples"/*.keel
        "$examples/multifile_app/main.keel"
        "$root_dir/std/std_test.keel"
    )
else
    positives=(
        "$fixtures/pos_import_diamond/main.keel"
        "$fixtures/pos_structs.keel"
        "$fixtures/pos_enum_match.keel"
        "$examples/hello.keel"
        "$examples/ffi_demo.keel"
        "$examples/test_suite_demo.keel"
    )
fi

for source in "${positives[@]}"; do
    case "$source" in
        "$examples/test_suite_demo.keel") verify test "$source" 0 ;;
        *) verify run "$source" 0 ;;
    esac
done

verify check "$fixtures/neg_import_cycle/a.keel" 1 E0150
for source in "$fixtures"/neg_*.keel; do
    case "${source##*/}" in
        neg_sema_immut.keel) verify check "$source" 1 E0203 ;;
        neg_sema_undef.keel) verify check "$source" 1 E0201 ;;
        neg_sema_type.keel) verify check "$source" 1 E0202 ;;
        *) verify check "$source" 1 ;;
    esac
done

if ! $stage0_only; then
    mkdir -- 'path with spaces'
    cp -- "$examples/hello.keel" "$examples/test_suite_demo.keel" 'path with spaces/'
    verify check 'path with spaces/hello.keel' 0
    verify run 'path with spaces/hello.keel' 0
    verify test 'path with spaces/test_suite_demo.keel' 0
fi

printf '%d/%d cases passed\n' "$((total - failures))" "$total"
((failures == 0))
