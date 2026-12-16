#!/usr/bin/env bash
set -euo pipefail
shopt -s nullglob

usage() {
    printf 'Usage: bash %s <build_dir> [--gate=step12|all|golden|v1|v05|stage1-core|stage1-v02|s1-sound-ergo|cross-wave|we57|wf|mgr|struct-defaults|issue3|issue4|issue5|issue6|issue7|issue37|issue38|issue39|issue40|issue41|select|fmt|stdlib-batteries]\n' "${0##*/}"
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
for arg in "$@"; do
    case "$arg" in
        --gate=step12|--gate=all|--gate=golden|--gate=v1|--gate=v05|--gate=stage1-core|--gate=stage1-v02|--gate=s1-sound-ergo|--gate=cross-wave|--gate=we57|--gate=wf|--gate=mgr|--gate=struct-defaults|--gate=issue3|--gate=issue4|--gate=issue5|--gate=issue6|--gate=issue7|--gate=issue37|--gate=issue38|--gate=issue39|--gate=issue40|--gate=issue41|--gate=select|--gate=fmt|--gate=stdlib-batteries)
            gate=${arg#--gate=}
            ;;
        *) usage >&2; exit 2 ;;
    esac
done

if [[ -z ${PARITY_JOBS:-} ]]; then
    if [[ $(uname -s) == Linux ]]; then
        parity_jobs=4
    else
        parity_jobs=1
    fi
else
    parity_jobs=$PARITY_JOBS
fi
if [[ ! $parity_jobs =~ ^[1-9][0-9]*$ ]]; then
    printf 'Invalid PARITY_JOBS=%s (expected a positive integer)
' "$parity_jobs" >&2
    exit 2
fi

root_dir="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
if ! build_dir="$(CDPATH= cd -- "$build_arg" && pwd -P)"; then
    exit 2
fi
suffix=
case "$(uname -s)" in
    MINGW*|MSYS*|CYGWIN*) suffix=.exe ;;
esac
stage1="$build_dir/kova$suffix"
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

require_compiler "$stage1"
if [[ $gate == golden ]]; then
    exec python3 "$root_dir/tests/stage1_golden_sentinels.py" "$stage1"
fi

work_dir="$(mktemp -d "$build_dir/keel-stage1-parity.XXXXXXXX")"
export TMPDIR="$work_dir"
trap 'rm -rf -- "$work_dir"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
cd -- "$work_dir"

primary_diagnostic() {
    awk '
        /^error\[E[0-9]+\]:/ {
            if (code != "") exit
            code = substr($0, 7, index($0, "]") - 7)
            next
        }
        code != "" && /^  --> .*\.kova:[1-9][0-9]*:[1-9][0-9]*$/ {
            print code
            exit
        }
        /\.kova:[1-9][0-9]*:[1-9][0-9]*: error\[E[0-9]+\]:/ {
            match($0, /: error\[E[0-9]+\]:/)
            print substr($0, RSTART + 8, RLENGTH - 10)
            exit
        }
    ' "$1"
}

