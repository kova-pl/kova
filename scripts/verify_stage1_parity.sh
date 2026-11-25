#!/usr/bin/env bash
set -euo pipefail
shopt -s nullglob

usage() {
    printf 'Usage: bash %s <build_dir> [--gate=step12|all|stage1-core|issue3|issue4|issue5] [--stage0-only]\n' "${0##*/}"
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
        --gate=step12|--gate=all|--gate=stage1-core|--gate=issue3|--gate=issue4|--gate=issue5)
            gate=${arg#--gate=}
            ;;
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

case "$gate" in
    step12|all)
        require_compiler "$stage0"
        if ! $stage0_only; then
            require_compiler "$stage1"
        fi
        ;;
    *)
        if $stage0_only; then
            printf '%s requires Stage-1 and cannot be combined with --stage0-only\n' "--gate=$gate" >&2
            exit 2
        fi
        require_compiler "$stage0"
        require_compiler "$stage1"
        ;;
esac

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

verify_stage1() {
    local command=$1 source="$fixtures/$2" code=${3:-} message=${4:-}
    local label="${source#"$root_dir"/}" expected_stdout="${source%.keel}.stdout"
    local status=0 failed=0
    ((total += 1))

    if [[ ! -f $source ]]; then
        printf 'FAIL %s %s (source missing)\n' "$command" "$label" >&2
        ((failures += 1))
        return
    fi

    "$stage1" "$command" "$source" >stage1.stdout 2>stage1.stderr || status=$?
    if [[ $command == run ]]; then
        if ((status != 0)); then
            printf '  Stage-1 exit %d, expected 0\n' "$status" >&2
            failed=1
        elif [[ ! -f $expected_stdout ]]; then
            printf '  Expected stdout file missing: %s\n' "$expected_stdout" >&2
            failed=1
        elif ! cmp -s "$expected_stdout" stage1.stdout; then
            printf '  Stage-1 stdout mismatch\n' >&2
            diff -u -L Expected -L Stage-1 "$expected_stdout" stage1.stdout >&2 || true
            failed=1
        fi
    elif ((status == 0 || status >= 126)); then
        printf '  Stage-1 exit %d, expected a failed check\n' "$status" >&2
        failed=1
    elif ! grep -Eq "\.keel:[1-9][0-9]*:[1-9][0-9]*: error\[${code:-E[0-9]+}\]:.*${message:+($message)}" stage1.stderr; then
        printf '  Stage-1 missing a source diagnostic%s%s\n' "${code:+ $code}" "${message:+ matching /$message/}" >&2
        failed=1
    fi

    if ((failed)); then
        printf 'FAIL %s %s\n' "$command" "$label" >&2
        cat -- stage1.stderr >&2
        ((failures += 1))
    else
        printf 'PASS %s %s\n' "$command" "$label"
    fi
}

verify_issue3() {
    verify_stage1 run core_i3_pos_scalars.keel
    verify_stage1 check core_i3_neg_implicit_conv.keel E0202 'type mismatch|implicit'
    verify_stage1 check core_i3_neg_lit_overflow.keel E0202 'out of range|overflow|does not fit|too large'
    verify_stage1 run core_i3_pos_error_unions.keel
    verify_stage1 check core_i3_neg_ambiguous_dot.keel E0205
    verify_stage1 check core_i3_neg_distinct_unions.keel E0202
}

bmeta_fingerprint() {
    sed -En 's/.*"fingerprint"[[:space:]]*:[[:space:]]*"([[:xdigit:]]{16})".*/\1/p' "$1"
}

