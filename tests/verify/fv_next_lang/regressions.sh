#!/usr/bin/env bash
# verify_cmd: bash tests/verify/fv_next_lang/regressions.sh
set -eu
case ${KOVA:-kova} in
    /*) ;;
    */*) KOVA="$PWD/$KOVA" ;;
esac
cd "$(dirname "$0")"
log=$(mktemp)
trap 'rm -f "$log"' EXIT
reject() {
    local expected=$1 code=0
    shift
    "${KOVA:-kova}" verify "$@" >"$log" 2>&1 || code=$?
    if [[ $code != 10 ]] || ! grep -Fq "[FAILED] $expected" "$log"; then
        tail -n 80 "$log" >&2
        exit 1
    fi
}

reject stalled::loop_termination_decreases guard_mutation.kova
reject impossible::assert standalone_proof.kova
"${KOVA:-kova}" verify --fn zero_from_spec ../fv_next_lang_test.kova >"$log" 2>&1
grep -Fq '[PROVED] zero_from_spec::logical_zero_termination_decreases_logical_zero' "$log"
grep -Fq '[PROVED] zero_from_spec::logical_zero_ensures_1' "$log"
reject impossible::termination_decreases_impossible recursive_spec.kova
reject consumer::impossible_ensures_1 --fn consumer recursive_spec.kova
grep -Fq '[FAILED] consumer::impossible_termination_decreases_impossible' "$log"
reject ping::pong_termination_decreases_ping mutual_bad/ping.kova

if "${KOVA:-kova}" check bodyless.kova >"$log" 2>&1; then exit 1; fi
grep -Fq 'error[E0988]: @spec requires a Kova function body' "$log"
grep -Fq 'error[E0988]: @proof requires a Kova function body' "$log"

"${KOVA:-kova}" verify generic.kova >"$log" 2>&1
grep -Fq '[PROVED] descend$m$bool::loop_termination_decreases' "$log"
grep -Fq '[PROVED] descend$m$i64::termination_decreases_descend$m$i64' "$log"
reject 'descend$m$bool::loop_termination_decreases' generic_bad.kova
grep -Fq '[FAILED] descend$m$i64::termination_decreases_descend$m$i64' "$log"
reject 'step$m$bool::loop_termination_decreases' rank_provider/rank.kova
reject 'caller::step$m$bool_loop_termination_decreases' imported_rank.kova
grep -Fq '[PROVED] caller::step$m$bool_termination_decreases_step$m$bool' "$log"

"${KOVA:-kova}" verify ../../../std/collections/ring_core.kova >"$log" 2>&1
grep -Fq '[PROVED] pop_preserves_order::ensures_' "$log"
grep -Fq '[PROVED] push_preserves_prefix::ensures_' "$log"
"${KOVA:-kova}" verify ../../../std/collections/deque_heap.kova >"$log" 2>&1
grep -Fq '[PROVED] Deque.push_back_reserved_metadata$m$i64::ensures_' "$log"
grep -Fq '[PROVED] Deque.pop_front_metadata$m$i64::ensures_' "$log"