verify_marked_diagnostics() {
    local source=$1 stderr=$2 code=$3
    awk -v name="${source##*/}" -v code="$code" '
        FNR == NR {
            if ($0 ~ ("// expect " code "$")) expected[FNR] = 1
            next
        }
        /^error\[E[0-9]+\]:/ { active = index($0, "error[" code "]:") == 1 }
        /^  --> / || /: error\[E[0-9]+\]:/ {
            if (!match($0, /[^ \/:]+\.kova:[0-9]+:[0-9]+/)) next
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

total=0
failures=0
passed_stage1=0
passed_fmt=0
passed_metadata=0
verify() {
    local command=$1 source=$2 expected=$3 code=${4:-any}
    local expected_stdout=${5:-} diagnostic_text=${6:-} marked_diagnostics=${7:-false}
    verify_stage1 "$command" "$source" "$expected" "$expected_stdout" "$code" \
        '' '' "$diagnostic_text" "$marked_diagnostics"
}

verify_stage1() {
    local command=$1 source=$2 expected=$3 expected_stdout=${4:-} expected_code=${5:-}
    local skip_status=${6:-} compiler_flag=${7:-}
    local diagnostic_text=${8:-} marked_diagnostics=${9:-false}
    local label="${source#"$root_dir"/}" status=0 failed=0 primary
    local command_line=("$stage1" "$command" "$source")
    if [[ -n $compiler_flag ]]; then
        label="$label ($compiler_flag)"
        command_line+=("$compiler_flag")
    fi
    if [[ -z $expected_stdout && -f ${source%.kova}.stdout ]]; then
        expected_stdout="${source%.kova}.stdout"
    fi
    ((total += 1))

    if [[ ! -f $source && ! ( $command == build && -d $source ) ]]; then
        printf 'FAIL Stage-1 %s %s (source missing)\n' "$command" "$label" >&2
        ((failures += 1))
        return
    fi

    "${command_line[@]}" >stage1.stdout 2>stage1.stderr || status=$?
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
        if [[ -z $primary || ( $expected_code != any && $primary != "$expected_code" ) ]]; then
            printf '  Stage-1 primary diagnostic %s, expected %s with a source span\n' \
                "${primary:-missing}" "${expected_code/any/an error}" >&2
            failed=1
        fi
    elif [[ $command == run && -n $expected_stdout ]] && ! cmp -s "$expected_stdout" stage1.stdout; then
        printf '  Stage-1 stdout differs from the fixture\n' >&2
        diff -u -L Expected -L Stage-1 "$expected_stdout" stage1.stdout >&2 || true
        failed=1
    fi

    if [[ -n $diagnostic_text ]] && ! grep -Fq -- "$diagnostic_text" stage1.stderr; then
        printf '  Expected diagnostic text: %s\n' "$diagnostic_text" >&2
        failed=1
    fi
    if $marked_diagnostics; then
        verify_marked_diagnostics "$source" stage1.stderr "$expected_code" || failed=1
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
    verify run "$fixtures/core_i3_pos_scalars.kova" 0
    verify check "$fixtures/core_i3_neg_implicit_conv.kova" 1 E0202
    verify check "$fixtures/core_i3_neg_lit_overflow.kova" 1 E0202
    verify run "$fixtures/core_i3_pos_error_unions.kova" 0
    verify check "$fixtures/core_i3_neg_ambiguous_dot.kova" 1 E0205
    verify check "$fixtures/core_i3_neg_distinct_unions.kova" 1 E0202
}

bmeta_fingerprint() {
    sed -En 's/.*"fingerprint"[[:space:]]*:[[:space:]]*"([[:xdigit:]]{16})".*/\1/p' "$1"
}

emit_bmeta() {
    local source=$1 output=$2
    "$stage1" check "$source" --emit-bmeta > "$output" && [[ -s $output ]]
}

verify_bmeta() (
    local fixture=$1
    local source=${fixture##*/}
    local baseline private_edit public_edit
    mkdir -- bmeta && cd -- bmeta && cp -- "$fixture" "$source" || exit 1

    emit_bmeta "$source" baseline.bmeta || exit 1
    sed -e 's/A public price quote\./A price quote with an internal adjustment./' \
        -e 's/return amount + 1/return amount + 2/' "$source" > edited.kova || exit 1
    if ! grep -Fxq '// A price quote with an internal adjustment.' edited.kova ||
       ! grep -Fxq '    return amount + 2' edited.kova; then
        printf '  Could not apply the comment and private body edits\n' >&2
        exit 1
    fi
    mv -- edited.kova "$source" || exit 1
    emit_bmeta "$source" private.bmeta || exit 1

    sed 's/pub fn quote(amount: i64)/pub fn quote(amount: i64, quantity: i64)/' \
        "$source" > edited.kova || exit 1
    mv -- edited.kova "$source" || exit 1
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
    verify run "$fixtures/core_i4_pos_pkg_vis/main.kova" 0
    verify check "$fixtures/core_i4_neg_priv_fn/main.kova" 1 E0211
    verify check "$fixtures/core_i4_neg_priv_struct_lit/main.kova" 1 E0212
    verify check "$fixtures/core_i4_neg_priv_struct_spread/main.kova" 1 E0212
    verify check "$fixtures/core_i4_neg_mut_global.kova" 1 E0213

    local fixture="$fixtures/core_i4_pos_bmeta.kova"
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
    verify run "$fixtures/core_i5_pos_value_eq.kova" 0
    verify check "$fixtures/core_i5_neg_value_mut_field.kova" 1 E0203
    verify check "$fixtures/core_i5_neg_value_float_eq.kova" 1 E0715
    verify run "$fixtures/core_i5_pos_view_local.kova" 0
    verify check "$fixtures/core_i5_neg_view_new.kova" 1 E0920
    verify check "$fixtures/core_i5_neg_view_escape.kova" 1 E0920
    verify run "$fixtures/core_i5_pos_move_reinit.kova" 0
    verify check "$fixtures/core_i5_neg_move_straight.kova" 1 E0208
    verify check "$fixtures/core_i5_neg_move_branch.kova" 1 E0208
    verify check "$fixtures/core_i5_neg_move_loop.kova" 1 E0208
    verify check "$fixtures/core_i5_neg_move_defer.kova" 1 E0208
}

verify_issue6() {
    verify run "$fixtures/core_i6_pos_effects_context.kova" 0
    verify check "$fixtures/core_i6_neg_orphan/main.kova" 1 E0720
    verify check "$fixtures/core_i6_neg_overlap.kova" 1 E0721
    verify check "$fixtures/core_i6_neg_missing_assoc.kova" 1 E0722
    verify check "$fixtures/core_i6_neg_missing_method.kova" 1 E0723
    verify check "$fixtures/core_i6_neg_weakened_effects.kova" 1 E0724
    verify check "$fixtures/core_i6_neg_impl_signature.kova" 1 E0724
    verify check "$fixtures/core_i6_neg_no_suspend.kova" 1 E0886
    verify check "$fixtures/core_i6_neg_no_alloc.kova" 1 E0219
    verify check "$fixtures/core_i6_neg_pure.kova" 1 E0209
    verify check "$fixtures/core_i6_neg_function_effect.kova" 1 E0729
    verify check "$fixtures/core_i6_neg_domain_rebind.kova" 1 E0730
    verify check "$fixtures/core_i6_neg_key_payload.kova" 1 E0733
    verify check "$fixtures/core_i6_neg_key_duplicate.kova" 1 E0732
    verify check "$fixtures/core_i6_neg_key_lookup.kova" 1 E0733
    verify check "$fixtures/core_i6_neg_key_binding.kova" 1 E0733
    verify_issue6_bmeta
}

verify_issue6_bmeta() {
    local fixture_dir="$fixtures/core_i6_bmeta"
    local package_dir=issue6-bmeta
    local label="${fixture_dir#"$root_dir"/}/api.kova"
    mkdir -- "$package_dir"

    ((total += 1))
    if emit_bmeta "$fixture_dir/api.kova" "$package_dir/api.bmeta"; then
        ((passed_metadata += 1))
        printf 'PASS check --emit-bmeta %s\n' "$label"
    else
        printf 'FAIL check --emit-bmeta %s\n' "$label" >&2
        ((failures += 1))
        return
    fi

    cp -- "$fixture_dir/consumer.kova" "$fixture_dir/overlap.kova" "$package_dir/"
    verify check "$package_dir/consumer.kova" 0
    verify check "$package_dir/overlap.kova" 1 E0721
}

verify_issue7() {
    verify run "$fixtures/core_i7_pos_annotations_comptime.kova" 0
    verify check "$root_dir/core/obs/task_context.kova" 0
    verify check "$fixtures/core_i7_neg_unknown_annotation.kova" 1 E0800
    verify check "$fixtures/core_i7_neg_annotation_target.kova" 1 E0801
    verify check "$fixtures/core_i7_neg_annotation_conflict.kova" 1 E0802
    verify check "$fixtures/core_i7_neg_annotation_argument.kova" 1 E0803
    verify check "$fixtures/core_i7_neg_annotation_schema.kova" 1 E0804
    verify check "$fixtures/core_i7_neg_allow_reason.kova" 1 E0805
    verify check "$fixtures/core_i7_neg_allow_forbidden.kova" 1 E0920
    verify check "$fixtures/core_i7_neg_policy_hard_error.kova" 1 E0807
    verify check "$fixtures/core_i7_neg_policy_unknown_rule.kova" 1 E0808
    verify check "$fixtures/core_i7_neg_preview_disabled.kova" 1 E0920
    verify check "$fixtures/core_i7_neg_must_use_denied.kova" 1 E0809
    verify check "$fixtures/core_i7_neg_comptime_effect.kova" 1 E0811
    verify check "$fixtures/core_i7_neg_comptime_budget.kova" 1 E0812
    verify check "$fixtures/core_i7_neg_comptime_arithmetic.kova" 1 E0813
    verify check "$fixtures/core_i7_neg_comptime_parse.kova" 1 E0814
    verify check "$fixtures/core_i7_neg_repr_transparent.kova" 1 E0815
    verify check "$fixtures/core_i7_neg_alignment.kova" 1 E0920
    verify check "$fixtures/core_i7_neg_export_duplicate.kova" 1 E0818
    verify check "$fixtures/core_i7_neg_tail_pending_defer.kova" 1 E0920
    verify check "$fixtures/core_i7_neg_validate_constraint.kova" 1 E0920
    verify check "$fixtures/core_i7_neg_invariant_type.kova" 1 E0891
    verify check "$fixtures/core_i7_neg_error_payload.kova" 1 E0920
    verify check "$fixtures/core_i7_neg_unknown_derive.kova" 1 E0827
}

verify_plain_ref_codegen() {
    local source="$fixtures/pos_v1_plain_ref.kova"
    ((total += 1))
    if "$stage1" check "$source" --emit-llvm >plain-ref.ll 2>plain-ref.stderr &&
        grep -Eq '^define .*@keel_fn_read_entry\(ptr ' plain-ref.ll &&
        grep -Fq 'load i64' plain-ref.ll &&
        ! grep -Eq '@keel_(borrow_(read|write)_begin|chunk_validate|copy_visit_(enter|leave))' plain-ref.ll; then
        printf 'PASS unguarded ref dereference (%s)\n' "${stage1##*/}"
    else
        printf 'FAIL unguarded ref dereference (%s)\n' "${stage1##*/}" >&2
        cat -- plain-ref.stderr >&2
        ((failures += 1))
    fi
}

verify_issue37() {
    verify run "$fixtures/core_i37_pos_ownership.kova" 0
    verify_plain_ref_codegen
    verify check "$fixtures/core_i37_neg_retired_value.kova" 1 E0700
    local signature
    for signature in fn extern trait impl fn_type; do
        verify check "$fixtures/core_i37_neg_arrowless_$signature.kova" 1 E0701
    done
    verify check "$fixtures/core_i37_neg_retired_context_value.kova" 1 E0702
    verify check "$fixtures/core_i37_neg_retired_arena.kova" 1 E0703
    verify check "$fixtures/core_i37_neg_bad_manager.kova" 1 E0705
    verify check "$fixtures/core_i37_neg_ref_write.kova" 1 E0706
    verify check "$fixtures/core_i37_neg_ref_escape.kova" 1 E0712
    verify check "$fixtures/core_i37_neg_unique_leak.kova" 1 E0709
    verify check "$fixtures/core_i37_neg_result_copy.kova" 1 E0710
    verify check "$fixtures/core_i37_neg_result_discard.kova" 1 E0711
    verify check "$fixtures/core_i37_neg_view_storage.kova" 1 E0920
    verify check "$fixtures/core_i37_neg_unique_copy.kova" 1 E0713
    verify check "$fixtures/core_i37_neg_unique_new.kova" 1 E0714
    verify check "$fixtures/core_i37_neg_unique_equality.kova" 1 E0715
    verify check "$fixtures/core_i37_neg_unique_use_after_move.kova" 1 E0208
    verify check "$fixtures/core_i37_neg_retired_may_suspend.kova" 1 E0725
}

verify_issue38() {
    local template="$fixtures/core_i38_pos_templates"
    verify run "$template.kova" 0 '' "$template.stdout"
    verify check "$fixtures/core_i38_neg_log.kova" 1 E0920
    verify check "$fixtures/core_i38_neg_stray_brace.kova" 1 E0830
    verify check "$fixtures/core_i38_neg_empty_hole.kova" 1 E0831
    verify check "$fixtures/core_i38_neg_precision.kova" 1 E0832
    verify check "$fixtures/core_i38_neg_alloc.kova" 1 E0834
    verify check "$fixtures/core_i38_neg_sql_comment.kova" 1 E0920
    verify check "$fixtures/core_i38_neg_cmd_program.kova" 1 E0920
}

verify_issue39() {
    verify run "$fixtures/core_i39_pos_const_generics.kova" 0
    verify check "$fixtures/core_i39_neg_const_param_type.kova" 1 E0870
    verify check "$fixtures/core_i39_neg_const_arithmetic.kova" 1 E0871
    verify check "$fixtures/core_i39_neg_const_nonconstant.kova" 1 E0872
    verify check "$fixtures/core_i39_neg_const_negative.kova" 1 E0873
    verify check "$fixtures/core_i39_neg_const_overflow.kova" 1 E0873
    verify check "$fixtures/core_i39_neg_const_conflict.kova" 1 E0874
}

verify_issue40() {
    verify_enum_dyn_trait
    verify run "$fixtures/core_i40_pos_dyn_trait.kova" 0
    verify check "$fixtures/core_i40_neg_dyn_no_impl.kova" 1 E0880
    verify check "$fixtures/core_i40_neg_dyn_missing_assoc.kova" 1 E0882
    verify check "$fixtures/core_i40_neg_dyn_object_safety.kova" 1 E0884
    verify check "$fixtures/core_i40_neg_dyn_empty.kova" 1 E0885
    verify check "$fixtures/core_i40_neg_dyn_mutability.kova" 1 E0886
    verify check "$fixtures/core_i40_neg_dyn_no_suspend.kova" 1 E0886
    verify check "$fixtures/core_i40_neg_dyn_no_alloc.kova" 1 E0886
    verify check "$fixtures/core_i40_neg_dyn_pure.kova" 1 E0886
}

verify_enum_dyn_trait() {
    local source="$fixtures/enum_dyn_trait.kova"
    local negative="$fixtures/enum_dyn_trait_neg.kova"
    local expected="$fixtures/enum_dyn_trait.stdout"
    local optimizer label status

    verify run "$source" 0
    verify check "$negative" 1 E0880

    for optimizer in 0 3; do
        label="${stage1##*/} -O$optimizer ${source#"$root_dir"/}"
        ((total += 1))
        status=0
        "$stage1" run --opt="$optimizer" "$source" >enum_dyn.stdout 2>enum_dyn.stderr || status=$?
        if ((status != 0)) || ! cmp -s "$expected" enum_dyn.stdout; then
            printf 'FAIL %s (exit %d)\n' "$label" "$status" >&2
            cat -- enum_dyn.stderr >&2
            ((failures += 1))
        else
            printf 'PASS %s\n' "$label"
        fi
    done

    label="${stage1##*/} diagnostics ${negative#"$root_dir"/}"
    ((total += 1))
    status=0
    "$stage1" check "$negative" >enum_dyn_neg.stdout 2>enum_dyn_neg.stderr || status=$?
    if ((status != 1)) || ! grep -q 'E0880' enum_dyn_neg.stderr ||
        ! grep -q 'E0886' enum_dyn_neg.stderr || ! grep -q 'E0712' enum_dyn_neg.stderr ||
        ! grep -q 'E0883' enum_dyn_neg.stderr; then
        printf 'FAIL %s (exit %d)\n' "$label" "$status" >&2
        cat -- enum_dyn_neg.stderr >&2
        ((failures += 1))
    else
        printf 'PASS %s\n' "$label"
    fi
}

verify_issue41() {
    verify run "$fixtures/core_i41_pos_patterns_guards.kova" 0
    verify check "$fixtures/core_i41_neg_or_bindings.kova" 1 E0840
    verify check "$fixtures/core_i41_neg_struct_field.kova" 1 E0841
    verify check "$fixtures/core_i41_neg_slice_rest.kova" 1 E0842
    verify check "$fixtures/core_i41_neg_byte_width.kova" 1 E0843
    verify check "$fixtures/core_i41_neg_byte_subject.kova" 1 E0843
    verify check "$fixtures/core_i41_neg_guard_move.kova" 1 E0845
    verify check "$fixtures/core_i41_neg_guard_mutation.kova" 1 E0845
    verify check "$fixtures/core_i41_neg_guard_exhaustiveness.kova" 1 E0846
    verify check "$fixtures/core_i41_neg_unreachable_arm.kova" 1 E0847
}

verify_select() {
    verify run "$fixtures/core_m2_pos_select.kova" 0
    verify check "$fixtures/core_m2_neg_select_empty.kova" 1 E0850
    verify check "$fixtures/core_m2_neg_select_channel.kova" 1 E0851
    verify check "$fixtures/core_m2_neg_select_payload.kova" 1 E0852
    verify check "$fixtures/core_m2_neg_select_tick.kova" 1 E0853
    verify check "$fixtures/core_m2_neg_select_arm_types.kova" 1 E0854
}

verify_format_roundtrip() {
    local source=$1 formatted="formatter/${1##*/}"
    cp -- "$source" "$formatted" &&
        "$stage1" fmt "$formatted" &&
        cp -- "$formatted" "$formatted.once" &&
        "$stage1" fmt "$formatted" &&
        diff -u "$formatted.once" "$formatted" &&
        "$stage1" fmt --check "$formatted"
}

verify_fmt() {
    local source label
    local retired="$fixtures/neg_v1_legacy_error_union.kova"
    ((total += 1))
    if ! "$stage1" fmt --check "$retired" >fmt.stdout 2>fmt.stderr &&
        grep -Fq 'use `Result[T, E]`' fmt.stderr; then
        ((passed_fmt += 1))
        printf 'PASS fmt retired error-union syntax (%s)\n' "${stage1##*/}"
    else
        printf 'FAIL fmt retired error-union syntax (%s)\n' "${stage1##*/}" >&2
        ((failures += 1))
    fi
    mkdir -- formatter
    for source in "$fixtures"/core_{m2,i39,i40}_*.kova \
        "$fixtures/core_i7_pos_annotations_comptime.kova" \
        "$fixtures/core_i38_pos_templates.kova" \
        "$fixtures/core_i41_pos_patterns_guards.kova" \
        "$fixtures/struct_field_defaults.kova" \
        "$fixtures/generic_static_trait_call.kova" \
        "$examples/backend_service/main.kova"; do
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
    cp -- "$fixture_dir/lib.kova" "$fixture_dir/main.kova" "$fixture_dir/neg_private.kova" "$package_dir/"

    ((total += 1))
    if emit_bmeta "$package_dir/lib.kova" "$package_dir/lib.bmeta" &&
        grep -Fq '"name":"port","type":"i64","default":"5432"' "$package_dir/lib.bmeta" &&
        grep -Fq '"name":"tls","type":"bool","default":"false"' "$package_dir/lib.bmeta"; then
        ((passed_metadata += 1))
        printf 'PASS check --emit-bmeta %s\n' "${fixture_dir#"$root_dir"/}/lib.kova"
    else
        printf 'FAIL check --emit-bmeta %s (default metadata missing)\n' "${fixture_dir#"$root_dir"/}/lib.kova" >&2
        ((failures += 1))
        return
    fi

    mv -- "$package_dir/lib.kova" "$package_dir/lib.source"
    verify run "$package_dir/main.kova" 0 '' "$fixture_dir/main.stdout"
    verify check "$package_dir/neg_private.kova" 1 E0212

    sed 's/pub port: i64 = 5432,/pub port: i64 = 5433,/' "$package_dir/lib.source" > "$package_dir/changed.kova"
    if ! grep -Fxq '    pub port: i64 = 5433,' "$package_dir/changed.kova"; then
        printf 'FAIL check --emit-bmeta %s (could not edit the public default)\n' "${fixture_dir#"$root_dir"/}/lib.kova" >&2
        ((failures += 1))
        return
    fi
    ((total += 1))
    if ! emit_bmeta "$package_dir/changed.kova" "$package_dir/changed.bmeta"; then
        printf 'FAIL check --emit-bmeta %s (changed default)\n' "${fixture_dir#"$root_dir"/}/lib.kova" >&2
        ((failures += 1))
        return
    fi
    baseline=$(bmeta_fingerprint "$package_dir/lib.bmeta") || baseline=
    changed_fingerprint=$(bmeta_fingerprint "$package_dir/changed.bmeta") || changed_fingerprint=
    if [[ ! $baseline =~ ^[[:xdigit:]]{16}$ || ! $changed_fingerprint =~ ^[[:xdigit:]]{16}$ ]]; then
        printf 'FAIL check --emit-bmeta %s (missing fingerprint)\n' "${fixture_dir#"$root_dir"/}/lib.kova" >&2
        ((failures += 1))
    elif [[ $baseline == "$changed_fingerprint" ]]; then
        printf 'FAIL check --emit-bmeta %s (default edit kept fingerprint %s)\n' "${fixture_dir#"$root_dir"/}/lib.kova" "$baseline" >&2
        ((failures += 1))
    else
        ((passed_metadata += 1))
        printf 'PASS check --emit-bmeta %s (default edit changed fingerprint)\n' "${fixture_dir#"$root_dir"/}/lib.kova"
    fi
}

verify_struct_field_defaults_bmeta_forms() {
    local fixture_dir="$fixtures/struct_field_defaults_bmeta_forms"
    local package_dir=struct-defaults-bmeta-forms
    local metadata="$package_dir/lib.bmeta" fingerprint
    mkdir -- "$package_dir"
    cp -- "$fixture_dir/lib.kova" "$fixture_dir/main.kova" "$package_dir/"

    ((total += 1))
    if emit_bmeta "$package_dir/lib.kova" "$metadata" &&
        grep -Fq '"name":"port","type":"i64","default":"5432"' "$metadata" &&
        grep -Fq '"name":"internal","type":"i64","default":"6543"' "$metadata" &&
        grep -Fq '"name":"computed_port","type":"i64","default":"5432"' "$metadata" &&
        grep -Fq '"name":"ratio","type":"f64","default":"2.5"' "$metadata" &&
        grep -Fq '"name":"zero","type":"f64","default":"-0.0"' "$metadata" &&
        grep -Fq '"name":"nul_label","type":"String","default":"\"a\\0b\""' "$metadata" &&
        grep -Fq '"name":"mode","type":"Mode","default":"Mode.Fast"' "$metadata" &&
        grep -Fq '"name":"alt","type":"Mode","default":".Slow"' "$metadata" &&
        grep -Fq '"name":"mask","type":"u32","default":"0xF"' "$metadata" &&
        grep -Fq '"name":"tag","type":"Option[i64]","default":"Some(42)"' "$metadata" &&
        grep -Fq '"name":"none","type":"Option[i64]","default":"None"' "$metadata"; then
        ((passed_metadata += 1))
        printf 'PASS check --emit-bmeta %s (const/enum/layout/cast/Option defaults)\n' \
            "${fixture_dir#"$root_dir"/}/lib.kova"
    else
        printf 'FAIL check --emit-bmeta %s (default metadata mismatch)\n' \
            "${fixture_dir#"$root_dir"/}/lib.kova" >&2
        ((failures += 1))
        return
    fi

    fingerprint=$(bmeta_fingerprint "$metadata") || fingerprint=
    ((total += 1))
    if [[ $fingerprint =~ ^[[:xdigit:]]{16}$ ]]; then
        ((passed_metadata += 1))
        printf 'PASS check --emit-bmeta %s (fingerprint)\n' "${fixture_dir#"$root_dir"/}/lib.kova"
    else
        printf 'FAIL check --emit-bmeta %s (missing fingerprint)\n' "${fixture_dir#"$root_dir"/}/lib.kova" >&2
        ((failures += 1))
    fi

    rm -- "$package_dir/lib.kova"
    verify run "$package_dir/main.kova" 0 '' "$fixture_dir/main.stdout"
}

verify_struct_field_defaults() {
    verify run "$fixtures/struct_field_defaults.kova" 0
    verify run "$fixtures/struct_field_defaults_generic.kova" 0
    verify run "$fixtures/struct_field_defaults_forward_const.kova" 0
    verify run "$fixtures/struct_field_defaults_wrapped.kova" 0
    verify run "$fixtures/struct_field_defaults_result.kova" 0
    verify run "$fixtures/struct_field_defaults_nested.kova" 0
    verify run "$fixtures/struct_field_defaults_array.kova" 0
    verify check "$fixtures/struct_field_defaults_neg.kova" 1 E0202
    verify check "$fixtures/struct_field_defaults_neg_missing.kova" 1 E0202
    verify check "$fixtures/struct_field_defaults_neg_impure.kova" 1 E0804
    verify check "$fixtures/struct_field_defaults_neg_try.kova" 1 E0804
    verify check "$fixtures/struct_field_defaults_neg_concat.kova" 1 E0804
    verify check "$fixtures/struct_field_defaults_neg_divzero.kova" 1 E0804
    verify check "$fixtures/struct_field_defaults_neg_divzero_const.kova" 1 E0804
    verify check "$fixtures/struct_field_defaults_neg_divzero_expr.kova" 1 E0804
    verify check "$fixtures/struct_field_defaults_neg_float_to_int.kova" 1 E0202
    verify check "$fixtures/struct_field_defaults_cycle.kova" 1 E0804
    verify check "$fixtures/struct_field_defaults_cycle_expr.kova" 1 E0804

    local fixture_dir="$fixtures/struct_field_defaults_cross_pkg"
    verify run "$fixture_dir/main.kova" 0
    verify check "$fixture_dir/neg_private.kova" 1 E0212
    verify_struct_field_defaults_bmeta
    verify_struct_field_defaults_bmeta_forms
    verify run "$fixtures/struct_field_defaults_bmeta_forms/main.kova" 0
    verify run "$fixtures/struct_field_defaults_scope_cross_pkg/main.kova" 0

    verify_stage1 run "$fixtures/struct_field_defaults_context.kova" 0

    ((total += 1))
    if "$stage1" fmt --check "$fixtures/struct_field_defaults.kova" >fmt.stdout 2>fmt.stderr; then
        ((passed_fmt += 1))
        printf 'PASS fmt --check %s\n' "${fixtures#"$root_dir"/}/struct_field_defaults.kova"
    else
        printf 'FAIL fmt --check %s\n' "${fixtures#"$root_dir"/}/struct_field_defaults.kova" >&2
        cat -- fmt.stderr >&2
        ((failures += 1))
    fi
}

verify_runtime() {
    local module runtime="$root_dir/tests/fixtures/runtime_vthread"
    for module in task sync io mem; do
        verify check "$root_dir/std/$module/$module.kova" 0
    done
    verify_stage1 check "$root_dir/std/fs/fs.kova" 0
    verify run "$runtime/vthread_demo.kova" 0
    verify_stage1 run "$runtime/std_runtime_demo.kova" 0
    verify run "$runtime/legacy_spawn_arena.kova" 0
    verify run "$root_dir/compiler/tests/native_spawn.kova" 0
    verify run "$root_dir/compiler/tests/generic_channel.kova" 0
    mkdir -- external
    cp -- "$fixtures/pos_context_mem.kova" external/context.kova
    verify run external/context.kova 0
}

verify_stdlib_batteries_core() {
    verify_stage1 check "$root_dir/std/alloc/alloc.kova" 0
    verify_stage1 check "$root_dir/std/bytes/bytes.kova" 0
    local civil_wire="$root_dir/tests/issues/085_civil_wire"
    verify_stage1 test "$civil_wire/wire.kova" 0
    verify_stage1 test "$civil_wire/wire.kova" 0 '' '' '' --sanitize=mem
    verify_stage1 check "$civil_wire/compile_fail/copy_view.kova" 1 '' E0713
    verify_stage1 check "$civil_wire/compile_fail/destroy_view_twice.kova" 1 '' E0208
    verify_stage1 check "$root_dir/std/collections/collections.kova" 0
    verify_stage1 check "$root_dir/std/http/http.kova" 0
    verify_stage1 check "$root_dir/std/process/process.kova" 0
    verify_stage1 check "$root_dir/std/rand/rand.kova" 0
    verify_stage1 check "$root_dir/std/regex/regex.kova" 0
    verify_stage1 check "$root_dir/std/signal/signal.kova" 0
    verify_stage1 check "$root_dir/std/testing/testing.kova" 0
    verify_stage1 check "$root_dir/std/tls/tls.kova" 0
    verify_stage1 check "$root_dir/std/url/url.kova" 0
    verify_stage1 check "$root_dir/std/uuid/uuid.kova" 0
}

verify_stdlib_batteries_demos() {
    local demo fixture
    for demo in std_ergonomics_demo std_core_backend_demo std_services_demo std_net_demo; do
        fixture="$root_dir/tests/fixtures/$demo"
        verify_stage1 run "$fixture.kova" 0 "$fixture.stdout"
    done
    verify_stage1 run "$root_dir/tests/fixtures/std_resilience_demo.kova" 0
    verify_stage1 run "$root_dir/examples/sql_demo/std_sql_real_demo.kova" 0
    verify_stage1 run "$root_dir/tests/fixtures/std_eco_demo.kova" 0
    verify_stage1 run "$root_dir/tests/fixtures/std_http_prod_demo.kova" 0
    verify_stage1 run "$root_dir/tests/fixtures/std_http_wire_demo.kova" 0
    verify_stage1 run "$root_dir/tests/fixtures/std_os_crypto_time_demo.kova" 0
    verify_stage1 run "$root_dir/tests/fixtures/std_json_typed_demo.kova" 0
    verify_stage1 run "$root_dir/examples/sql_demo/std_unique_resources_demo.kova" 0
    verify_stage1 run "$root_dir/tests/fixtures/std_v02_integration_demo.kova" 0
    verify_stage1 run "$root_dir/tests/fixtures/wg_lang_alloc_demo.kova" 0
    verify_stage1 run "$root_dir/tests/fixtures/std_foundations_demo.kova" 0
    verify_stage1 run "$root_dir/tests/fixtures/std_regex_url_os_demo.kova" 0
    verify_stage1 run "$root_dir/tests/fixtures/std_t0_ergo_demo.kova" 0
    verify_stage1 run "$root_dir/tests/fixtures/std_cli_pro_demo.kova" 0
    verify_stage1 run "$root_dir/tests/fixtures/std_sync_col_demo.kova" 0
    verify_stage1 run "$root_dir/tests/fixtures/std_http_sse_test_demo.kova" 0
    verify_stage1 run "$root_dir/tests/fixtures/std_ux_core_demo.kova" 0
    verify_stage1 run "$root_dir/examples/sql_demo/std_ux_backend_demo.kova" 0
}

verify_stdlib_batteries() {
    verify_stdlib_batteries_core
    verify_stdlib_batteries_demos
}

verify_cross_wave() {
    verify_stage1 run "$root_dir/tests/fixtures/coro_stackless_demo.kova" 0
    verify_stage1 check "$fixtures/coro_neg_with_err_suspend.kova" 1 E0220
    verify_stage1 run "$fixtures/generic_static_trait_call.kova" 0
    verify_stage1 check "$fixtures/generic_static_trait_neg.kova" 1 E0201
    verify_stage1 run "$fixtures/std_flat_submodule_import.kova" 0
}

verify_extension_imports() {
    local project="$work_dir/extension-imports"
    local source="$project/x/probe/probe.kova"
    mkdir -p "$project/src" "$project/x/probe"
    cat > "$source" <<'KEEL'
package x.probe
pub struct ExtensionProbe { pub value: i64 }
KEEL
    cat > "$project/src/main.kova" <<'KEEL'
package app
import x.probe.{ExtensionProbe}
pub fn read_probe(probe: ExtensionProbe) -> i64 { return probe.value }
KEEL
    # A nested source takes precedence over a flat source in the same root.
    printf 'package x.probe\n' > "$project/x/probe.kova"
    verify check "$project/src/main.kova" 0
    mv "$source" "$project/x/probe.kova"
    verify check "$project/src/main.kova" 0
    # Keep the exported type available when only nested metadata is present.
    "$stage1" check "$project/x/probe.kova" --emit-bmeta > "${source%.kova}.bmeta"
    mv "$project/x/probe.kova" "$project/probe-source.kova"
    verify check "$project/src/main.kova" 0
    mv "${source%.kova}.bmeta" "$project/x/probe.bmeta"
    verify check "$project/src/main.kova" 0
}

verify_bundled_extension_imports() {
    local project="$work_dir/bundled-extension" caller="$work_dir/extension-caller" prior="$PWD"
    local bundle="$work_dir/extension-bundle"
    mkdir -p "$project/src" "$caller/x/bundle_probe" "$bundle/bin" "$bundle/x/bundle_probe"
    cp "$stage1" "$bundle/bin/kova$suffix"
    ln -s "$root_dir/std" "$bundle/std"
    ln -s "$build_dir" "$bundle/lib"
    local stage1="$bundle/bin/kova$suffix"
    cat > "$bundle/x/bundle_probe/bundle_probe.kova" <<'KEEL'
package x.bundle_probe
pub fn bundled_answer() -> i64 { return 42 }
KEEL
    printf 'Mod {name: "bundled_extension", version: "0.1.0"}\n' > "$project/mod.kova"
    cat > "$project/src/main.kova" <<'KEEL'
package bundled_extension
import x.bundle_probe.{bundled_answer}
pub fn main() -> i64 {
    return bundled_answer() - 42
}
KEEL
    printf 'package x.bundle_probe\n' > "$caller/x/bundle_probe/bundle_probe.kova"
    verify_stage1 check "$project/src/main.kova" 0
    cd "$project"
    verify_stage1 build "$project" 0
    cd "$caller"
    verify_stage1 build "$project" 0
    cd "$prior"
}

verify_x_dependency() {
    local project="$work_dir/x-alias" dependency="$work_dir/x-dependency"
    mkdir -p "$project/src" "$dependency/src"
    cat > "$project/mod.kova" <<'KEEL'
Mod {name: "x_alias", version: "0.1.0", deps: {x: {package: "x_dependency", path: "../x-dependency"}}}
KEEL
    printf 'Mod {name: "x_dependency", version: "0.1.0"}\n' > "$dependency/mod.kova"
    cat > "$dependency/src/lib.kova" <<'KEEL'
package x_dependency
pub fn x_answer() -> i64 { return 42 }
KEEL
    cat > "$dependency/src/pg.kova" <<'KEEL'
package x_dependency.pg
pub fn x_pg_answer() -> i64 { return 42 }
KEEL
    cat > "$project/src/main.kova" <<'KEEL'
package x_alias
import x
import x.pg
pub fn main() -> i64 {
    return x_answer() - x_pg_answer()
}
KEEL
    "$stage1" fetch "$project"
    verify build "$project" 0
}

verify_core_issues() {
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
}

verify_core_fmt_and_runtime() {
    verify_fmt
    verify_runtime
    verify_extension_imports
    verify_bundled_extension_imports
    verify_x_dependency
}

verify_core() {
    verify_core_issues
    verify_core_fmt_and_runtime
    verify_stdlib_batteries
}

verify_stage1_v02_case() {
    local command=$1 source="$fixtures/$2" expected=${3:-} status=0 failed=0
    ((total += 1))
    "$stage1" "$command" "$source" >v02.stdout 2>v02.stderr || status=$?
    if [[ $command == check && -n $expected ]]; then
        if ((status != 1)) || [[ $(primary_diagnostic v02.stderr) != "$expected" ]]; then failed=1; fi
    elif [[ -n $expected ]]; then
        if ((status != 101)) || ! grep -Fxq -- "keel runtime trap: $expected" v02.stderr; then failed=1; fi
    elif ((status != 0)); then
        failed=1
    elif [[ -f ${source%.kova}.stdout ]] && ! diff -u "${source%.kova}.stdout" v02.stdout; then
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
    "$stage1" check "$fixture/upstream.kova" --emit-bmeta > "$package_dir/upstream.bmeta" || exit 1
    "$stage1" check "$fixture/upstream_changed.kova" --emit-bmeta > "$package_dir/changed.bmeta" || exit 1
    if ! cmp -s "$package_dir/upstream.bmeta" "$package_dir/changed.bmeta" ||
       ! cmp -s "$package_dir/upstream.comptime" "$package_dir/changed.comptime"; then
        printf '  Unreferenced private pure helper changed the metadata bytes\n' >&2
        exit 1
    fi
    cp -- "$fixture/downstream.kova" "$fixture/leak.kova" "$package_dir/" || exit 1
    cd -- "$package_dir" || exit 1
    "$stage1" run downstream.kova >/dev/null 2>&1 || exit 1
    local status=0
    "$stage1" check leak.kova >leak.stdout 2>leak.stderr || status=$?
    if ((status != 1)) || [[ $(primary_diagnostic leak.stderr) != E0211 ]]; then
        printf '  Imported private comptime helper leaked into downstream scope\n' >&2
        exit 1
    fi
)

verify_wa55_kir_locs() (
    local package_dir=wa55-kir
    local source="$fixtures/wa55_pos_comptime_bitwise.kova"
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
    cp -- "$fixture/upstream.kova" "$package_dir/producer.kova" || exit 1
    "$stage1" check "$package_dir/producer.kova" --emit-bmeta > "$package_dir/wb56_producer.bmeta" || exit 1
    "$stage1" check "$package_dir/producer.kova" --emit-bmeta > "$package_dir/wb56_producer_again.bmeta" || exit 1
    cmp -s "$package_dir/wb56_producer.bmeta" "$package_dir/wb56_producer_again.bmeta" || exit 1
    grep -q '"consts":\[' "$package_dir/wb56_producer.bmeta" || exit 1
    grep -q '"name":"WINDOWS"' "$package_dir/wb56_producer.bmeta" || exit 1
    grep -q '"name":"TABLE"' "$package_dir/wb56_producer.bmeta" || exit 1
    cp -- "$fixture/downstream.kova" "$package_dir/" || exit 1
    cd -- "$package_dir" || exit 1
    "$stage1" run downstream.kova >/dev/null 2>&1 || exit 1
)

verify_wb56_static_kir() (
    local source="$fixtures/wb56_pos_comptime_static_kir.kova"
    "$stage1" check "$source" --emit-kir=wb56-static.kir || exit 1
    grep -Fq '(struct IpPrefix addr=(scalar u32 3232235520) prefix=(scalar u8 8))' wb56-static.kir || exit 1
    grep -Fq 'ARRAY_LIT $array' wb56-static.kir || exit 1
    grep -Fq '(enum Mode Slow 1 (scalar u8 7))' wb56-static.kir || exit 1
    "$stage1" run "$source" >/dev/null || exit 1
)

verify_s1_sound_ergo_demo() {
    local source="$root_dir/tests/fixtures/s1_sound_ergo_demo.kova" status=0 failed=0
    ((total += 1))
    "$stage1" run "$source" >demo.stdout 2>demo.stderr || status=$?
    if ((status != 0)); then
        failed=1
    elif ! cmp -s "${source%.kova}.stdout" demo.stdout; then
        printf '  Demo stdout differs from the fixture\n' >&2
        diff -u -L Expected -L Stage-1 "${source%.kova}.stdout" demo.stdout >&2 || true
        failed=1
    fi
    if ((failed)); then
        printf 'FAIL Stage-1 run tests/fixtures/s1_sound_ergo_demo.kova (exit %d)\n' "$status" >&2
        cat -- demo.stderr >&2
        ((failures += 1))
    else
        ((passed_stage1 += 1))
        printf 'PASS Stage-1 run tests/fixtures/s1_sound_ergo_demo.kova\n'
    fi
}

verify_s1_sound_ergo() {
    verify_stage1_v02_case run s1_pos_mut_self_persists.kova
    verify_stage1_v02_case check s1_neg_mut_self_immutable.kova E0203
    verify_stage1_v02_case check s1_neg_dyn_ref_immutable.kova E0886
    verify_stage1_v02_case check s1_neg_closure_unique_leak.kova E0709
    verify_stage1_v02_case check s1_neg_closure_unhandled_result.kova E0711
    verify_stage1_v02_case check s1_neg_closure_capture_mutation.kova E0203
    verify_stage1_v02_case check s1_neg_closure_param_uninferrable.kova E0202
    verify_stage1_v02_case run s1_pos_for_in_slice_array.kova
    verify_stage1_v02_case run s1_pos_while_let.kova
    verify_stage1_v02_case run s1_pos_struct_shorthand.kova
    verify_stage1_v02_case run s1_pos_open_ranges.kova
    verify_stage1_v02_case run s1_pos_postfix_try.kova
    verify_stage1_v02_case run s1_pos_builtin_methods.kova
    verify_stage1_v02_case run s1_pos_assert_eq_eprintln.kova
    verify_stage1_v02_case run s1_pos_derive_json_wide.kova
    verify_s1_sound_ergo_demo
}

verify_stage1_v02() {
    verify_stage1_v02_case run lang1_slicing_intrinsics.kova
    verify_stage1_v02_case run v02_neg_string_slice_bounds.kova 'slice range out of bounds'
    verify_stage1_v02_case run v02_neg_string_slice_utf8.kova 'slice range is not on UTF-8 character boundary'
    verify_stage1_v02_case run v02_neg_array_slice_bounds.kova 'slice range out of bounds'
    verify_stage1_v02_case run v02_neg_slice_reversed.kova 'slice range out of bounds'
    verify_stage1_v02_case run v02_neg_vec_iter_get_bounds.kova 'Vec index out of bounds'
    verify_stage1_v02_case run v02_neg_map_iter_get_bounds.kova 'HashMap index out of bounds'
    verify_stage1_v02_case check v02_neg_array_slice_escape.kova E0712
    verify_stage1_v02_case check v02_neg_typed_access_unsafe.kova E0223
    verify_stage1_v02_case run v02_neg_typed_allocation_size.kova 'typed allocation size out of range'
    verify_stage1_v02_case run lang3_closures_sugar.kova
    verify_stage1_v02_case run v02_neg_assert.kova 'assertion failed'
    verify_stage1_v02_case run v02_neg_assert_msg.kova 'invalid number: 42'
    verify_stage1_v02_case check v02_neg_try_conversion.kova E0202
    verify_stage1_v02_case check v02_neg_closure_conflicting_returns.kova E0202
    verify_stage1_v02_case check v02_neg_index_immutable.kova E0203
    verify_stage1_v02_case check v02_neg_iter_destructure.kova E0202
    verify_stage1_v02_case check v02_neg_capturing_callback.kova E0729
    verify_stage1_v02_case check v02_neg_closure_arena_escape.kova E0707
    verify_stage1_v02_case check v02_neg_indexed_vec_closure_escape.kova E0707
    verify_stage1_v02_case check v02_neg_indexed_slice_closure_escape.kova E0707
    verify_stage1_v02_case check v02_neg_method_receiver_closure_escape.kova E0707
    verify_stage1_v02_case check v02_neg_method_push_closure_escape.kova E0707
    verify_stage1_v02_case run v02_pos_closure_arena_placement.kova
    verify_stage1_v02_case run lang2_derive_macros.kova
    verify_stage1_v02_case check v02_neg_derive_display_trait.kova E0827
    verify_stage1_v02_case check v02_neg_derive_json_field.kova E0827
    verify_stage1_v02_case check v02_neg_derive_generic_bound.kova E0724
    verify_stage1_v02_case run wa55_pos_comptime_bitwise.kova
    verify_stage1_v02_case check wa55_neg_comptime_shift_width.kova E0813
    verify_stage1_v02_case check wa55_neg_comptime_shift_negative.kova E0813
    verify_stage1_v02_case check wa55_neg_comptime_shift_u32.kova E0813
    verify_stage1_v02_case check wa55_neg_comptime_depth.kova E0810
    verify_stage1_v02_case check wa55_neg_comptime_private_noncomptime.kova E0811
    verify_stage1_v02_case run wb56_pos_comptime_result_struct.kova
    verify_stage1_v02_case run wb56_pos_comptime_crc_table.kova
    verify_stage1_v02_case run wb56_pos_comptime_composites.kova
    verify_stage1_v02_case check wb56_neg_comptime_unique.kova E0811
    verify_stage1_v02_case check wb56_neg_comptime_view.kova E0920
    verify_stage1_v02_case check wb56_neg_comptime_new.kova E0812
    verify_stage1_v02_case check wb56_neg_comptime_ref.kova E0812
    verify_stage1_v02_case check wb56_neg_comptime_quota.kova E0813
    verify_stage1_v02_case check wb56_neg_comptime_index_bounds.kova E0813
    verify_stage1_v02_case check wb56_neg_comptime_err.kova E0814
    verify_stage1_v02_case run wb56_pos_comptime_static_kir.kova
    verify_stage1_v02_case run wg_pos_multi_tuples.kova
    verify_stage1_v02_case check wg_neg_tuple_bounds.kova E0201
    verify_stage1_v02_case check wg_neg_tuple_arity.kova E0202
    verify_stage1_v02_case run wg_pos_annotation_option_field.kova
    verify_stage1_v02_case check wg_neg_annotation_option_type.kova E0803
    verify_stage1_v02_case run wg_pos_no_alloc_clean.kova
    verify_stage1_v02_case check wg_neg_no_alloc_violation.kova E0219
    verify_stage1_v02_case check wg_neg_no_alloc_new.kova E0219
    verify_stage1_v02_case check wg_neg_no_alloc_concat.kova E0219
    verify_stage1_v02_case check wg_neg_no_alloc_typed_alloc.kova E0219
    verify_stage1_v02_case check wg_neg_no_suspend_violation.kova E0220
    verify_stage1_v02_case run wg_pos_unique_handle.kova
    verify_stage1_v02_case check wg_neg_unique_forget_close.kova E0709
    verify_stage1_v02_case check wg_neg_unique_use_after_close.kova E0208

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
    local source="$fixtures/we57_pos_native_arrays.kova"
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
    verify_stage1_v02_case run we57_pos_native_arrays.kova
    verify_stage1_v02_case check we57_neg_array_const_oob.kova E0202
    verify_stage1_v02_case run we57_neg_array_dynamic_oob.kova 'fixed array index is out of bounds'

    verify_stage1_v02_case run we57_pos_meta_fields_variants.kova
    verify_stage1_v02_case run we57_pos_meta_builder.kova
    verify_stage1_v02_case check we57_neg_builder_missing_field.kova E0816
    verify_stage1_v02_case check we57_neg_meta_non_struct.kova E0815

    verify_stage1 run "$root_dir/tests/fixtures/table_row_meta_demo.kova" 0

    ((total += 1))
    if verify_we57_native_kir; then
        printf 'PASS Stage-1 we57_native_kir\n'
    else
        printf 'FAIL Stage-1 we57_native_kir (native array ops or binary-tree helpers)\n' >&2
        ((failures += 1))
    fi
}

verify_wf() {
    verify_stage1_v02_case check wf_neg_mut_self_nested_immut.kova E0203
    verify_stage1_v02_case run wf_pos_mut_self_nested.kova
    verify_stage1_v02_case run wf_pos_comptime_for_zero_trip.kova
    verify_stage1_v02_case run wf_pos_builder_comptime_for.kova
    verify_stage1_v02_case check wf_neg_builder_conditional_init.kova E0816
    verify_stage1_v02_case run wf_pos_comptime_p2.kova
    verify_stage1_v02_case run wf_pos_derive_json_usize.kova
}

verify_mgr() {
    verify_stage1 run "$root_dir/tests/fixtures/custom_managers_demo.kova" 0
    verify_stage1 run "$fixtures/wg2_mgr_pos_quota.kova" 0
    verify_stage1 run "$fixtures/wg2_mgr_pos_pool.kova" 0
    verify_stage1 run "$fixtures/wg2_mgr_pos_task_limit.kova" 0
    verify_stage1 run "$fixtures/wg2_mgr_pos_err_isolate.kova" 0
    verify_stage1 run "$fixtures/wg2_mgr_pos_composite.kova" 0
    verify_stage1_v02_case run wg2_mgr_trap_strict_propagates.kova 'fatal via strict manager'
    verify_stage1 check "$fixtures/wg2_mgr_neg_not_a_manager.kova" 1 E0920
    verify_stage1 check "$fixtures/wg2_mgr_neg_mem_not_manager.kova" 1 E0202
    verify_stage1 check "$fixtures/wg2_mgr_neg_task_not_manager.kova" 1 E0202
    verify_stage1 check "$fixtures/wg2_mgr_neg_err_not_manager.kova" 1 E0202
}

verify_wfix_d() {
    verify_stage1_v02_case run wfixd_pos_short_circuit_rhs.kova
    verify_stage1_v02_case check wfixd_neg_with_err_return.kova E0202
    verify_stage1_v02_case run wfixd_pos_with_err_nested_capture.kova
    verify_stage1_v02_case check wfixd_neg_annotation_option_err.kova E0803
}

verify_v1() {
    local source name code
    for source in \
        "$fixtures"/v1_p0_s1_*.kova \
        "$fixtures"/v1_p1_s1_*.kova \
        "$fixtures"/v1_p1_std_*.kova \
        "$fixtures"/v1_p1_bmeta_*.kova \
        "$fixtures"/v1_hardening_s1_*.kova \
        "$fixtures/v1_p0_s0_enum_snapshot.kova" \
        "$fixtures/v1_p0_s0_mvs.kova" \
        "$root_dir/examples/sql_demo/v1_spring_aop_replacement.kova"; do
        name=${source##*/}
        case "$name" in
            v1_hardening_s1_bounded_containers.kova)
                verify run "$source" 0
                continue
                ;;
            v1_hardening_s1_bounded_containers*_e[0-9][0-9][0-9][0-9].kova)
                code=${name%.kova}
                verify check "$source" 1 "E${code##*_e}" '' '' true
                continue
                ;;
            v1_hardening_s1_effects_bmeta.kova)
                ((total += 1))
                if emit_bmeta "$source" v1-effects.bmeta &&
                    grep -Fq '"effect_mask":7' v1-effects.bmeta; then
                    ((passed_metadata += 1))
                    printf 'PASS Stage-1 conditional effects metadata\n'
                else
                    printf 'FAIL Stage-1 conditional effects metadata\n' >&2
                    ((failures += 1))
                fi
                continue
                ;;
            v1_hardening_s1_*_e[0-9][0-9][0-9][0-9].kova)
                code=${name%.kova}
                code=$(printf '%s' "${code##*_}" | tr e E)
                ;;
            v1_p0_s1_neg_ref_storage.kova) code=E0901 ;;
            v1_p0_s1_neg_frozen_write.kova|v1_p0_s1_neg_ref_upgrade.kova) code=E0902 ;;
            v1_p0_s1_neg_downgrade.kova|v1_p1_s1_isolate_tempro_neg.kova) code=E0903 ;;
            v1_p0_s1_neg_pinned.kova) code=E0904 ;;
            v1_p0_s1_neg_buffer_escape.kova|v1_p0_s1_neg_evacuate_reference.kova|\
            v1_p0_s1_neg_mode_crossing.kova|v1_p0_s1_neg_spawn_result.kova) code=E0905 ;;
            v1_p0_s1_neg_slice_storage.kova) code=E0712 ;;
            v1_p0_s1_neg_arena_error.kova) code=E0907 ;;
            v1_p0_s1_neg_cross_island.kova|v1_p0_s1_neg_cross_write.kova|\
            v1_p0_s1_neg_parallel_allocation.kova|v1_p0_s1_neg_spawn_capture.kova) code=E0908 ;;
            v1_p0_s1_neg_overlap.kova) code=E0909 ;;
            v1_p1_s1_isolate_crossing_neg.kova|v1_p1_s1_isolate_mut_neg.kova) code=E0911 ;;
            v1_p1_s1_error_manager_neg.kova) code=E0912 ;;
            v1_p1_s1_generic_bound_neg.kova) code=E0913 ;;
            v1_p1_s1_effects_header_neg.kova|v1_p1_s1_effects_of_neg.kova) code=E0920 ;;
            v1_p1_s1_meta_fields_neg.kova) code=E0915 ;;
            *)
                if [[ -f ${source%.kova}.stdout ]]; then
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
        local specialized=$((passed - passed_stage1 - passed_fmt - passed_metadata))
        printf 'Breakdown (passed) | Stage-1 verify=%d | fmt=%d | metadata=%d | specialized=%d | total=%d\n' \
            "$passed_stage1" "$passed_fmt" "$passed_metadata" "$specialized" "$passed"
    fi
    ((failures == 0))
}