verify_bmeta() (
    local fixture=$1
    local source=${fixture##*/}
    local baseline private_edit public_edit
    mkdir -- bmeta && cd -- bmeta && cp -- "$fixture" "$source" || exit 1

    "$stage1" check "$source" --emit-bmeta > baseline.bmeta || exit 1
    sed -e 's/A public price quote\./A price quote with an internal adjustment./' \
        -e 's/return amount + 1/return amount + 2/' "$source" > edited.keel || exit 1
    if ! grep -Fxq '// A price quote with an internal adjustment.' edited.keel ||
       ! grep -Fxq '    return amount + 2' edited.keel; then
        printf '  Could not apply the comment and private body edits\n' >&2
        exit 1
    fi
    mv -- edited.keel "$source" || exit 1
    "$stage1" check "$source" --emit-bmeta > private.bmeta || exit 1

    sed 's/pub fn quote(amount: i64)/pub fn quote(amount: i64, quantity: i64)/' \
        "$source" > edited.keel || exit 1
    mv -- edited.keel "$source" || exit 1
    "$stage1" check "$source" --emit-bmeta > public.bmeta || exit 1

    baseline=$(bmeta_fingerprint baseline.bmeta) || exit 1
    private_edit=$(bmeta_fingerprint private.bmeta) || exit 1
    public_edit=$(bmeta_fingerprint public.bmeta) || exit 1
    if [[ ! $baseline =~ ^[[:xdigit:]]{16}$ || ! $private_edit =~ ^[[:xdigit:]]{16}$ ||
          ! $public_edit =~ ^[[:xdigit:]]{16}$ ]]; then
        printf '  Stage-1 metadata is missing a 64-bit hexadecimal fingerprint\n' >&2
        exit 1
    fi
    if [[ $baseline != "$private_edit" ]] || ! cmp -s baseline.bmeta private.bmeta; then
        printf '  Comment and private body edits changed the metadata bytes or fingerprint\n' >&2
        exit 1
    fi
    if [[ $private_edit == "$public_edit" ]]; then
        printf '  Public signature edit left the metadata fingerprint unchanged\n' >&2
        exit 1
    fi
)

verify_issue4() {
    verify_stage1 run core_i4_pos_pkg_vis/main.keel
    verify_stage1 check core_i4_neg_priv_fn/main.keel E0211
    verify_stage1 check core_i4_neg_priv_struct_lit/main.keel E0212
    verify_stage1 check core_i4_neg_priv_struct_spread/main.keel E0212
    verify_stage1 check core_i4_neg_mut_global.keel E0213

    local fixture="$fixtures/core_i4_pos_bmeta.keel"
    ((total += 1))
    if verify_bmeta "$fixture"; then
        printf 'PASS check --emit-bmeta %s\n' "${fixture#"$root_dir"/}"
    else
        printf 'FAIL check --emit-bmeta %s\n' "${fixture#"$root_dir"/}" >&2
        ((failures += 1))
    fi
}

verify_issue5() {
    verify_stage1 run core_i5_pos_value_eq.keel
    verify_stage1 check core_i5_neg_value_mut_field.keel E0203
    verify_stage1 check core_i5_neg_value_float_eq.keel E0715
    verify_stage1 run core_i5_pos_view_local.keel
    verify_stage1 check core_i5_neg_view_new.keel E0712
    verify_stage1 check core_i5_neg_view_escape.keel E0712
    verify_stage1 run core_i5_pos_move_reinit.keel
    verify_stage1 check core_i5_neg_move_straight.keel E0208
    verify_stage1 check core_i5_neg_move_branch.keel E0208
    verify_stage1 check core_i5_neg_move_loop.keel E0208
    verify_stage1 check core_i5_neg_move_defer.keel
}

verify_runtime() {
    local module runtime="$root_dir/tests/fixtures/runtime_vthread"
    for module in task sync io fs mem; do
        verify check "$root_dir/std/$module/$module.keel" 0
    done
    verify run "$runtime/vthread_demo.keel" 0
    verify run "$runtime/std_runtime_demo.keel" 0
}

report_summary() {
    printf '%d/%d cases passed\n' "$((total - failures))" "$total"
    ((failures == 0))
}

case "$gate" in
    issue3) verify_issue3 ;;
    issue4) verify_issue4 ;;
    issue5) verify_issue5 ;;
    stage1-core)
        verify_issue3
        verify_issue4
        verify_issue5
        verify_runtime
        ;;
esac
if [[ $gate != step12 && $gate != all ]]; then
    report_summary
    exit 0
fi

if $stage0_only || [[ $gate == all ]]; then
    positives=(
        "$fixtures"/pos_*.keel
        "$fixtures"/pos_*/main.keel
        "$examples"/*.keel
        "$examples/multifile_app/main.keel"
        "$root_dir/std/std_test.keel"
        "$root_dir"/tests/pass/*.keel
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

if [[ $gate == all ]]; then
    verify_runtime
fi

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

report_summary
