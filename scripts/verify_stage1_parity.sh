#!/usr/bin/env bash
set -euo pipefail
shopt -s nullglob

usage() {
    printf 'Usage: bash %s <build_dir> [--gate=step12|all|v1|stage1-core|stage1-v02|s1-sound-ergo|s1-catch-match|cross-wave|we57|wf|mgr|struct-defaults|issue3|issue4|issue5|issue6|issue7|issue37|issue38|issue39|issue40|issue41|select|fmt|stdlib-batteries] [--stage0-only]\n' "${0##*/}"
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
        --gate=step12|--gate=all|--gate=v1|--gate=stage1-core|--gate=stage1-v02|--gate=s1-sound-ergo|--gate=s1-catch-match|--gate=cross-wave|--gate=we57|--gate=wf|--gate=mgr|--gate=struct-defaults|--gate=issue3|--gate=issue4|--gate=issue5|--gate=issue6|--gate=issue7|--gate=issue37|--gate=issue38|--gate=issue39|--gate=issue40|--gate=issue41|--gate=select|--gate=fmt|--gate=stdlib-batteries)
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
suffix=
case "$(uname -s)" in
    MINGW*|MSYS*|CYGWIN*) suffix=.exe ;;
esac
stage0="$build_dir/keelc-bootstrap$suffix"
stage1="$build_dir/keelc$suffix"
formatter=$stage1
if $stage0_only; then formatter=$stage0; fi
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
    fmt) require_compiler "$formatter" ;;
    stage1-v02|s1-sound-ergo|s1-catch-match|cross-wave|we57|wf|mgr|struct-defaults|stdlib-batteries)
        if $stage0_only; then
            printf '%s requires Stage-1 and cannot be combined with --stage0-only\n' "--gate=$gate" >&2
            exit 2
        fi
        require_compiler "$stage1"
        ;;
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
work_dir="$(mktemp -d "$build_dir/keel-stage1-parity.XXXXXXXX")"
export TMPDIR="$work_dir"
trap 'rm -rf -- "$work_dir"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
cd -- "$work_dir"

primary_diagnostic() {
    awk '
        { sub(/\r$/, "") }
        /^error\[E[0-9]+\]:/ {
            if (code != "") exit
            code = substr($0, 7, index($0, "]") - 7)
            next
        }
        code != "" && /^  --> .*\.keel:[1-9][0-9]*:[1-9][0-9]*$/ {
            print code
            exit
        }
        /\.keel:[1-9][0-9]*:[1-9][0-9]*: error\[E[0-9]+\]:/ {
            match($0, /: error\[E[0-9]+\]:/)
            print substr($0, RSTART + 8, RLENGTH - 10)
            exit
        }
    ' "$1"
}

verify_marked_diagnostics() {
    local source=$1 stderr=$2 code=$3
    awk -v name="${source##*/}" -v code="$code" '
        { sub(/\r$/, "") }
        FNR == NR {
            if ($0 ~ ("// expect " code "$")) expected[FNR] = 1
            next
        }
        /^error\[E[0-9]+\]:/ { active = index($0, "error[" code "]:") == 1 }
        /^  --> / || /: error\[E[0-9]+\]:/ {
            gsub(/\\/, "/")
            if (!match($0, /[^ \/:]+\.keel:[0-9]+:[0-9]+/)) next
            split(substr($0, RSTART, RLENGTH), span, ":")
            if (span[1] == name &&
                ((/^  --> / && active) || index($0, ": error[" code "]:") != 0)) {
                delete expected[span[2]]
            }
        }
        END {
            for (line in expected) {
                printf "  %s missing %s at %s:%d\n", FILENAME, code, name, line
                failed = 1
            }
            exit failed
        }
    ' "$source" "$stderr" >&2
}

# Native Windows programs may emit CRLF through the CRT. Keep the fixture and
# output comparison line-ending agnostic there, with exact text on POSIX.
diff_stdout() {
    if [[ -n $suffix ]]; then
        diff --strip-trailing-cr "$@"
    else
        diff "$@"
    fi
}

total=0
failures=0
passed_dual_verify=0
passed_stage0_verify=0
passed_stage1=0
passed_fmt=0
passed_metadata=0
verify() {
    local command=$1 source=$2 expected=$3 code=${4:-}
    local label="${source#"$root_dir"/}" status0=0 status1=0 failed=0 stderr primary0 primary1
    local expected_stdout=${5:-} diagnostic_text=${6:-}
    local marked_diagnostics=${7:-false}
    if [[ -z $expected_stdout && -f ${source%.keel}.stdout ]]; then
        expected_stdout="${source%.keel}.stdout"
    fi
    ((total += 1))

    if [[ ! -f $source && ! ( $command == build && -d $source ) ]]; then
        printf 'FAIL %s %s (source missing)\n' "$command" "$label" >&2
        ((failures += 1))
        return
    fi

    "$stage0" "$command" "$source" >stage0.stdout 2>stage0.stderr || status0=$?
    if ((status0 != expected)); then
        printf '  Stage-0 exit %d, expected %d\n' "$status0" "$expected" >&2
        failed=1
    elif ((expected != 0)); then
        primary0=$(primary_diagnostic stage0.stderr)
        if [[ -z $primary0 || (-n $code && $primary0 != "$code") ]]; then
            printf '  Stage-0 primary diagnostic %s, expected %s with a source span\n' "${primary0:-missing}" "${code:-an error}" >&2
            failed=1
        fi
    elif [[ $command == run && -n $expected_stdout ]] && ! diff_stdout -q "$expected_stdout" stage0.stdout >/dev/null; then
        printf '  Stage-0 stdout differs from the fixture\n' >&2
        diff_stdout -u -L Expected -L Stage-0 "$expected_stdout" stage0.stdout >&2 || true
        failed=1
    fi

    if ! $stage0_only; then
        "$stage1" "$command" "$source" >stage1.stdout 2>stage1.stderr || status1=$?
        if ((status1 != status0)); then
            printf '  Exit mismatch (Stage-0 %d, Stage-1 %d)\n' "$status0" "$status1" >&2
            failed=1
        elif ((status1 == expected && expected != 0)); then
            primary1=$(primary_diagnostic stage1.stderr)
            if [[ -z $primary1 || $primary1 != "$primary0" ]]; then
                printf '  Primary diagnostic mismatch (Stage-0 %s, Stage-1 %s)\n' "${primary0:-missing}" "${primary1:-missing}" >&2
                failed=1
            fi
        fi
        if ! diff_stdout -q stage0.stdout stage1.stdout >/dev/null; then
            printf '  Stdout mismatch\n' >&2
            diff_stdout -u -L Stage-0 -L Stage-1 stage0.stdout stage1.stdout >&2 || true
            failed=1
        fi
    fi

    if [[ -n $diagnostic_text ]]; then
        if ! grep -Fq -- "$diagnostic_text" stage0.stderr ||
            { ! $stage0_only && ! grep -Fq -- "$diagnostic_text" stage1.stderr; }; then
            printf '  Expected diagnostic text: %s\n' "$diagnostic_text" >&2
            failed=1
        fi
    fi
    if $marked_diagnostics; then
        verify_marked_diagnostics "$source" stage0.stderr "$code" || failed=1
        if ! $stage0_only; then
            verify_marked_diagnostics "$source" stage1.stderr "$code" || failed=1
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
        if $stage0_only; then
            ((passed_stage0_verify += 1))
        else
            ((passed_dual_verify += 1))
        fi
        printf 'PASS %s %s\n' "$command" "$label"
    fi
}

verify_stage1() {
    local command=$1 source=$2 expected=$3 expected_stdout=${4:-} expected_code=${5:-}
    local skip_status=${6:-}
    local label="${source#"$root_dir"/}" status=0 failed=0 primary
    if [[ -z $expected_stdout && -f ${source%.keel}.stdout ]]; then
        expected_stdout="${source%.keel}.stdout"
    fi
    ((total += 1))

    if [[ ! -f $source && ! ( $command == build && -d $source ) ]]; then
        printf 'FAIL Stage-1 %s %s (source missing)\n' "$command" "$label" >&2
        ((failures += 1))
        return
    fi

    "$stage1" "$command" "$source" >stage1.stdout 2>stage1.stderr || status=$?
    if [[ -n $skip_status && $status == "$skip_status" ]]; then
        total=$((total - 1))
        printf 'SKIP Stage-1 %s %s (exit %d)\n' "$command" "$label" "$status"
        return
    fi
    if ((status != expected)); then
        printf '  Stage-1 exit %d, expected %d\n' "$status" "$expected" >&2
        failed=1
    elif ((expected != 0)) && [[ -n $expected_code ]]; then
        primary=$(primary_diagnostic stage1.stderr)
        if [[ $primary != "$expected_code" ]]; then
            printf '  Stage-1 primary diagnostic %s, expected %s\n' "${primary:-missing}" "$expected_code" >&2
            failed=1
        fi
    elif [[ $command == run && -n $expected_stdout ]] && ! diff_stdout -q "$expected_stdout" stage1.stdout >/dev/null; then
        printf '  Stage-1 stdout differs from the fixture\n' >&2
        diff_stdout -u -L Expected -L Stage-1 "$expected_stdout" stage1.stdout >&2 || true
        failed=1
    fi

    if ((failed)); then
        printf 'FAIL Stage-1 %s %s\n' "$command" "$label" >&2
        if [[ -s stage1.stderr ]]; then
            printf '  stage1.stderr\n' >&2
            cat -- stage1.stderr >&2
        fi
        ((failures += 1))
    else
        ((passed_stage1 += 1))
        printf 'PASS Stage-1 %s %s\n' "$command" "$label"
    fi
}