verify_v05_breaking_syntax() {
    verify run "$fixtures/v05_pos_bind_readonly_projection.kova" 0
    verify run "$fixtures/v05_pos_composable_island_blocks_evacuate.kova" 0
    verify run "$fixtures/v05_pos_verified_layout_and_entity_store.kova" 0
    verify run "$fixtures/v05_pos_opt1_to_opt5_showcase.kova" 0
    verify run "$fixtures/v05_pos_effect_multi_cb_and_build_profile.kova" 0
    verify run "$fixtures/v05_pos_bmeta_three_layer_invalidation.kova" 0
    verify run "$fixtures/v05_pos_wave2_obs_wait_envelope.kova" 0
    verify run "$fixtures/v05_pos_std_prod_primitives.kova" 0
    verify run "$fixtures/v05_pos_obs_p0_gates_linux.kova" 0
    verify run "$fixtures/v05_pos_obs_effect_extensions.kova" 0
    verify run "$fixtures/v05_pos_server_ref_chaos_gates.kova" 0
    verify run "$fixtures/v05_pos_db_chaos_dst_gates.kova" 0
    verify run "$fixtures/v05_pos_vom_methods_frozen_slot_expect.kova" 0
    verify check "$fixtures/v05_neg_bind_let_mut_e0930.kova" 1 E0920
    verify check "$fixtures/v05_neg_bind_escape_e0707.kova" 1 E0920
    verify check "$fixtures/v05_neg_bind_unique_target_e0935.kova" 1 E0920
    verify check "$fixtures/v05_neg_view_struct_retired_e0936.kova" 1 E0936
    verify check "$fixtures/v05_neg_any_bit_pattern_bool_e0946.kova" 1 E0946
    verify check "$fixtures/v05_neg_lossy_as_cast_e0973.kova" 1 E0973
    verify check "$fixtures/v05_neg_bind_mut_forbidden_e0995.kova" 1 E0995
    verify check "$fixtures/v05_neg_max_copy_bytes_e0956.kova" 1 E0956
    verify check "$fixtures/v05_neg_composition_root_leak_e0806.kova" 1 E0806
    verify check "$fixtures/v05_neg_vom_mut_method_e0930.kova" 1 E0930
    verify check "$fixtures/v05_neg_sync_lock_guard_suspend_e0975.kova" 1 E0975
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
    cross-wave) verify_cross_wave ;;
    we57) verify_we57 ;;
    wf) verify_wf ;;
    mgr) verify_mgr ;;
    stage1-core) verify_core ;;
    v1) verify_v1 ;;
    v05) verify_v05_breaking_syntax ;;
