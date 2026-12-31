/* Wave 1 verification: Track 0 lazy causal lookup & lazy cancel-shield cold state. */
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_obs_stub.h"
#include "rt_causal_internal.h"
#include "rt_stackless_internal.h"

#define CHECK(cond)                                                                           \
    do {                                                                                      \
        if (!(cond)) {                                                                        \
            fprintf(stderr, "FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond);                   \
            abort();                                                                          \
        }                                                                                     \
    } while (0)

static void test_disabled_capture_no_cold_alloc(void) {
    keel_task_causal_set_capture_enabled(false);
    kova_sl_slab_stats_reset();

    keel_task_ctx_t* ctx = keel_task_ctx_create(4096);
    CHECK(ctx != NULL);
    keel_task_ctx_t* prev = keel_sl_swap_ctx(ctx);

    CHECK(keel_task_ctx_cold_ro(ctx) == NULL);
    CHECK(keel_task_ctx_causal_peek(ctx) == NULL);
    CHECK(keel_stackless_causal_slot_peek() == NULL);
    CHECK(keel_stackless_causal_slot() == NULL);
    CHECK(keel_carrier_causal_slot() == NULL);
    CHECK(keel_carrier_in_stackless_task());

    /* Automatic error origin / propagation / note_site must NOT allocate cold. */
    keel_obs_record_err_origin(101u);
    keel_obs_record_err_propagation(102u);
    CHECK(keel_task_causal_note_site(103u) == NULL);

    /* Read-only accessors must NOT allocate cold and must return empty/NULL. */
    CHECK(keel_task_causal_current() == NULL);
    CHECK(keel_task_causal_related_occurrence() == 0u);
    CHECK(keel_obs_err_breadcrumb_at(0u) == 0u);
    CHECK(keel_task_causal_breadcrumb_occurrence_at(0u) == 0u);

    kova_sl_slab_stats_t st = {0};
    kova_sl_slab_stats_read(&st);
    CHECK(keel_task_ctx_cold_ro(ctx) == NULL);
    CHECK(st.cold_allocs == 0u);
    CHECK(st.cold_frees == 0u);

    keel_sl_swap_ctx(prev);
    keel_task_ctx_free(ctx);
    printf("  [OK] disabled_capture_no_cold_alloc\n");
}

static void test_cancel_shield_lazy_cold(void) {
    keel_task_causal_set_capture_enabled(false);
    kova_sl_slab_stats_reset();

    keel_task_ctx_t* ctx = keel_task_ctx_create(4096);
    CHECK(ctx != NULL);
    keel_task_ctx_t* prev = keel_sl_swap_ctx(ctx);

    /* Unbounded shield enter/leave (as emitted on SyncAtomicI64.drop) must not allocate cold. */
    uint64_t saved = keel_cancel_shield_enter(UINT64_MAX);
    CHECK(ctx->cancel_shield_depth == 1u);
    CHECK(keel_task_ctx_cold_ro(ctx) == NULL);
    keel_cancel_shield_leave(saved);
    CHECK(ctx->cancel_shield_depth == 0u);
    CHECK(keel_task_ctx_cold_ro(ctx) == NULL);

    kova_sl_slab_stats_t st = {0};
    kova_sl_slab_stats_read(&st);
    CHECK(st.cold_allocs == 0u);

    /* Finite shield deadline stays lazy until shield_cancel is requested, then seeds accurately. */
    uint64_t saved2 = keel_cancel_shield_enter(5000000ULL);
    CHECK(ctx->cancel_shield_depth == 1u);
    CHECK(ctx->cancel_shield_deadline > 0u);
    CHECK(keel_task_ctx_cold_ro(ctx) == NULL);
    uint64_t expected_dl = ctx->cancel_shield_deadline;
    keel_cancel_state_t* sc = keel_task_ctx_shield_cancel(ctx);
    CHECK(sc != NULL && sc->shielded);
    CHECK(sc->deadline_ns == (int64_t)expected_dl);
    keel_cancel_shield_leave(saved2);

    keel_sl_swap_ctx(prev);
    keel_task_ctx_free(ctx);

    kova_sl_slab_stats_read(&st);
    CHECK(st.cold_allocs == 1u && st.cold_frees == 1u);
    printf("  [OK] cancel_shield_lazy_cold\n");
}

static void test_preexisting_cold_preserves_causal(void) {
    keel_task_causal_set_capture_enabled(false);
    kova_sl_slab_stats_reset();

    keel_task_ctx_t* ctx = keel_task_ctx_create(4096);
    CHECK(ctx != NULL);
    keel_task_ctx_t* prev = keel_sl_swap_ctx(ctx);

    /* Pre-materialize cold state before recording any error. */
    keel_task_cold_t* cold = keel_task_ctx_cold(ctx);
    CHECK(cold != NULL);
    kova_sl_slab_stats_t st0 = {0};
    kova_sl_slab_stats_read(&st0);
    CHECK(st0.cold_allocs == 1u);

    CHECK(keel_task_ctx_causal_peek(ctx) == &cold->causal);
    CHECK(keel_stackless_causal_slot() == &cold->causal);
    CHECK(keel_carrier_causal_slot() == &cold->causal);

    keel_obs_record_err_origin(201u);
    keel_obs_record_err_propagation(202u);

    const keel_failure_cause_t* cause = keel_task_causal_current();
    CHECK(cause != NULL && cause->occurrence_id != 0u);
    CHECK(cause->site_id == 201u);
    CHECK(keel_obs_err_breadcrumb_at(0u) == 202u);
    CHECK(keel_obs_err_breadcrumb_at(1u) == 201u);

    kova_sl_slab_stats_t st1 = {0};
    kova_sl_slab_stats_read(&st1);
    CHECK(st1.cold_allocs == 1u); /* No additional allocation. */

    keel_sl_swap_ctx(prev);
    keel_task_ctx_free(ctx);

    kova_sl_slab_stats_read(&st1);
    CHECK(st1.cold_allocs == 1u && st1.cold_frees == 1u);
    printf("  [OK] preexisting_cold_preserves_causal\n");
}

static void test_enabled_capture_records_causal(void) {
    keel_task_causal_set_capture_enabled(true);
    kova_sl_slab_stats_reset();

    keel_task_ctx_t* ctx = keel_task_ctx_create(4096);
    CHECK(ctx != NULL);
    keel_task_ctx_t* prev = keel_sl_swap_ctx(ctx);

    CHECK(keel_task_ctx_cold_ro(ctx) == NULL);
    keel_obs_record_err_origin(301u);
    keel_obs_record_err_propagation(302u);

    CHECK(keel_task_ctx_cold_ro(ctx) != NULL);
    const keel_failure_cause_t* cause = keel_task_causal_current();
    CHECK(cause != NULL && cause->occurrence_id != 0u && cause->site_id == 301u);
    CHECK(keel_obs_err_breadcrumb_at(0u) == 302u);
    CHECK(keel_obs_err_breadcrumb_at(1u) == 301u);

    keel_sl_swap_ctx(prev);
    keel_task_ctx_free(ctx);
    keel_task_causal_set_capture_enabled(false);

    kova_sl_slab_stats_t st = {0};
    kova_sl_slab_stats_read(&st);
    CHECK(st.cold_allocs == 1u && st.cold_frees == 1u);
    printf("  [OK] enabled_capture_records_causal\n");
}

static void test_inherited_trace_records_causal(void) {
    keel_task_causal_set_capture_enabled(false);
    kova_sl_slab_stats_reset();

    keel_task_ctx_t* ctx = keel_task_ctx_create(4096);
    CHECK(ctx != NULL);
    ctx->envelope.trace_id_lo = 42u;
    keel_task_ctx_t* prev = keel_sl_swap_ctx(ctx);

    CHECK(keel_task_ctx_cold_ro(ctx) == NULL);
    keel_obs_record_err_origin(351u);
    keel_obs_record_err_propagation(352u);
    CHECK(keel_task_ctx_cold_ro(ctx) != NULL);
    const keel_failure_cause_t* cause = keel_task_causal_current();
    CHECK(cause != NULL && cause->site_id == 351u);
    CHECK(keel_obs_err_breadcrumb_at(0u) == 352u);

    keel_sl_swap_ctx(prev);
    keel_task_ctx_free(ctx);

    kova_sl_slab_stats_t st = {0};
    kova_sl_slab_stats_read(&st);
    CHECK(st.cold_allocs == 1u && st.cold_frees == 1u);
    printf("  [OK] inherited_trace_records_causal\n");
}

static void test_explicit_fail_materializes_and_no_carrier_leak(void) {
    keel_task_causal_set_capture_enabled(false);
    kova_sl_slab_stats_reset();

    /* Establish an outer thread causal record. */
    uint64_t outer_occ = keel_task_causal_fail(501u, 55u, 0u);
    CHECK(outer_occ != 0u);
    CHECK(keel_obs_err_breadcrumb_at(0u) == 501u);

    /* Bind a cold-free stackless task with capture disabled. */
    keel_task_ctx_t* ctx = keel_task_ctx_create(4096);
    CHECK(ctx != NULL);
    keel_task_ctx_t* prev = keel_sl_swap_ctx(ctx);

    CHECK(keel_carrier_in_stackless_task());
    CHECK(keel_carrier_causal_slot() == NULL);
    keel_obs_record_err_origin(601u);
    keel_obs_record_err_propagation(602u);
    CHECK(keel_task_ctx_cold_ro(ctx) == NULL);
    CHECK(keel_task_causal_current() == NULL);
    CHECK(keel_obs_err_breadcrumb_at(0u) == 0u);

    /* Explicit fail inside task materializes ONLY the task's cold slot. */
    uint64_t inner_occ = keel_task_causal_fail(701u, 77u, 0u);
    CHECK(inner_occ != 0u && inner_occ != outer_occ);
    CHECK(keel_task_ctx_cold_ro(ctx) != NULL);
    keel_obs_record_err_propagation(702u);
    const keel_failure_cause_t* inner = keel_task_causal_current();
    CHECK(inner != NULL && inner->site_id == 701u && inner->cause_tag == 77u);
    CHECK(keel_obs_err_breadcrumb_at(0u) == 702u);

    keel_sl_swap_ctx(prev);
    keel_task_ctx_free(ctx);

    /* Outer thread's causal slot must be completely untouched. */
    const keel_failure_cause_t* outer = keel_task_causal_current();
    CHECK(outer != NULL && outer->occurrence_id == outer_occ);
    CHECK(outer->site_id == 501u && outer->cause_tag == 55u);
    CHECK(keel_obs_err_breadcrumb_at(0u) == 501u);

    kova_sl_slab_stats_t st = {0};
    kova_sl_slab_stats_read(&st);
    CHECK(st.cold_allocs == 1u && st.cold_frees == 1u);
    printf("  [OK] explicit_fail_materializes_and_no_carrier_leak\n");
}

int main(void) {
    printf("test_vt_causal_lazy:\n");
    test_disabled_capture_no_cold_alloc();
    test_cancel_shield_lazy_cold();
    test_preexisting_cold_preserves_causal();
    test_enabled_capture_records_causal();
    test_inherited_trace_records_causal();
    test_explicit_fail_materializes_and_no_carrier_leak();
    printf("ALL test_vt_causal_lazy PASS\n");
    return 0;
}