verify_issue3() {
    verify run "$fixtures/core_i3_pos_scalars.keel" 0
    verify check "$fixtures/core_i3_neg_implicit_conv.keel" 1 E0202
    verify check "$fixtures/core_i3_neg_lit_overflow.keel" 1 E0202
    verify run "$fixtures/core_i3_pos_error_unions.keel" 0
    verify check "$fixtures/core_i3_neg_ambiguous_dot.keel" 1 E0205
    verify check "$fixtures/core_i3_neg_distinct_unions.keel" 1 E0202
}

bmeta_fingerprint() {
    sed -En 's/.*"fingerprint"[[:space:]]*:[[:space:]]*"([[:xdigit:]]{16})".*/\1/p' "$1"
}

emit_bmeta() {
    local source=$1 output=$2
    "$stage0" check "$source" --emit-bmeta > stage0.bmeta || return 1
    "$stage1" check "$source" --emit-bmeta > "$output" || return 1
    [[ -s $output ]] || return 1
    diff -u -L Stage-0 -L Stage-1 stage0.bmeta "$output"
}

verify_bmeta() (
    local fixture=$1
    local source=${fixture##*/}
    local baseline private_edit public_edit
    mkdir -- bmeta && cd -- bmeta && cp -- "$fixture" "$source" || exit 1

    emit_bmeta "$source" baseline.bmeta || exit 1
    sed -e 's/A public price quote\./A price quote with an internal adjustment./' \
        -e 's/return amount + 1/return amount + 2/' "$source" > edited.keel || exit 1
    if ! grep -Fxq '// A price quote with an internal adjustment.' edited.keel ||
       ! grep -Fxq '    return amount + 2' edited.keel; then
        printf '  Could not apply the comment and private body edits\n' >&2
        exit 1
    fi
    mv -- edited.keel "$source" || exit 1
    emit_bmeta "$source" private.bmeta || exit 1

    sed 's/pub fn quote(amount: i64)/pub fn quote(amount: i64, quantity: i64)/' \
        "$source" > edited.keel || exit 1
    mv -- edited.keel "$source" || exit 1
    emit_bmeta "$source" public.bmeta || exit 1

    baseline=$(bmeta_fingerprint baseline.bmeta) || exit 1
    private_edit=$(bmeta_fingerprint private.bmeta) || exit 1
    public_edit=$(bmeta_fingerprint public.bmeta) || exit 1
    if [[ ! $baseline =~ ^[[:xdigit:]]{16}$ || ! $private_edit =~ ^[[:xdigit:]]{16}$ ||
          ! $public_edit =~ ^[[:xdigit:]]{16}$ ]]; then
        printf '  Metadata is missing a 64-bit hexadecimal fingerprint\n' >&2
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
    verify run "$fixtures/core_i4_pos_pkg_vis/main.keel" 0
    verify check "$fixtures/core_i4_neg_priv_fn/main.keel" 1 E0211
    verify check "$fixtures/core_i4_neg_priv_struct_lit/main.keel" 1 E0212
    verify check "$fixtures/core_i4_neg_priv_struct_spread/main.keel" 1 E0212
    verify check "$fixtures/core_i4_neg_mut_global.keel" 1 E0213

    local fixture="$fixtures/core_i4_pos_bmeta.keel"
    ((total += 1))
    if verify_bmeta "$fixture"; then
        ((passed_metadata += 1))
        printf 'PASS check --emit-bmeta %s\n' "${fixture#"$root_dir"/}"
    else
        printf 'FAIL check --emit-bmeta %s\n' "${fixture#"$root_dir"/}" >&2
        ((failures += 1))
    fi
}

verify_issue5() {
    verify run "$fixtures/core_i5_pos_value_eq.keel" 0
    verify check "$fixtures/core_i5_neg_value_mut_field.keel" 1 E0203
    verify check "$fixtures/core_i5_neg_value_float_eq.keel" 1 E0715
    verify run "$fixtures/core_i5_pos_view_local.keel" 0
    verify check "$fixtures/core_i5_neg_view_new.keel" 1 E0712
    verify check "$fixtures/core_i5_neg_view_escape.keel" 1 E0712
    verify run "$fixtures/core_i5_pos_move_reinit.keel" 0
    verify check "$fixtures/core_i5_neg_move_straight.keel" 1 E0208
    verify check "$fixtures/core_i5_neg_move_branch.keel" 1 E0208
    verify check "$fixtures/core_i5_neg_move_loop.keel" 1 E0208
    verify check "$fixtures/core_i5_neg_move_defer.keel" 1 E0208
}

verify_issue6() {
    verify run "$fixtures/core_i6_pos_effects_context.keel" 0
    verify check "$fixtures/core_i6_neg_orphan/main.keel" 1 E0720
    verify check "$fixtures/core_i6_neg_overlap.keel" 1 E0721
    verify check "$fixtures/core_i6_neg_missing_assoc.keel" 1 E0722
    verify check "$fixtures/core_i6_neg_missing_method.keel" 1 E0723
    verify check "$fixtures/core_i6_neg_weakened_effects.keel" 1 E0724
    verify check "$fixtures/core_i6_neg_impl_signature.keel" 1 E0724
    verify check "$fixtures/core_i6_neg_no_suspend.keel" 1 E0886
    verify check "$fixtures/core_i6_neg_no_alloc.keel" 1 E0219
    verify check "$fixtures/core_i6_neg_pure.keel" 1 E0209
    verify check "$fixtures/core_i6_neg_function_effect.keel" 1 E0729
    verify check "$fixtures/core_i6_neg_domain_rebind.keel" 1 E0730
    verify check "$fixtures/core_i6_neg_key_payload.keel" 1 E0731
    verify check "$fixtures/core_i6_neg_key_duplicate.keel" 1 E0732
    verify check "$fixtures/core_i6_neg_key_lookup.keel" 1 E0733
    verify check "$fixtures/core_i6_neg_key_binding.keel" 1 E0733
    verify_issue6_bmeta
}

verify_issue6_bmeta() {
    local fixture_dir="$fixtures/core_i6_bmeta"
    local package_dir=issue6-bmeta
    local label="${fixture_dir#"$root_dir"/}/api.keel"
    mkdir -- "$package_dir"

    ((total += 1))
    if emit_bmeta "$fixture_dir/api.keel" "$package_dir/api.bmeta"; then
        ((passed_metadata += 1))
        printf 'PASS check --emit-bmeta %s\n' "$label"
    else
        printf 'FAIL check --emit-bmeta %s\n' "$label" >&2
        ((failures += 1))
        return
    fi

    cp -- "$fixture_dir/consumer.keel" "$fixture_dir/overlap.keel" "$package_dir/"
    verify check "$package_dir/consumer.keel" 0
    verify check "$package_dir/overlap.keel" 1 E0721
}

verify_issue7() {
    verify run "$fixtures/core_i7_pos_annotations_comptime.keel" 0
    verify check "$fixtures/core_i7_neg_unknown_annotation.keel" 1 E0800
    verify check "$fixtures/core_i7_neg_annotation_target.keel" 1 E0801
    verify check "$fixtures/core_i7_neg_annotation_conflict.keel" 1 E0802
    verify check "$fixtures/core_i7_neg_annotation_argument.keel" 1 E0803
    verify check "$fixtures/core_i7_neg_annotation_schema.keel" 1 E0804
    verify check "$fixtures/core_i7_neg_allow_reason.keel" 1 E0805
    verify check "$fixtures/core_i7_neg_allow_forbidden.keel" 1 E0806
    verify check "$fixtures/core_i7_neg_policy_hard_error.keel" 1 E0807
    verify check "$fixtures/core_i7_neg_policy_unknown_rule.keel" 1 E0808
    KEEL_PREVIEWS= verify check "$fixtures/core_i7_neg_preview_disabled.keel" 1 E0809
    verify check "$fixtures/core_i7_neg_must_use_denied.keel" 1 E0809
    verify check "$fixtures/core_i7_neg_comptime_effect.keel" 1 E0811
    verify check "$fixtures/core_i7_neg_comptime_budget.keel" 1 E0812
    verify check "$fixtures/core_i7_neg_comptime_arithmetic.keel" 1 E0813
    verify check "$fixtures/core_i7_neg_comptime_parse.keel" 1 E0814
    verify check "$fixtures/core_i7_neg_repr_transparent.keel" 1 E0815
    verify check "$fixtures/core_i7_neg_alignment.keel" 1 E0816
    verify check "$fixtures/core_i7_neg_export_duplicate.keel" 1 E0818
    verify check "$fixtures/core_i7_neg_tail_pending_defer.keel" 1 E0819
    verify check "$fixtures/core_i7_neg_validate_constraint.keel" 1 E0820
    verify check "$fixtures/core_i7_neg_invariant_type.keel" 1 E0821
    verify check "$fixtures/core_i7_neg_error_payload.keel" 1 E0822
    verify check "$fixtures/core_i7_neg_unknown_derive.keel" 1 E0827
}

verify_plain_ref_codegen() {
    local compiler source="$fixtures/pos_v1_plain_ref.keel"
    for compiler in "$stage0" "$stage1"; do
        if $stage0_only && [[ $compiler == "$stage1" ]]; then continue; fi
        ((total += 1))
        if "$compiler" check "$source" --emit-llvm >plain-ref.ll 2>plain-ref.stderr &&
            grep -Eq '^define .*@keel_fn_read_entry\(ptr ' plain-ref.ll &&
            grep -Fq 'load i64' plain-ref.ll &&
            ! grep -Eq '@keel_(borrow_(read|write)_begin|chunk_validate|copy_visit_(enter|leave))' plain-ref.ll; then
            printf 'PASS unguarded ref dereference (%s)\n' "${compiler##*/}"
        else
            printf 'FAIL unguarded ref dereference (%s)\n' "${compiler##*/}" >&2
            cat -- plain-ref.stderr >&2
            ((failures += 1))
        fi
    done
}

verify_issue37() {
    verify run "$fixtures/core_i37_pos_ownership.keel" 0
    verify_plain_ref_codegen
    verify check "$fixtures/core_i37_neg_retired_value.keel" 1 E0700
    local signature
    for signature in fn extern trait impl fn_type; do
        verify check "$fixtures/core_i37_neg_arrowless_$signature.keel" 1 E0701
    done
    verify check "$fixtures/core_i37_neg_retired_context_value.keel" 1 E0702
    verify check "$fixtures/core_i37_neg_retired_arena.keel" 1 E0703
    verify check "$fixtures/core_i37_neg_bad_manager.keel" 1 E0705
    verify check "$fixtures/core_i37_neg_ref_write.keel" 1 E0706
    verify check "$fixtures/core_i37_neg_ref_escape.keel" 1 E0707
    verify check "$fixtures/core_i37_neg_unique_leak.keel" 1 E0709
    verify check "$fixtures/core_i37_neg_result_copy.keel" 1 E0710
    verify check "$fixtures/core_i37_neg_result_discard.keel" 1 E0711
    verify check "$fixtures/core_i37_neg_view_storage.keel" 1 E0712
    verify check "$fixtures/core_i37_neg_unique_copy.keel" 1 E0713
    verify check "$fixtures/core_i37_neg_unique_new.keel" 1 E0714
    verify check "$fixtures/core_i37_neg_unique_equality.keel" 1 E0715
    verify check "$fixtures/core_i37_neg_unique_use_after_move.keel" 1 E0208
    verify check "$fixtures/core_i37_neg_retired_may_suspend.keel" 1 E0725
}

verify_issue38() {
    local template="$fixtures/core_i38_pos_templates"
    KEEL_LOG=0 verify run "$template.keel" 0 '' "$template.stdout"
    KEEL_LOG=1 verify run "$template.keel" 0 '' "$template.enabled.stdout"
    verify check "$fixtures/core_i38_neg_stray_brace.keel" 1 E0830
    verify check "$fixtures/core_i38_neg_empty_hole.keel" 1 E0831
    verify check "$fixtures/core_i38_neg_precision.keel" 1 E0832
    verify check "$fixtures/core_i38_neg_alloc.keel" 1 E0834
    verify check "$fixtures/core_i38_neg_sql_comment.keel" 1 E0835
    verify check "$fixtures/core_i38_neg_cmd_program.keel" 1 E0836
}

verify_issue39() {
    verify run "$fixtures/core_i39_pos_const_generics.keel" 0
    verify check "$fixtures/core_i39_neg_const_param_type.keel" 1 E0870
    verify check "$fixtures/core_i39_neg_const_arithmetic.keel" 1 E0871
    verify check "$fixtures/core_i39_neg_const_nonconstant.keel" 1 E0872
    verify check "$fixtures/core_i39_neg_const_negative.keel" 1 E0873
    verify check "$fixtures/core_i39_neg_const_overflow.keel" 1 E0873
    verify check "$fixtures/core_i39_neg_const_conflict.keel" 1 E0874
}

verify_issue40() {
    verify_enum_dyn_trait
    verify run "$fixtures/core_i40_pos_dyn_trait.keel" 0
    verify check "$fixtures/core_i40_neg_dyn_no_impl.keel" 1 E0880
    verify check "$fixtures/core_i40_neg_dyn_missing_assoc.keel" 1 E0882
    verify check "$fixtures/core_i40_neg_dyn_object_safety.keel" 1 E0884
    verify check "$fixtures/core_i40_neg_dyn_empty.keel" 1 E0885
    verify check "$fixtures/core_i40_neg_dyn_mutability.keel" 1 E0886
    verify check "$fixtures/core_i40_neg_dyn_no_suspend.keel" 1 E0886
    verify check "$fixtures/core_i40_neg_dyn_no_alloc.keel" 1 E0886
    verify check "$fixtures/core_i40_neg_dyn_pure.keel" 1 E0886
}

verify_enum_dyn_trait() {
    local source="$fixtures/enum_dyn_trait.keel"
    local negative="$fixtures/enum_dyn_trait_neg.keel"
    local expected="$fixtures/enum_dyn_trait.stdout"
    local compiler optimizer label status

    verify run "$source" 0
    verify check "$negative" 1 E0880

    for compiler in "$stage0" "$stage1"; do
        for optimizer in 0 3; do
            label="$(basename "$compiler") -O$optimizer ${source#"$root_dir"/}"
            ((total += 1))
            status=0
            "$compiler" run --opt="$optimizer" "$source" >enum_dyn.stdout 2>enum_dyn.stderr || status=$?
            if ((status != 0)) || ! diff_stdout -q "$expected" enum_dyn.stdout >/dev/null; then
                printf 'FAIL %s (exit %d)\n' "$label" "$status" >&2
                cat -- enum_dyn.stderr >&2
                ((failures += 1))
            else
                printf 'PASS %s\n' "$label"
            fi
        done
    done

    for compiler in "$stage0" "$stage1"; do
        label="$(basename "$compiler") diagnostics ${negative#"$root_dir"/}"
        ((total += 1))
        status=0
        "$compiler" check "$negative" >enum_dyn_neg.stdout 2>enum_dyn_neg.stderr || status=$?
        if ((status != 1)) || ! grep -q 'E0880' enum_dyn_neg.stderr ||
            ! grep -q 'E0886' enum_dyn_neg.stderr || ! grep -q 'E0712' enum_dyn_neg.stderr ||
            ! grep -q 'E0883' enum_dyn_neg.stderr; then
            printf 'FAIL %s (exit %d)\n' "$label" "$status" >&2
            cat -- enum_dyn_neg.stderr >&2
            ((failures += 1))
        else
            printf 'PASS %s\n' "$label"
        fi
    done
}

verify_issue41() {
    verify run "$fixtures/core_i41_pos_patterns_guards.keel" 0
    verify check "$fixtures/core_i41_neg_or_bindings.keel" 1 E0840
    verify check "$fixtures/core_i41_neg_struct_field.keel" 1 E0841
    verify check "$fixtures/core_i41_neg_slice_rest.keel" 1 E0842
    verify check "$fixtures/core_i41_neg_byte_width.keel" 1 E0843
    verify check "$fixtures/core_i41_neg_byte_subject.keel" 1 E0843
    verify check "$fixtures/core_i41_neg_guard_move.keel" 1 E0845
    verify check "$fixtures/core_i41_neg_guard_mutation.keel" 1 E0845
    verify check "$fixtures/core_i41_neg_guard_exhaustiveness.keel" 1 E0846
    verify check "$fixtures/core_i41_neg_unreachable_arm.keel" 1 E0847
}

verify_select() {
    verify run "$fixtures/core_m2_pos_select.keel" 0
    verify check "$fixtures/core_m2_neg_select_empty.keel" 1 E0850
    verify check "$fixtures/core_m2_neg_select_channel.keel" 1 E0851
    verify check "$fixtures/core_m2_neg_select_payload.keel" 1 E0852
    verify check "$fixtures/core_m2_neg_select_tick.keel" 1 E0853
    verify check "$fixtures/core_m2_neg_select_arm_types.keel" 1 E0854
}

verify_format_roundtrip() {
    local source=$1 formatted="formatter/${1##*/}"
    cp -- "$source" "$formatted" &&
        "$formatter" fmt "$formatted" &&
        cp -- "$formatted" "$formatted.once" &&
        "$formatter" fmt "$formatted" &&
        diff -u "$formatted.once" "$formatted" &&
        "$formatter" fmt --check "$formatted"
}

verify_fmt() {
    local source label compiler
    local retired="$fixtures/neg_v1_legacy_error_union.keel"
    for compiler in "$formatter"; do
        ((total += 1))
        if ! "$compiler" fmt --check "$retired" >fmt.stdout 2>fmt.stderr &&
            grep -Fq 'use `Result[T, E]`' fmt.stderr; then
            ((passed_fmt += 1))
            printf 'PASS fmt retired error-union syntax (%s)\n' "${compiler##*/}"
        else
            printf 'FAIL fmt retired error-union syntax (%s)\n' "${compiler##*/}" >&2
            ((failures += 1))
        fi
    done
    mkdir -- formatter
    for source in "$fixtures"/core_{m2,i39,i40}_*.keel \
        "$fixtures/core_i7_pos_annotations_comptime.keel" \
        "$fixtures/core_i38_pos_templates.keel" \
        "$fixtures/core_i41_pos_patterns_guards.keel" \
        "$fixtures/struct_field_defaults.keel" \
        "$fixtures/generic_static_trait_call.keel" \
        "$examples/backend_service/main.keel"; do
        label="${source#"$root_dir"/}"
        ((total += 1))
        # Each fmt invocation parses both its input and the formatted output.
        if verify_format_roundtrip "$source"; then
            ((passed_fmt += 1))
            printf 'PASS fmt %s\n' "$label"
        else
            printf 'FAIL fmt %s\n' "$label" >&2
            ((failures += 1))
        fi
    done
}

verify_struct_field_defaults_bmeta() {
    local fixture_dir="$fixtures/struct_field_defaults_cross_pkg"
    local package_dir=struct-defaults-bmeta
    local baseline changed_fingerprint
    mkdir -- "$package_dir"
    cp -- "$fixture_dir/lib.keel" "$fixture_dir/main.keel" "$fixture_dir/neg_private.keel" "$package_dir/"

    ((total += 1))
    if emit_bmeta "$package_dir/lib.keel" "$package_dir/lib.bmeta" &&
        grep -Fq '"name":"port","type":"i64","default":"5432"' "$package_dir/lib.bmeta" &&
        grep -Fq '"name":"tls","type":"bool","default":"false"' "$package_dir/lib.bmeta"; then
        ((passed_metadata += 1))
        printf 'PASS check --emit-bmeta %s\n' "${fixture_dir#"$root_dir"/}/lib.keel"
    else
        printf 'FAIL check --emit-bmeta %s (default metadata missing)\n' "${fixture_dir#"$root_dir"/}/lib.keel" >&2
        ((failures += 1))
        return
    fi

    mv -- "$package_dir/lib.keel" "$package_dir/lib.source"
    verify run "$package_dir/main.keel" 0 '' "$fixture_dir/main.stdout"
    verify check "$package_dir/neg_private.keel" 1 E0212

    sed 's/pub port: i64 = 5432,/pub port: i64 = 5433,/' "$package_dir/lib.source" > "$package_dir/changed.keel"
    if ! grep -Fxq '    pub port: i64 = 5433,' "$package_dir/changed.keel"; then
        printf 'FAIL check --emit-bmeta %s (could not edit the public default)\n' "${fixture_dir#"$root_dir"/}/lib.keel" >&2
        ((failures += 1))
        return
    fi
    ((total += 1))
    if ! emit_bmeta "$package_dir/changed.keel" "$package_dir/changed.bmeta"; then
        printf 'FAIL check --emit-bmeta %s (changed default)\n' "${fixture_dir#"$root_dir"/}/lib.keel" >&2
        ((failures += 1))
        return
    fi
    baseline=$(bmeta_fingerprint "$package_dir/lib.bmeta") || baseline=
    changed_fingerprint=$(bmeta_fingerprint "$package_dir/changed.bmeta") || changed_fingerprint=
    if [[ ! $baseline =~ ^[[:xdigit:]]{16}$ || ! $changed_fingerprint =~ ^[[:xdigit:]]{16}$ ]]; then
        printf 'FAIL check --emit-bmeta %s (missing fingerprint)\n' "${fixture_dir#"$root_dir"/}/lib.keel" >&2
        ((failures += 1))
    elif [[ $baseline == "$changed_fingerprint" ]]; then
        printf 'FAIL check --emit-bmeta %s (default edit kept fingerprint %s)\n' "${fixture_dir#"$root_dir"/}/lib.keel" "$baseline" >&2
        ((failures += 1))
    else
        ((passed_metadata += 1))
        printf 'PASS check --emit-bmeta %s (default edit changed fingerprint)\n' "${fixture_dir#"$root_dir"/}/lib.keel"
    fi
}

verify_struct_field_defaults_bmeta_forms() {
    local fixture_dir="$fixtures/struct_field_defaults_bmeta_forms"
    local package_dir=struct-defaults-bmeta-forms
    local producer fingerprint0 fingerprint1
    mkdir -- "$package_dir"
    cp -- "$fixture_dir/lib.keel" "$fixture_dir/main.keel" "$package_dir/"

    ((total += 1))
    if "$stage0" check "$package_dir/lib.keel" --emit-bmeta > "$package_dir/lib.stage0.bmeta" &&
        "$stage1" check "$package_dir/lib.keel" --emit-bmeta > "$package_dir/lib.stage1.bmeta" &&
        cmp -s "$package_dir/lib.stage0.bmeta" "$package_dir/lib.stage1.bmeta" &&
        grep -Fq '"name":"port","type":"i64","default":"5432"' "$package_dir/lib.stage0.bmeta" &&
        grep -Fq '"name":"internal","type":"i64","default":"6543"' "$package_dir/lib.stage0.bmeta" &&
        grep -Fq '"name":"computed_port","type":"i64","default":"5432"' "$package_dir/lib.stage0.bmeta" &&
        grep -Fq '"name":"ratio","type":"f64","default":"2.5"' "$package_dir/lib.stage0.bmeta" &&
        grep -Fq '"name":"zero","type":"f64","default":"-0.0"' "$package_dir/lib.stage0.bmeta" &&
        grep -Fq '"name":"nul_label","type":"String","default":"\"a\\0b\""' "$package_dir/lib.stage0.bmeta" &&
        grep -Fq '"name":"mode","type":"Mode","default":"Mode.Fast"' "$package_dir/lib.stage0.bmeta" &&
        grep -Fq '"name":"alt","type":"Mode","default":".Slow"' "$package_dir/lib.stage0.bmeta" &&
        grep -Fq '"name":"mask","type":"u32","default":"0xF as u32"' "$package_dir/lib.stage0.bmeta" &&
        grep -Fq '"name":"tag","type":"Option[i64]","default":"Some(42)"' "$package_dir/lib.stage0.bmeta" &&
        grep -Fq '"name":"none","type":"Option[i64]","default":"None"' "$package_dir/lib.stage0.bmeta"; then
        ((passed_metadata += 1))
        printf 'PASS check --emit-bmeta %s (const/enum/layout/cast/Option defaults)\n' \
            "${fixture_dir#"$root_dir"/}/lib.keel"
    else
        printf 'FAIL check --emit-bmeta %s (default metadata mismatch)\n' \
            "${fixture_dir#"$root_dir"/}/lib.keel" >&2
        ((failures += 1))
        return
    fi

    fingerprint0=$(bmeta_fingerprint "$package_dir/lib.stage0.bmeta") || fingerprint0=
    fingerprint1=$(bmeta_fingerprint "$package_dir/lib.stage1.bmeta") || fingerprint1=
    ((total += 1))
    if [[ $fingerprint0 =~ ^[[:xdigit:]]{16}$ && $fingerprint0 == "$fingerprint1" ]]; then
        ((passed_metadata += 1))
        printf 'PASS check --emit-bmeta %s (Stage-0/Stage-1 fingerprint parity)\n' \
            "${fixture_dir#"$root_dir"/}/lib.keel"
    else
        printf 'FAIL check --emit-bmeta %s (fingerprint parity)\n' \
            "${fixture_dir#"$root_dir"/}/lib.keel" >&2
        ((failures += 1))
    fi

    for producer in stage0 stage1; do
        mkdir -- "$package_dir/$producer"
        cp -- "$package_dir/main.keel" "$package_dir/$producer/main.keel"
        cp -- "$package_dir/lib.$producer.bmeta" "$package_dir/$producer/lib.bmeta"
        verify run "$package_dir/$producer/main.keel" 0 '' "$fixture_dir/main.stdout"
    done
}

verify_struct_field_defaults() {
    verify run "$fixtures/struct_field_defaults.keel" 0
    verify run "$fixtures/struct_field_defaults_generic.keel" 0
    verify run "$fixtures/struct_field_defaults_forward_const.keel" 0
    verify run "$fixtures/struct_field_defaults_wrapped.keel" 0
    verify run "$fixtures/struct_field_defaults_result.keel" 0
    verify run "$fixtures/struct_field_defaults_nested.keel" 0
    verify run "$fixtures/struct_field_defaults_array.keel" 0
    verify check "$fixtures/struct_field_defaults_neg.keel" 1 E0202
    verify check "$fixtures/struct_field_defaults_neg_missing.keel" 1 E0202
    verify check "$fixtures/struct_field_defaults_neg_impure.keel" 1 E0804
    verify check "$fixtures/struct_field_defaults_neg_try.keel" 1 E0804
    verify check "$fixtures/struct_field_defaults_neg_concat.keel" 1 E0804
    verify check "$fixtures/struct_field_defaults_neg_divzero.keel" 1 E0804
    verify check "$fixtures/struct_field_defaults_neg_divzero_const.keel" 1 E0804
    verify check "$fixtures/struct_field_defaults_neg_divzero_expr.keel" 1 E0804
    verify check "$fixtures/struct_field_defaults_neg_float_to_int.keel" 1 E0202
    verify check "$fixtures/struct_field_defaults_cycle.keel" 1 E0804
    verify check "$fixtures/struct_field_defaults_cycle_expr.keel" 1 E0804

    local fixture_dir="$fixtures/struct_field_defaults_cross_pkg"
    verify run "$fixture_dir/main.keel" 0
    verify check "$fixture_dir/neg_private.keel" 1 E0212
    verify_struct_field_defaults_bmeta
    verify_struct_field_defaults_bmeta_forms
    verify run "$fixtures/struct_field_defaults_bmeta_forms/main.keel" 0
    verify run "$fixtures/struct_field_defaults_scope_cross_pkg/main.keel" 0

    if $stage0_only; then
        return
    fi

    verify_stage1 run "$fixtures/struct_field_defaults_context.keel" 0

    ((total += 1))
    if "$stage1" fmt --check "$fixtures/struct_field_defaults.keel" >fmt.stdout 2>fmt.stderr; then
        ((passed_fmt += 1))
        printf 'PASS fmt --check %s\n' "${fixtures#"$root_dir"/}/struct_field_defaults.keel"
    else
        printf 'FAIL fmt --check %s\n' "${fixtures#"$root_dir"/}/struct_field_defaults.keel" >&2
        cat -- fmt.stderr >&2
        ((failures += 1))
    fi
}

verify_runtime() {
    local module runtime="$root_dir/tests/fixtures/runtime_vthread"
    for module in task sync io mem; do
        verify check "$root_dir/std/$module/$module.keel" 0
    done
    verify_stage1 check "$root_dir/std/fs/fs.keel" 0
    verify run "$runtime/vthread_demo.keel" 0
    verify_stage1 run "$runtime/std_runtime_demo.keel" 0
    verify run "$runtime/legacy_spawn_arena.keel" 0
    verify run "$root_dir/stage1/tests/native_spawn.keel" 0
    verify run "$root_dir/stage1/tests/generic_channel.keel" 0
    mkdir -- external
    cp -- "$fixtures/pos_context_mem.keel" external/context.keel
    verify run external/context.keel 0
}

verify_stdlib_batteries() {
    verify_stage1 check "$root_dir/std/alloc/alloc.keel" 0
    verify_stage1 check "$root_dir/std/bytes/bytes.keel" 0
    verify_stage1 check "$root_dir/std/collections/collections.keel" 0
    verify_stage1 check "$root_dir/std/http/http.keel" 0
    verify_stage1 check "$root_dir/std/process/process.keel" 0
    verify_stage1 check "$root_dir/std/rand/rand.keel" 0
    verify_stage1 check "$root_dir/std/regex/regex.keel" 0
    verify_stage1 check "$root_dir/std/signal/signal.keel" 0
    verify_stage1 check "$root_dir/std/testing/testing.keel" 0
    verify_stage1 check "$root_dir/std/tls/tls.keel" 0
    verify_stage1 check "$root_dir/std/url/url.keel" 0
    verify_stage1 check "$root_dir/std/uuid/uuid.keel" 0
    local demo fixture
    for demo in std_ergonomics_demo std_core_backend_demo std_services_demo std_net_demo; do
        fixture="$root_dir/tests/fixtures/$demo"
        verify_stage1 run "$fixture.keel" 0 "$fixture.stdout"
    done
    verify_stage1 run "$root_dir/tests/fixtures/std_resilience_demo.keel" 0
    verify_stage1 run "$root_dir/tests/fixtures/std_sql_real_demo.keel" 0
    verify_stage1 run "$root_dir/tests/fixtures/std_eco_demo.keel" 0
    verify_stage1 run "$root_dir/tests/fixtures/std_http_prod_demo.keel" 0
    verify_stage1 run "$root_dir/tests/fixtures/std_os_crypto_time_demo.keel" 0
    verify_stage1 run "$root_dir/tests/fixtures/std_json_typed_demo.keel" 0
    verify_stage1 run "$root_dir/tests/fixtures/std_unique_resources_demo.keel" 0
    verify_stage1 run "$root_dir/tests/fixtures/std_v02_integration_demo.keel" 0
    verify_stage1 run "$root_dir/tests/fixtures/wg_lang_alloc_demo.keel" 0
    verify_stage1 run "$root_dir/tests/fixtures/std_foundations_demo.keel" 0
    verify_stage1 run "$root_dir/tests/fixtures/std_regex_url_os_demo.keel" 0
    verify_stage1 run "$root_dir/tests/fixtures/std_t0_ergo_demo.keel" 0
    verify_stage1 run "$root_dir/tests/fixtures/std_cli_pro_demo.keel" 0
    verify_stage1 run "$root_dir/tests/fixtures/std_sync_col_demo.keel" 0
    verify_stage1 run "$root_dir/tests/fixtures/std_http_sse_test_demo.keel" 0
    verify_stage1 run "$root_dir/tests/fixtures/std_ux_core_demo.keel" 0
    verify_stage1 run "$root_dir/tests/fixtures/std_ux_backend_demo.keel" 0
    verify_stage1 run "$root_dir/std/std_test.keel" 0
}

verify_cross_wave() {
    verify_stage1 run "$root_dir/tests/fixtures/coro_stackless_demo.keel" 0
    verify_stage1 check "$fixtures/coro_neg_with_err_suspend.keel" 1 E0220
    verify_stage1 run "$fixtures/generic_static_trait_call.keel" 0
    verify_stage1 check "$fixtures/generic_static_trait_neg.keel" 1 E0201
    verify_stage1 run "$fixtures/std_flat_submodule_import.keel" 0
}

verify_extension_imports() {
    local project="$work_dir/extension-imports"
    local source="$project/x/probe/probe.keel"
    mkdir -p "$project/src" "$project/x/probe"
    cat > "$source" <<'KEEL'
package x.probe
pub struct ExtensionProbe { pub value: i64 }
KEEL
    cat > "$project/src/main.keel" <<'KEEL'
package app
import x.probe.{ExtensionProbe}
pub fn read_probe(probe: ExtensionProbe) -> i64 { return probe.value }
KEEL
    # A nested source takes precedence over a flat source in the same root.
    printf 'package x.probe\n' > "$project/x/probe.keel"
    verify check "$project/src/main.keel" 0
    mv "$source" "$project/x/probe.keel"
    verify check "$project/src/main.keel" 0
    # Keep the exported type available when only nested metadata is present.
    "$stage0" check "$project/x/probe.keel" --emit-bmeta > "${source%.keel}.bmeta"
    mv "$project/x/probe.keel" "$project/probe-source.keel"
    verify check "$project/src/main.keel" 0
    mv "${source%.keel}.bmeta" "$project/x/probe.bmeta"
    verify check "$project/src/main.keel" 0
}

verify_bundled_extension_imports() {
    local project="$work_dir/bundled-extension" caller="$work_dir/extension-caller" prior="$PWD"
    local bundle="$work_dir/extension-bundle"
    mkdir -p "$project/src" "$caller/x/bundle_probe" "$bundle/bin" "$bundle/x/bundle_probe"
    cp "$stage1" "$bundle/bin/keelc$suffix"
    ln -s "$root_dir/std" "$bundle/std"
    ln -s "$build_dir" "$bundle/lib"
    local stage1="$bundle/bin/keelc$suffix"
    cat > "$bundle/x/bundle_probe/bundle_probe.keel" <<'KEEL'
package x.bundle_probe
pub fn bundled_answer() -> i64 { return 42 }
KEEL
    printf '{name: "bundled_extension", version: "0.1.0"}\n' > "$project/keel.mod"
    cat > "$project/src/main.keel" <<'KEEL'
package bundled_extension
import x.bundle_probe.{bundled_answer}
pub fn main() -> i64 {
    return bundled_answer() - 42
}
KEEL
    printf 'package x.bundle_probe\n' > "$caller/x/bundle_probe/bundle_probe.keel"
    verify_stage1 check "$project/src/main.keel" 0
    cd "$project"
    verify_stage1 build "$project" 0
    cd "$caller"
    verify_stage1 build "$project" 0
    cd "$prior"
}

verify_x_dependency() {
    local project="$work_dir/x-alias" dependency="$work_dir/x-dependency"
    mkdir -p "$project/src" "$dependency/src"
    cat > "$project/keel.mod" <<'KEEL'
{name: "x_alias", version: "0.1.0", deps: {x: {package: "x_dependency", path: "../x-dependency"}}}
KEEL
    printf '{name: "x_dependency", version: "0.1.0"}\n' > "$dependency/keel.mod"
    cat > "$dependency/src/lib.keel" <<'KEEL'
package x_dependency
pub fn x_answer() -> i64 { return 42 }
KEEL
    cat > "$dependency/src/pg.keel" <<'KEEL'
package x_dependency.pg
pub fn x_pg_answer() -> i64 { return 42 }
KEEL
    cat > "$project/src/main.keel" <<'KEEL'
package x_alias
import x
import x.pg
pub fn main() -> i64 {
    return x_answer() - x_pg_answer()
}
KEEL
    "$stage0" fetch "$project"
    verify build "$project" 0
}

verify_core() {
    verify_issue3
    verify_issue4
    verify_issue5
    verify_issue6
    verify_issue7
    verify_issue37
    verify_issue38
    verify_issue39
    verify_issue40
    verify_issue41
    verify_select
    verify_fmt
    verify_runtime
    verify_extension_imports
    verify_bundled_extension_imports
    verify_x_dependency
    verify_stdlib_batteries
}

verify_stage1_v02_case() {
    local command=$1 source="$fixtures/$2" expected=${3:-} status=0 failed=0
    ((total += 1))
    "$stage1" "$command" "$source" >v02.stdout 2>v02.stderr || status=$?
    if [[ $command == check && -n $expected ]]; then
        if ((status != 1)) || [[ $(primary_diagnostic v02.stderr) != "$expected" ]]; then failed=1; fi
    elif [[ -n $expected ]]; then
        if ((status != 101)) || ! grep -Fxq -- "keel runtime trap: $expected" <(sed 's/\r$//' v02.stderr); then failed=1; fi
    elif ((status != 0)); then
        failed=1
    elif [[ -f ${source%.keel}.stdout ]] && ! diff_stdout -u "${source%.keel}.stdout" v02.stdout; then
        failed=1
    fi
    if ((failed)); then
        printf 'FAIL Stage-1 %s %s (exit %d, expected %s)\n' "$command" "$2" "$status" "${expected:-success}" >&2
        cat -- v02.stderr >&2
        ((failures += 1))
    else
        ((passed_stage1 += 1))
        printf 'PASS Stage-1 %s %s\n' "$command" "$2"
    fi
}

verify_wa55_bmeta_closure() (
    local fixture="$fixtures/wa55_bmeta_closure"
    local package_dir=wa55-bmeta
    mkdir -- "$package_dir" || exit 1
    cp -- "$fixture/upstream.keel" "$package_dir/" || exit 1
    "$stage1" check "$package_dir/upstream.keel" --emit-bmeta > "$package_dir/upstream.bmeta" || exit 1
    "$stage1" check "$fixture/upstream_changed.keel" --emit-bmeta > "$package_dir/changed.bmeta" || exit 1
    if ! cmp -s "$package_dir/upstream.bmeta" "$package_dir/changed.bmeta"; then
        printf '  Unreferenced private pure helper changed the metadata bytes\n' >&2
        exit 1
    fi
    mv -- "$package_dir/upstream.keel" "$package_dir/producer.keel" || exit 1
    cp -- "$fixture/downstream.keel" "$fixture/leak.keel" "$package_dir/" || exit 1
    cd -- "$package_dir" || exit 1
    "$stage1" run downstream.keel >/dev/null 2>&1 || exit 1
    local status=0
    "$stage1" check leak.keel >leak.stdout 2>leak.stderr || status=$?
    if ((status != 1)) || [[ $(primary_diagnostic leak.stderr) != E0211 ]]; then
        printf '  Imported private comptime helper leaked into downstream scope\n' >&2
        exit 1
    fi
)

verify_wa55_kir_locs() (
    local package_dir=wa55-kir
    local source="$fixtures/wa55_pos_comptime_bitwise.keel"
    mkdir -- "$package_dir" || exit 1
    cd -- "$package_dir" || exit 1
    "$stage1" check "$source" --emit-kir=plain.kir || exit 1
    KEEL_KIR_LOCS=1 "$stage1" check "$source" --emit-kir=locs1.kir || exit 1
    KEEL_KIR_LOCS=1 "$stage1" check "$source" --emit-kir=locs2.kir || exit 1
    ! grep -q '^; @' plain.kir || exit 1
    cmp -s locs1.kir locs2.kir || exit 1
    grep -q '^; @file 0 "' locs1.kir || exit 1
    grep -q '^; @loc 0 ' locs1.kir || exit 1
)

verify_wb56_bmeta_composites() (
    local fixture="$fixtures/wb56_bmeta_composites"
    local package_dir=wb56-bmeta
    mkdir -- "$package_dir" || exit 1
    cp -- "$fixture/upstream.keel" "$package_dir/producer.keel" || exit 1
    "$stage1" check "$package_dir/producer.keel" --emit-bmeta > "$package_dir/wb56_producer.bmeta" || exit 1
    "$stage1" check "$package_dir/producer.keel" --emit-bmeta > "$package_dir/wb56_producer_again.bmeta" || exit 1
    cmp -s "$package_dir/wb56_producer.bmeta" "$package_dir/wb56_producer_again.bmeta" || exit 1
    grep -q '"consts":\[' "$package_dir/wb56_producer.bmeta" || exit 1
    grep -q '"name":"WINDOWS"' "$package_dir/wb56_producer.bmeta" || exit 1
    grep -q '"name":"TABLE"' "$package_dir/wb56_producer.bmeta" || exit 1
    cp -- "$fixture/downstream.keel" "$package_dir/" || exit 1
    cd -- "$package_dir" || exit 1
    "$stage1" run downstream.keel >/dev/null 2>&1 || exit 1
)

verify_wb56_static_kir() (
    local source="$fixtures/wb56_pos_comptime_static_kir.keel"
    "$stage1" check "$source" --emit-kir=wb56-static.kir || exit 1
    grep -Fq '(struct IpPrefix addr=(scalar u32 3232235520) prefix=(scalar u8 8))' wb56-static.kir || exit 1
    grep -Fq 'ARRAY_LIT $array' wb56-static.kir || exit 1
    grep -Fq '(enum Mode Slow 1 (scalar u8 7))' wb56-static.kir || exit 1
    "$stage1" run "$source" >/dev/null || exit 1
)

verify_s1_sound_ergo_demo() {
    local source="$root_dir/tests/fixtures/s1_sound_ergo_demo.keel" status=0 failed=0
    ((total += 1))
    "$stage1" run "$source" >demo.stdout 2>demo.stderr || status=$?
    if ((status != 0)); then
        failed=1
    elif ! diff_stdout -q "${source%.keel}.stdout" demo.stdout >/dev/null; then
        printf '  Demo stdout differs from the fixture\n' >&2
        diff_stdout -u -L Expected -L Stage-1 "${source%.keel}.stdout" demo.stdout >&2 || true
        failed=1
    fi
    if ((failed)); then
        printf 'FAIL Stage-1 run tests/fixtures/s1_sound_ergo_demo.keel (exit %d)\n' "$status" >&2
        cat -- demo.stderr >&2
        ((failures += 1))
    else
        ((passed_stage1 += 1))
        printf 'PASS Stage-1 run tests/fixtures/s1_sound_ergo_demo.keel\n'
    fi
}

verify_s1_sound_ergo() {
    verify_stage1_v02_case run s1_pos_mut_self_persists.keel
    verify_stage1_v02_case check s1_neg_mut_self_immutable.keel E0203
    verify_stage1_v02_case check s1_neg_dyn_ref_immutable.keel E0886
    verify_stage1_v02_case check s1_neg_closure_unique_leak.keel E0709
    verify_stage1_v02_case check s1_neg_closure_unhandled_result.keel E0711
    verify_stage1_v02_case check s1_neg_closure_capture_mutation.keel E0203
    verify_stage1_v02_case check s1_neg_closure_param_uninferrable.keel E0202
    verify_stage1_v02_case run s1_pos_for_in_slice_array.keel
    verify_stage1_v02_case run s1_pos_while_let.keel
    verify_stage1_v02_case run s1_pos_struct_shorthand.keel
    verify_stage1_v02_case run s1_pos_open_ranges.keel
    verify_stage1_v02_case run s1_pos_postfix_try.keel
    verify_stage1_v02_case run s1_pos_builtin_methods.keel
    verify_stage1_v02_case run s1_pos_assert_eq_eprintln.keel
    verify_stage1_v02_case run s1_pos_derive_json_wide.keel
    verify_stage1_v02_case run s1_pos_catch_match_resilience.keel
    verify_stage1_v02_case check s1_neg_catch_match_unhandled.keel E0846
    verify_stage1_v02_case check s1_neg_catch_match_unreachable.keel E0847
    verify_stage1_v02_case check s1_neg_catch_match_void_result.keel E0202
    verify_stage1_v02_case run s1_pos_catch_match_island.keel
    verify_s1_sound_ergo_demo
}

verify_s1_catch_match() {
    verify_stage1_v02_case run s1_pos_catch_match_resilience.keel
    verify_stage1_v02_case check s1_neg_catch_match_unhandled.keel E0846
    verify_stage1_v02_case check s1_neg_catch_match_unreachable.keel E0847
    verify_stage1_v02_case check s1_neg_catch_match_void_result.keel E0202
    verify_stage1_v02_case run s1_pos_catch_match_island.keel
}

verify_stage1_v02() {
    verify_stage1_v02_case run lang1_slicing_intrinsics.keel
    verify_stage1_v02_case run v02_neg_string_slice_bounds.keel 'slice range out of bounds'
    verify_stage1_v02_case run v02_neg_string_slice_utf8.keel 'slice range is not on UTF-8 character boundary'
    verify_stage1_v02_case run v02_neg_array_slice_bounds.keel 'slice range out of bounds'
    verify_stage1_v02_case run v02_neg_slice_reversed.keel 'slice range out of bounds'
    verify_stage1_v02_case run v02_neg_vec_iter_get_bounds.keel 'Vec index out of bounds'
    verify_stage1_v02_case run v02_neg_map_iter_get_bounds.keel 'HashMap index out of bounds'
    verify_stage1_v02_case check v02_neg_array_slice_escape.keel E0707
    verify_stage1_v02_case check v02_neg_typed_access_unsafe.keel E0223
    verify_stage1_v02_case run v02_neg_typed_allocation_size.keel 'typed allocation size out of range'
    verify_stage1_v02_case run lang3_closures_sugar.keel
    verify_stage1_v02_case run v02_neg_assert.keel 'assertion failed'
    verify_stage1_v02_case run v02_neg_assert_msg.keel 'invalid number: 42'
    verify_stage1_v02_case check v02_neg_try_conversion.keel E0202
    verify_stage1_v02_case check v02_neg_closure_conflicting_returns.keel E0202
    verify_stage1_v02_case check v02_neg_index_immutable.keel E0203
    verify_stage1_v02_case check v02_neg_iter_destructure.keel E0202
    verify_stage1_v02_case check v02_neg_capturing_callback.keel E0729
    verify_stage1_v02_case check v02_neg_closure_arena_escape.keel E0707
    verify_stage1_v02_case check v02_neg_indexed_vec_closure_escape.keel E0707
    verify_stage1_v02_case check v02_neg_indexed_slice_closure_escape.keel E0707
    verify_stage1_v02_case check v02_neg_method_receiver_closure_escape.keel E0707
    verify_stage1_v02_case check v02_neg_method_push_closure_escape.keel E0707
    verify_stage1_v02_case run v02_pos_closure_arena_placement.keel
    verify_stage1_v02_case run lang2_derive_macros.keel
    verify_stage1_v02_case check v02_neg_derive_display_trait.keel E0827
    verify_stage1_v02_case check v02_neg_derive_json_field.keel E0827
    verify_stage1_v02_case check v02_neg_derive_generic.keel E0827
    verify_stage1_v02_case run wa55_pos_comptime_bitwise.keel
    verify_stage1_v02_case check wa55_neg_comptime_shift_width.keel E0813
    verify_stage1_v02_case check wa55_neg_comptime_shift_negative.keel E0813
    verify_stage1_v02_case check wa55_neg_comptime_shift_u32.keel E0813
    verify_stage1_v02_case check wa55_neg_comptime_depth.keel E0813
    verify_stage1_v02_case check wa55_neg_comptime_private_noncomptime.keel E0811
    verify_stage1_v02_case run wb56_pos_comptime_result_struct.keel
    verify_stage1_v02_case run wb56_pos_comptime_crc_table.keel
    verify_stage1_v02_case run wb56_pos_comptime_composites.keel
    verify_stage1_v02_case check wb56_neg_comptime_unique.keel E0811
    verify_stage1_v02_case check wb56_neg_comptime_view.keel E0811
    verify_stage1_v02_case check wb56_neg_comptime_new.keel E0812
    verify_stage1_v02_case check wb56_neg_comptime_ref.keel E0812
    verify_stage1_v02_case check wb56_neg_comptime_quota.keel E0813
    verify_stage1_v02_case check wb56_neg_comptime_index_bounds.keel E0813
    verify_stage1_v02_case check wb56_neg_comptime_err.keel E0814
    verify_stage1_v02_case run wb56_pos_comptime_static_kir.keel
    verify_stage1_v02_case run wg_pos_multi_tuples.keel
    verify_stage1_v02_case check wg_neg_tuple_bounds.keel E0201
    verify_stage1_v02_case check wg_neg_tuple_arity.keel E0202
    verify_stage1_v02_case run wg_pos_annotation_option_field.keel
    verify_stage1_v02_case check wg_neg_annotation_option_type.keel E0803
    verify_stage1_v02_case run wg_pos_no_alloc_clean.keel
    verify_stage1_v02_case check wg_neg_no_alloc_violation.keel E0219
    verify_stage1_v02_case check wg_neg_no_alloc_new.keel E0219
    verify_stage1_v02_case check wg_neg_no_alloc_concat.keel E0219
    verify_stage1_v02_case check wg_neg_no_alloc_typed_alloc.keel E0219
    verify_stage1_v02_case check wg_neg_no_suspend_violation.keel E0220
    verify_stage1_v02_case run wg_pos_unique_handle.keel
    verify_stage1_v02_case check wg_neg_unique_forget_close.keel E0709
    verify_stage1_v02_case check wg_neg_unique_use_after_close.keel E0208

    ((total += 1))
    if verify_wa55_bmeta_closure; then
        ((passed_metadata += 1))
        printf 'PASS Stage-1 wa55_bmeta_closure\n'
    else
        printf 'FAIL Stage-1 wa55_bmeta_closure\n' >&2
        ((failures += 1))
    fi
    ((total += 1))
    if verify_wa55_kir_locs; then
        printf 'PASS Stage-1 wa55_kir_locs\n'
    else
        printf 'FAIL Stage-1 wa55_kir_locs\n' >&2
        ((failures += 1))
    fi
    ((total += 1))
    if verify_wb56_bmeta_composites; then
        ((passed_metadata += 1))
        printf 'PASS Stage-1 wb56_bmeta_composites\n'
    else
        printf 'FAIL Stage-1 wb56_bmeta_composites\n' >&2
        ((failures += 1))
    fi
    ((total += 1))
    if verify_wb56_static_kir; then
        printf 'PASS Stage-1 wb56_static_kir\n'
    else
        printf 'FAIL Stage-1 wb56_static_kir\n' >&2
        ((failures += 1))
    fi
}

verify_we57_native_kir() (
    local source="$fixtures/we57_pos_native_arrays.keel"
    local kir=we57-native.kir
    "$stage1" check "$source" --emit-kir="$kir" >/dev/null 2>&1 || exit 1
    grep -q 'ARRAY_LIT ' "$kir" || exit 1
    grep -q 'ARRAY_REPEAT ' "$kir" || exit 1
    grep -q 'ARRAY_GET ' "$kir" || exit 1
    grep -q 'ARRAY_SET ' "$kir" || exit 1
    if grep -q '\$array\..*\.get' "$kir"; then exit 1; fi
    if grep -q '\$array\..*\.set' "$kir"; then exit 1; fi
    if grep -q 'STRUCT \$array[^ ]* left:' "$kir"; then exit 1; fi
)

verify_we57() {
    verify_stage1_v02_case run we57_pos_native_arrays.keel
    verify_stage1_v02_case check we57_neg_array_const_oob.keel E0202
    verify_stage1_v02_case run we57_neg_array_dynamic_oob.keel 'fixed array index is out of bounds'

    verify_stage1_v02_case run we57_pos_meta_fields_variants.keel
    verify_stage1_v02_case run we57_pos_meta_builder.keel
    verify_stage1_v02_case check we57_neg_builder_missing_field.keel E0816
    verify_stage1_v02_case check we57_neg_meta_non_struct.keel E0815

    verify_stage1 run "$root_dir/tests/fixtures/table_row_meta_demo.keel" 0

    ((total += 1))
    if verify_we57_native_kir; then
        printf 'PASS Stage-1 we57_native_kir\n'
    else
        printf 'FAIL Stage-1 we57_native_kir (native array ops or binary-tree helpers)\n' >&2
        ((failures += 1))
    fi
}

verify_wf() {
    verify_stage1_v02_case check wf_neg_mut_self_nested_immut.keel E0203
    verify_stage1_v02_case run wf_pos_mut_self_nested.keel
    verify_stage1_v02_case run wf_pos_comptime_for_zero_trip.keel
    verify_stage1_v02_case run wf_pos_builder_comptime_for.keel
    verify_stage1_v02_case check wf_neg_builder_conditional_init.keel E0816
    verify_stage1_v02_case run wf_pos_comptime_p2.keel
    verify_stage1_v02_case run wf_pos_derive_json_usize.keel
}

verify_mgr() {
    verify_stage1 run "$root_dir/tests/fixtures/custom_managers_demo.keel" 0
    verify_stage1 run "$fixtures/wg2_mgr_pos_quota.keel" 0
    verify_stage1 run "$fixtures/wg2_mgr_pos_pool.keel" 0
    verify_stage1 run "$fixtures/wg2_mgr_pos_task_limit.keel" 0
    verify_stage1 run "$fixtures/wg2_mgr_pos_err_isolate.keel" 0
    verify_stage1 run "$fixtures/wg2_mgr_pos_composite.keel" 0
    verify_stage1_v02_case run wg2_mgr_trap_strict_propagates.keel 'fatal via strict manager'
    verify_stage1 check "$fixtures/wg2_mgr_neg_not_a_manager.keel" 1 E0733
    verify_stage1 check "$fixtures/wg2_mgr_neg_mem_not_manager.keel" 1 E0202
    verify_stage1 check "$fixtures/wg2_mgr_neg_task_not_manager.keel" 1 E0202
    verify_stage1 check "$fixtures/wg2_mgr_neg_err_not_manager.keel" 1 E0202
}

verify_wfix_d() {
    verify_stage1_v02_case run wfixd_pos_short_circuit_rhs.keel
    verify_stage1_v02_case check wfixd_neg_with_err_return.keel E0202
    verify_stage1_v02_case run wfixd_pos_with_err_nested_capture.keel
    verify_stage1_v02_case check wfixd_neg_annotation_option_err.keel E0803
}

verify_v1() {
    local source name code
    for source in \
        "$fixtures"/v1_p0_s1_*.keel \
        "$fixtures"/v1_p1_s1_*.keel \
        "$fixtures"/v1_p1_std_*.keel \
        "$fixtures"/v1_p1_bmeta_*.keel \
        "$fixtures"/v1_hardening_s1_*.keel \
        "$fixtures/v1_p0_s0_enum_snapshot.keel" \
        "$fixtures/v1_p0_s0_mvs.keel" \
        "$root_dir/tests/fixtures/v1_spring_aop_replacement.keel"; do
        name=${source##*/}
        case "$name" in
            v1_hardening_s1_bounded_containers.keel)
                verify run "$source" 0
                continue
                ;;
            v1_hardening_s1_bounded_containers*_e[0-9][0-9][0-9][0-9].keel)
                code=${name%.keel}
                verify check "$source" 1 "E${code##*_e}" '' '' true
                continue
                ;;
            v1_hardening_s1_effects_bmeta.keel)
                ((total += 1))
                if emit_bmeta "$source" v1-effects.bmeta &&
                    grep -Fq '"effect_mask":7' v1-effects.bmeta; then
                    ((passed_metadata += 1))
                    printf 'PASS Stage-0/Stage-1 conditional effects metadata\n'
                else
                    printf 'FAIL Stage-0/Stage-1 conditional effects metadata\n' >&2
                    ((failures += 1))
                fi
                continue
                ;;
            v1_hardening_s1_*_e[0-9][0-9][0-9][0-9].keel)
                code=${name%.keel}
                code=$(printf '%s' "${code##*_}" | tr e E)
                ;;
            v1_p0_s1_neg_ref_storage.keel) code=E0901 ;;
            v1_p0_s1_neg_frozen_write.keel|v1_p0_s1_neg_ref_upgrade.keel) code=E0902 ;;
            v1_p0_s1_neg_downgrade.keel|v1_p1_s1_isolate_tempro_neg.keel) code=E0903 ;;
            v1_p0_s1_neg_pinned.keel) code=E0904 ;;
            v1_p0_s1_neg_buffer_escape.keel|v1_p0_s1_neg_evacuate_reference.keel|\
            v1_p0_s1_neg_mode_crossing.keel|v1_p0_s1_neg_spawn_result.keel) code=E0905 ;;
            v1_p0_s1_neg_slice_storage.keel) code=E0906 ;;
            v1_p0_s1_neg_arena_error.keel) code=E0907 ;;
            v1_p0_s1_neg_cross_island.keel|v1_p0_s1_neg_cross_write.keel|\
            v1_p0_s1_neg_parallel_allocation.keel|v1_p0_s1_neg_spawn_capture.keel) code=E0908 ;;
            v1_p0_s1_neg_overlap.keel) code=E0909 ;;
            v1_p1_s1_using_neg.keel) code=E0910 ;;
            v1_p1_s1_isolate_crossing_neg.keel|v1_p1_s1_isolate_mut_neg.keel) code=E0911 ;;
            v1_p1_s1_error_manager_neg.keel) code=E0912 ;;
            v1_p1_s1_generic_bound_neg.keel) code=E0913 ;;
            v1_p1_s1_effects_header_neg.keel|v1_p1_s1_effects_of_neg.keel) code=E0914 ;;
            v1_p1_s1_meta_fields_neg.keel) code=E0915 ;;
            *)
                if [[ -f ${source%.keel}.stdout ]]; then
                    verify_stage1 run "$source" 0
                else
                    printf 'FAIL v1 fixture %s has no expected stdout or diagnostic\n' "$name" >&2
                    ((total += 1, failures += 1))
                fi
                continue
                ;;
        esac
        verify_stage1 check "$source" 1 '' "$code"
    done
}