esac
if [[ $gate != step12 && $gate != all ]]; then
    report_summary
    exit 0
fi

verify_all_positives() {
    local source
    local positives=(
        "$fixtures"/pos_*.kova
        "$fixtures"/pos_*/main.kova
        "$examples"/*.kova
        "$examples/multifile_app/main.kova"
        "$root_dir"/tests/pass/*.kova
    )
    for source in "${positives[@]}"; do
        case "$source" in
            "$examples/test_suite_demo.kova") verify test "$source" 0 ;;
            *) verify run "$source" 0 ;;
        esac
    done
    verify_stage1 run "$examples/backend_service/main.kova" 0
}

verify_s1_and_waves() {
    verify_s1_sound_ergo
    verify_cross_wave
    verify_we57
    verify_wf
    verify_mgr
    verify_wfix_d
}

verify_negatives_and_spaces() {
    local source
    verify check "$fixtures/neg_import_cycle/a.kova" 1 E0150
    for source in "$fixtures"/neg_*.kova; do
        case "${source##*/}" in
            neg_v1_gen.kova|neg_v1_yield.kova|neg_v1_yield_type.kova) verify check "$source" 1 E0860 ;;
            neg_v1_unbound_generic.kova|neg_v1_unbound_none.kova) verify check "$source" 1 E0202 ;;
            neg_v1_derive_copy_from.kova) verify check "$source" 1 E0827 ;;
            neg_v1_derive_cli.kova) verify check "$source" 1 E0827 ;;
            neg_v1_arg.kova|neg_v1_cli.kova|neg_v1_config.kova) verify check "$source" 1 E0800 ;;
            neg_v1_unroll.kova|neg_v1_simd.kova|neg_v1_prefetch.kova|neg_v1_multiversion.kova)
                verify check "$source" 1 E0800 '' "suspended in the v1.0 kernel" ;;
            neg_v1_legacy_error_union.kova) verify check "$source" 1 E0121 ;;
            neg_sema_immut.kova) verify check "$source" 1 E0203 ;;
            neg_sema_undef.kova) verify check "$source" 1 E0201 ;;
            neg_sema_type.kova) verify check "$source" 1 E0202 ;;
            neg_match_arity.kova) verify check "$source" 1 E0844 ;;
            neg_match_nonexhaustive.kova) verify check "$source" 1 E0846 ;;
            neg_struct_bad_field.kova) verify check "$source" 1 E0201 ;;
            neg_struct_immut_field.kova) verify check "$source" 1 E0203 ;;
            *) verify check "$source" 1 ;;
        esac
    done

    mkdir -- 'path with spaces'
    cp -- "$examples/hello.kova" "$examples/test_suite_demo.kova" 'path with spaces/'
    verify check 'path with spaces/hello.kova' 0
    verify run 'path with spaces/hello.kova' 0
    verify test 'path with spaces/test_suite_demo.kova' 0
}