report_summary() {
    local passed=$((total - failures))
    printf '%d/%d cases passed\n' "$passed" "$total"
    if [[ $gate == all ]]; then
        # Includes separately run optimizer, diagnostic, and codegen checks.
        local specialized=$((passed - passed_dual_verify - passed_stage0_verify - passed_stage1 - passed_fmt - passed_metadata))
        printf 'Breakdown (passed) | dual-compiler verify=%d | Stage-0-only verify=%d | Stage-1-only=%d | fmt=%d | metadata=%d | specialized=%d | total=%d\n' \
            "$passed_dual_verify" "$passed_stage0_verify" "$passed_stage1" "$passed_fmt" "$passed_metadata" "$specialized" "$passed"
    fi
    ((failures == 0))
}

case "$gate" in
    issue3) verify_issue3 ;;
    issue4) verify_issue4 ;;
    issue5) verify_issue5 ;;
    issue6) verify_issue6 ;;
    issue7) verify_issue7 ;;
    issue37) verify_issue37 ;;
    issue38) verify_issue38 ;;
    issue39) verify_issue39 ;;
    issue40) verify_issue40 ;;
    issue41) verify_issue41 ;;
    select) verify_select ;;
    fmt) verify_fmt ;;
    struct-defaults) verify_struct_field_defaults ;;
    stdlib-batteries) verify_stdlib_batteries ;;
    stage1-v02) verify_stage1_v02 ;;
    s1-sound-ergo) verify_s1_sound_ergo ;;
    s1-catch-match) verify_s1_catch_match ;;
    cross-wave) verify_cross_wave ;;
    we57) verify_we57 ;;
    wf) verify_wf ;;
    mgr) verify_mgr ;;
    stage1-core) verify_core ;;
    v1) verify_v1 ;;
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
if ! $stage0_only; then
    verify_stage1 run "$examples/backend_service/main.keel" 0