verify_all_negatives_and_spaces() {
    verify check "$fixtures/rfc2_pos_lazy_type.kova" 0
    verify check "$fixtures/rfc2_neg_lazy_type.kova" 1 E0920
    verify run "$fixtures/rfc2_context_identity.kova" 0
    verify check "$root_dir/tests/fail/bad_syntax.kova" 1 E0120
    verify check "$root_dir/tests/fail/move_and_pure.kova" 1 E0209
    verify check "$root_dir/tests/fail/unhandled_result.kova" 1 E0203
    verify_negatives_and_spaces
}

run_all_shard() {
    local shard=$1 idx=$2 shard_work=$3 logs_dir=$4 shard_exit=0
    trap '
        shard_exit=$?
        printf "%d %d %d %d %d\n" \
            "$total" "$failures" "$passed_stage1" "$passed_fmt" "$passed_metadata" \
            > "$logs_dir/$idx.counts"
        exit "$shard_exit"
    ' EXIT
    trap - INT TERM
    work_dir="$shard_work"
    export TMPDIR="$shard_work"
    cd -- "$shard_work"
    total=0
    failures=0
    passed_stage1=0
    passed_fmt=0
    passed_metadata=0
    "$shard"
    ((failures == 0))
}

run_all_gate() {
    local all_shards=(
        verify_all_positives
        verify_core_issues
        verify_core_fmt_and_runtime
        verify_stdlib_batteries_core
        verify_stdlib_batteries_demos
        verify_stage1_v02
        verify_s1_and_waves
        verify_struct_field_defaults
        verify_v1
        verify_v05_breaking_syntax
        verify_all_negatives_and_spaces
    )

    if ((parity_jobs <= 1)); then
        local shard
        for shard in "${all_shards[@]}"; do
            "$shard"
        done
        return
    fi

    local logs_dir="$work_dir/.parallel-logs"
    mkdir -p -- "$logs_dir"

    local supports_wait_n=0
    if ((BASH_VERSINFO[0] > 4 || (BASH_VERSINFO[0] == 4 && BASH_VERSINFO[1] >= 3))); then
        supports_wait_n=1
    fi

    local -a shard_pids=()
    local -a active_pids=()
    local idx=0 shard shard_work pid rc

    for shard in "${all_shards[@]}"; do
        while ((${#active_pids[@]} >= parity_jobs)); do
            if ((supports_wait_n)); then
                wait -n || true
            else
                sleep 0.1
            fi
            local -a remaining=()
            for pid in "${active_pids[@]}"; do
                if kill -0 "$pid" 2>/dev/null; then
                    remaining+=("$pid")
                fi
            done
            active_pids=("${remaining[@]}")
        done

        shard_work="$work_dir/shard-$idx-$shard"
        mkdir -p -- "$shard_work"
        (run_all_shard "$shard" "$idx" "$shard_work" "$logs_dir") \
            >"$logs_dir/$idx.stdout" 2>"$logs_dir/$idx.stderr" &
        pid=$!
        shard_pids[idx]=$pid
        active_pids+=("$pid")
        idx=$((idx + 1))
    done

    local s_total s_failures s_stage1 s_fmt s_metadata
    for idx in "${!all_shards[@]}"; do
        shard=${all_shards[idx]}
        rc=0
        wait "${shard_pids[idx]}" || rc=$?

        if [[ -s "$logs_dir/$idx.stdout" ]]; then
            cat -- "$logs_dir/$idx.stdout"
        fi
        if [[ -s "$logs_dir/$idx.stderr" ]]; then
            cat -- "$logs_dir/$idx.stderr" >&2
        fi

        s_total=0
        s_failures=0
        s_stage1=0
        s_fmt=0
        s_metadata=0
        if [[ -f "$logs_dir/$idx.counts" ]]; then
            read -r s_total s_failures s_stage1 s_fmt s_metadata < "$logs_dir/$idx.counts"
        fi
        total=$((total + s_total))
        failures=$((failures + s_failures))
        passed_stage1=$((passed_stage1 + s_stage1))
        passed_fmt=$((passed_fmt + s_fmt))
        passed_metadata=$((passed_metadata + s_metadata))
        if ((rc != 0 && s_failures == 0)); then
            printf 'FAIL parity shard %s (exit %d)\n' "$shard" "$rc" >&2
            total=$((total + 1))
            failures=$((failures + 1))
        fi
    done
}
if [[ $gate == all ]]; then
    run_all_gate
    report_summary
    exit 0
fi

positives=(
    "$fixtures/pos_import_diamond/main.kova"
    "$fixtures/pos_structs.kova"
    "$fixtures/pos_enum_match.kova"
    "$examples/hello.kova"
    "$examples/ffi_demo.kova"
    "$examples/test_suite_demo.kova"
)

for source in "${positives[@]}"; do
    case "$source" in
        "$examples/test_suite_demo.kova") verify test "$source" 0 ;;
        *) verify run "$source" 0 ;;
    esac
done
verify_stage1 run "$examples/backend_service/main.kova" 0
verify_negatives_and_spaces

report_summary