fi

if [[ $gate == all ]]; then
    if $stage0_only; then
        verify_runtime
        verify_fmt
    else
        verify_core
        verify_stage1_v02
        verify_s1_sound_ergo
        verify_cross_wave
        verify_we57
        verify_wf
        verify_mgr
        verify_struct_field_defaults
        verify_wfix_d
        verify_v1
    fi
    verify check "$fixtures/rfc2_pos_lazy_type.keel" 0
    verify check "$fixtures/rfc2_neg_lazy_type.keel" 1 E0920
    verify run "$fixtures/rfc2_context_identity.keel" 0
    verify check "$root_dir/tests/fail/bad_syntax.keel" 1 E0120
    verify check "$root_dir/tests/fail/move_and_pure.keel" 1 E0209
    verify check "$root_dir/tests/fail/unhandled_result.keel" 1 E0203
fi

verify check "$fixtures/neg_import_cycle/a.keel" 1 E0150
for source in "$fixtures"/neg_*.keel; do
    case "${source##*/}" in
        neg_v1_gen.keel|neg_v1_yield.keel|neg_v1_yield_type.keel) verify check "$source" 1 E0860 ;;
        neg_v1_unbound_generic.keel|neg_v1_unbound_none.keel) verify check "$source" 1 E0202 ;;
        neg_v1_derive_copy_from.keel) verify check "$source" 1 E0827 ;;
        neg_v1_derive_cli.keel) verify check "$source" 1 E0827 ;;
        neg_v1_arg.keel|neg_v1_cli.keel|neg_v1_config.keel) verify check "$source" 1 E0800 ;;
        neg_v1_unroll.keel|neg_v1_simd.keel|neg_v1_prefetch.keel|neg_v1_multiversion.keel)
            verify check "$source" 1 E0800 '' "suspended in the v1.0 kernel" ;;
        neg_v1_legacy_error_union.keel) verify check "$source" 1 E0121 ;;
        neg_sema_immut.keel) verify check "$source" 1 E0203 ;;
        neg_sema_undef.keel) verify check "$source" 1 E0201 ;;
        neg_sema_type.keel) verify check "$source" 1 E0202 ;;
        neg_match_arity.keel) verify check "$source" 1 E0844 ;;
        neg_match_nonexhaustive.keel) verify check "$source" 1 E0846 ;;
        neg_struct_bad_field.keel) verify check "$source" 1 E0201 ;;
        neg_struct_immut_field.keel) verify check "$source" 1 E0203 ;;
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
