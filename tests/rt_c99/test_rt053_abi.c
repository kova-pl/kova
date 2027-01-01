#include "rt053_fixture.h"
#include "rt_run_budget.h"
#include "rt_sched_internal.h"

#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* Freeze the wire offsets independently of the header assertions. In
 * particular, bytes marks the end of the prefix, not the size of the view. */
#define LAYOUT(T, size, alignment) \
    _Static_assert(sizeof(T) == (size) && _Alignof(T) == (alignment), #T)
#define FIELD(T, member, offset) \
    _Static_assert(offsetof(T, member) == (offset), #T "." #member)

FIELD(keel_sl_task_layout_t, run.state, 184);
FIELD(keel_sl_task_layout_t, mail_next, 248);
FIELD(keel_sl_task_layout_t, bytes, 256);
LAYOUT(keel_sl_sched_layout_t, 176, 8);
LAYOUT(kova_worker_group_cell_t, 8, 8);
LAYOUT(ready_task_t, 224, 8);
FIELD(ready_task_t, group, 200);
FIELD(ready_task_t, admission_ticket, 208);
FIELD(ready_task_t, admission_start, 216);
FIELD(kova_tw_entry_t, overflow_node, 0);
/* Only inbox_gate still has a platform-specific lock width. */
LAYOUT(ws_worker_t, 5824, 64);
#ifdef _WIN32
#define INGRESS 5616
#else
#define INGRESS 5608
#endif
FIELD(ws_worker_t, ingress_cursor, INGRESS);
FIELD(ws_worker_t, injection_age, INGRESS + 1);
FIELD(ws_worker_t, stealable_mail_age, INGRESS + 2);
FIELD(ws_worker_t, pinned_mail_age, INGRESS + 3);
FIELD(ws_worker_t, last_ingress_service_ns, INGRESS + 8);
#undef INGRESS
FIELD(ws_worker_t, completion_inbox, 5632);
FIELD(ws_worker_t, precise, 5760);
_Static_assert(sizeof(((sl_waitop_frame_t *)0)->state) == 440, "scratch capacity");
_Static_assert(KOVA_TC_GEN_MAX == UINT64_C(0xffffffffffff) &&
               KOVA_TC_INFLIGHT_MAX == 2047, "ctrl limits");
_Static_assert(KOVA_TC_RUNNING == 0 && KOVA_TC_ARMING == 1 &&
               KOVA_TC_EARLY_NOTIFIED == 2 && KOVA_TC_PARKED == 3 &&
               KOVA_TC_READY_HELD == 4 && KOVA_TC_SCHEDULED == 5 &&
               KOVA_TC_COMPLETING == 6 && KOVA_TC_DONE == 7, "ctrl phases");

LAYOUT(kova_resource_group_config_t, 56, 8);
FIELD(kova_resource_group_config_t, weight, 0);
FIELD(kova_resource_group_config_t, max_parallelism, 4);
FIELD(kova_resource_group_config_t, cpu_rate_ns, 8);
FIELD(kova_resource_group_config_t, cpu_burst_ns, 16);
FIELD(kova_resource_group_config_t, deadline_rate_ns, 24);
FIELD(kova_resource_group_config_t, io_bytes_per_sec, 32);
FIELD(kova_resource_group_config_t, io_ops_per_sec, 40);
FIELD(kova_resource_group_config_t, cleanup_bps, 48);
FIELD(kova_resource_group_config_t, flags, 52);

LAYOUT(kova_resource_group_handle_t, 16, 8);
FIELD(kova_resource_group_handle_t, id, 0);
FIELD(kova_resource_group_handle_t, generation, 8);

LAYOUT(kova_resource_group_snapshot_t, 96, 8);
FIELD(kova_resource_group_snapshot_t, id, 0);
FIELD(kova_resource_group_snapshot_t, generation, 8);
FIELD(kova_resource_group_snapshot_t, running, 16);
FIELD(kova_resource_group_snapshot_t, runnable, 24);
FIELD(kova_resource_group_snapshot_t, parked, 32);
FIELD(kova_resource_group_snapshot_t, cpu_ns, 40);
FIELD(kova_resource_group_snapshot_t, cleanup_cpu_ns, 48);
FIELD(kova_resource_group_snapshot_t, frame_bytes_live, 56);
FIELD(kova_resource_group_snapshot_t, physical_committed, 64);
FIELD(kova_resource_group_snapshot_t, retained_cache, 72);
FIELD(kova_resource_group_snapshot_t, inflight_io, 80);
FIELD(kova_resource_group_snapshot_t, pending_reclaim, 88);

LAYOUT(kova_resource_group_t, 128, 64);
FIELD(kova_resource_group_t, id, 0);
FIELD(kova_resource_group_t, generation, 8);
FIELD(kova_resource_group_t, parent, 16);
FIELD(kova_resource_group_t, weight, 24);
FIELD(kova_resource_group_t, max_parallelism, 28);
FIELD(kova_resource_group_t, cpu_rate_ns, 32);
FIELD(kova_resource_group_t, cpu_burst_ns, 40);
FIELD(kova_resource_group_t, deadline_rate_ns, 48);
FIELD(kova_resource_group_t, ledger, 56);
FIELD(kova_resource_group_t, refs, 64);
FIELD(kova_resource_group_t, lifecycle, 72);
FIELD(kova_resource_group_t, depth, 76);
FIELD(kova_resource_group_t, worker_count, 80);
FIELD(kova_resource_group_t, flags, 84);
FIELD(kova_resource_group_t, workers, 88);
FIELD(kova_resource_group_t, shared, 96);
FIELD(kova_resource_group_t, io_bytes_per_sec, 104);
FIELD(kova_resource_group_t, io_ops_per_sec, 112);
FIELD(kova_resource_group_t, cleanup_bps, 120);
FIELD(kova_resource_group_t, reserved, 124);

LAYOUT(kova_task_sched_sidecar_t, 32, 8);
FIELD(kova_task_sched_sidecar_t, group, 0);
FIELD(kova_task_sched_sidecar_t, slot_generation, 8);
FIELD(kova_task_sched_sidecar_t, ready_since_ns, 16);
FIELD(kova_task_sched_sidecar_t, home_worker, 24);
FIELD(kova_task_sched_sidecar_t, last_worker, 26);
FIELD(kova_task_sched_sidecar_t, flags, 28);
FIELD(kova_task_sched_sidecar_t, priority, 30);
FIELD(kova_task_sched_sidecar_t, lane, 31);

LAYOUT(kova_task_slot_meta_t, 64, 8);
FIELD(kova_task_slot_meta_t, refs, 0);
FIELD(kova_task_slot_meta_t, incarnation, 8);
FIELD(kova_task_slot_meta_t, delivery_refs, 16);
FIELD(kova_task_slot_meta_t, flags, 20);
FIELD(kova_task_slot_meta_t, meter, 24);
FIELD(kova_task_slot_meta_t, completion, 32);
FIELD(kova_task_slot_meta_t, resource_ticket, 40);
FIELD(kova_task_slot_meta_t, sample, 48);
FIELD(kova_task_slot_meta_t, slot_index, 56);
FIELD(kova_task_slot_meta_t, next_free, 60);

LAYOUT(kova_frame_counters_t, 64, 64);
FIELD(kova_frame_counters_t, frame_live, 0);
FIELD(kova_frame_counters_t, frame_peak, 8);
FIELD(kova_frame_counters_t, chunk_committed, 16);
FIELD(kova_frame_counters_t, inline_live, 24);
FIELD(kova_frame_counters_t, heap_live, 32);
FIELD(kova_frame_counters_t, pending_reclaim, 40);
FIELD(kova_frame_counters_t, retained_cache, 48);
FIELD(kova_frame_counters_t, reserved, 56);

LAYOUT(kova_park_stripe_t, 64, 64);
FIELD(kova_park_stripe_t, gate, 0);
FIELD(kova_park_stripe_t, parked, 8);
FIELD(kova_park_stripe_t, ready_held, 16);
FIELD(kova_park_stripe_t, registered, 24);

LAYOUT(kova_resource_cell_t, 64, 64);
FIELD(kova_resource_cell_t, hard_limit, 0);
FIELD(kova_resource_cell_t, soft_limit, 8);
FIELD(kova_resource_cell_t, reserved, 16);
FIELD(kova_resource_cell_t, logical_live, 24);
FIELD(kova_resource_cell_t, peak, 32);
FIELD(kova_resource_cell_t, rejected, 40);
FIELD(kova_resource_cell_t, settled, 48);
FIELD(kova_resource_cell_t, flags, 56);

LAYOUT(kova_resource_ticket_t, 48, 8);
FIELD(kova_resource_ticket_t, resource_id, 0);
FIELD(kova_resource_ticket_t, generation, 8);
FIELD(kova_resource_ticket_t, amount, 16);
FIELD(kova_resource_ticket_t, serial, 24);
FIELD(kova_resource_ticket_t, kind, 32);
FIELD(kova_resource_ticket_t, state, 36);
FIELD(kova_resource_ticket_t, owner, 40);

LAYOUT(kova_resource_request_t, 96, 8);
FIELD(kova_resource_request_t, amount, 0);
FIELD(kova_resource_request_t, physical_bytes, 88);

LAYOUT(kova_sched_fifo_t, 16, 8);
FIELD(kova_sched_fifo_t, head, 0);
FIELD(kova_sched_fifo_t, tail, 8);

LAYOUT(kova_sched_heap_t, 16, 8);
FIELD(kova_sched_heap_t, entries, 0);
FIELD(kova_sched_heap_t, size, 8);
FIELD(kova_sched_heap_t, capacity, 12);

LAYOUT(kova_worker_group_state_t, 256, 64);
FIELD(kova_worker_group_state_t, vruntime, 0);
FIELD(kova_worker_group_state_t, cpu_credit_ns, 8);
FIELD(kova_worker_group_state_t, io_byte_credit, 16);
FIELD(kova_worker_group_state_t, io_op_credit, 24);
FIELD(kova_worker_group_state_t, last_run_ns, 32);
FIELD(kova_worker_group_state_t, oldest_background_ns, 40);
FIELD(kova_worker_group_state_t, group, 48);
FIELD(kova_worker_group_state_t, active_heap_index, 56);
FIELD(kova_worker_group_state_t, worker_index, 60);
FIELD(kova_worker_group_state_t, flags, 62);
FIELD(kova_worker_group_state_t, priority, 64);
FIELD(kova_worker_group_state_t, cleanup, 112);
FIELD(kova_worker_group_state_t, deadline, 128);
FIELD(kova_worker_group_state_t, priority_deficit, 144);
FIELD(kova_worker_group_state_t, cleanup_deficit_ns, 168);
FIELD(kova_worker_group_state_t, deadline_credit_ns, 176);
FIELD(kova_worker_group_state_t, lifo_started_ns, 184);
FIELD(kova_worker_group_state_t, lifo, 192);
FIELD(kova_worker_group_state_t, runnable_count, 200);
FIELD(kova_worker_group_state_t, lease_id, 208);
FIELD(kova_worker_group_state_t, enqueue_sequence, 216);
FIELD(kova_worker_group_state_t, observed_generation, 224);
FIELD(kova_worker_group_state_t, next_refill_ns, 232);
FIELD(kova_worker_group_state_t, reserved, 240);

LAYOUT(kova_cpu_authority_t, 64, 64);
FIELD(kova_cpu_authority_t, gate, 0);
FIELD(kova_cpu_authority_t, last_refill_ns, 8);
FIELD(kova_cpu_authority_t, refill_remainder, 16);
FIELD(kova_cpu_authority_t, available_ns, 24);
FIELD(kova_cpu_authority_t, outstanding_ns, 32);
FIELD(kova_cpu_authority_t, debt_ns, 40);
FIELD(kova_cpu_authority_t, running, 48);
FIELD(kova_cpu_authority_t, flags, 52);

LAYOUT(kova_run_lease_t, 64, 8);
FIELD(kova_run_lease_t, group, 0);
FIELD(kova_run_lease_t, group_generation, 8);
FIELD(kova_run_lease_t, lease_id, 16);
FIELD(kova_run_lease_t, reserved_cpu_ns, 24);
FIELD(kova_run_lease_t, start_wall_ns, 32);
FIELD(kova_run_lease_t, start_cpu_ns, 40);
FIELD(kova_run_lease_t, dispatch_limit_ns, 48);
FIELD(kova_run_lease_t, lane, 56);
FIELD(kova_run_lease_t, flags, 60);

LAYOUT(kova_run_budget_t, 64, 8);
FIELD(kova_run_budget_t, task, 0);
FIELD(kova_run_budget_t, lease, 8);
FIELD(kova_run_budget_t, meter, 16);
FIELD(kova_run_budget_t, wall_end_ns, 24);
FIELD(kova_run_budget_t, cpu_start_ns, 32);
FIELD(kova_run_budget_t, cpu_limit_ns, 40);
FIELD(kova_run_budget_t, next_clock_check_ns, 48);
FIELD(kova_run_budget_t, fuel, 56);
FIELD(kova_run_budget_t, clock_countdown, 60);
FIELD(kova_run_budget_t, level, 62);
FIELD(kova_run_budget_t, flags, 63);

LAYOUT(kova_io_completion_t, 128, 64);
FIELD(kova_io_completion_t, refs, 0);
FIELD(kova_io_completion_t, phase, 4);
FIELD(kova_io_completion_t, pool_generation, 8);
FIELD(kova_io_completion_t, slot_generation, 16);
FIELD(kova_io_completion_t, wait_generation, 24);
FIELD(kova_io_completion_t, task, 32);
FIELD(kova_io_completion_t, scheduler, 40);
FIELD(kova_io_completion_t, task_slot, 48);
FIELD(kova_io_completion_t, home_worker, 52);
FIELD(kova_io_completion_t, flags, 54);
FIELD(kova_io_completion_t, bindings, 56);
FIELD(kova_io_completion_t, reserved0, 60);
FIELD(kova_io_completion_t, result, 64);
FIELD(kova_io_completion_t, status, 72);
FIELD(kova_io_completion_t, source, 76);
FIELD(kova_io_completion_t, completed_ns, 80);
FIELD(kova_io_completion_t, registration, 88);
FIELD(kova_io_completion_t, owner_ticket, 96);
FIELD(kova_io_completion_t, sample, 104);
FIELD(kova_io_completion_t, next, 112);
FIELD(kova_io_completion_t, pool_index, 120);
FIELD(kova_io_completion_t, result_flags, 124);

LAYOUT(kova_offload_limits_t, 40, 8);
FIELD(kova_offload_limits_t, max_running, 0);
FIELD(kova_offload_limits_t, max_queued, 8);
FIELD(kova_offload_limits_t, max_admission_waiters, 16);
FIELD(kova_offload_limits_t, max_pending_bytes, 24);
FIELD(kova_offload_limits_t, max_wait_ns, 32);

LAYOUT(kova_completion_inbox_t, 128, 64);
FIELD(kova_completion_inbox_t, incoming, 0);
FIELD(kova_completion_inbox_t, depth, 8);
FIELD(kova_completion_inbox_t, pending, 12);
FIELD(kova_completion_inbox_t, published, 16);
FIELD(kova_completion_inbox_t, consumer_head, 64);
FIELD(kova_completion_inbox_t, consumer_tail, 72);
FIELD(kova_completion_inbox_t, consumed, 80);
FIELD(kova_completion_inbox_t, spill_count, 88);
FIELD(kova_completion_inbox_t, max_depth, 96);

LAYOUT(kova_latency_sample_t, 96, 8);
FIELD(kova_latency_sample_t, t, 0);
FIELD(kova_latency_sample_t, task_id, 64);
FIELD(kova_latency_sample_t, generation, 72);
FIELD(kova_latency_sample_t, source, 80);
FIELD(kova_latency_sample_t, owner, 84);
FIELD(kova_latency_sample_t, valid_mask, 86);
FIELD(kova_latency_sample_t, flags, 87);
FIELD(kova_latency_sample_t, sequence, 88);

LAYOUT(kova_m23_hooks_t, 32, 8);
FIELD(kova_m23_hooks_t, opaque, 0);
FIELD(kova_m23_hooks_t, before_resume, 8);
FIELD(kova_m23_hooks_t, drop_enter, 16);
FIELD(kova_m23_hooks_t, drop_leave, 24);

LAYOUT(kova_precise_item_t, 24, 8);
FIELD(kova_precise_item_t, deadline_ns, 0);
FIELD(kova_precise_item_t, sequence, 8);
FIELD(kova_precise_item_t, entry, 16);

LAYOUT(kova_precise_queue_t, 64, 64);
FIELD(kova_precise_queue_t, items, 0);
FIELD(kova_precise_queue_t, count, 8);
FIELD(kova_precise_queue_t, capacity, 12);
FIELD(kova_precise_queue_t, sequence, 16);
FIELD(kova_precise_queue_t, next_ns, 24);
FIELD(kova_precise_queue_t, rejected, 32);
FIELD(kova_precise_queue_t, promoted, 40);
FIELD(kova_precise_queue_t, late_promotions, 48);

LAYOUT(kova_precise_meta_t, 24, 8);
FIELD(kova_precise_meta_t, heap_index, 0);
FIELD(kova_precise_meta_t, owner_worker, 4);
FIELD(kova_precise_meta_t, location, 6);
FIELD(kova_precise_meta_t, flags, 7);
FIELD(kova_precise_meta_t, raw_deadline_ns, 8);
FIELD(kova_precise_meta_t, timer_generation, 16);

#undef FIELD
#undef LAYOUT

/* Check provider signatures without pulling unimplemented providers into
 * either executable. _Generic does not evaluate its controlling expression. */
#define SIGNATURE(fn, type) _Static_assert(_Generic(&(fn), type: 1, default: 0), #fn)
SIGNATURE(kova_sl_m23_drive, int32_t (*)(keel_task_ctx_t *, kova_m23_mode_t,
                                        const kova_m23_hooks_t *));
SIGNATURE(kova_sl_publish_claimed, void (*)(void *, void *, uint64_t, kova_ready_reason_t));
SIGNATURE(kova_rg_create, int32_t (*)(void *, uint64_t, uint64_t, const void *, void *));
SIGNATURE(kova_resource_reserve, int32_t (*)(kova_resource_group_t *,
                                             const kova_resource_request_t *,
                                             kova_resource_txn_t *));
SIGNATURE(publish_completion, kova_publish_result_t (*)(kova_io_completion_t *,
          uint64_t, uint64_t, int32_t, int64_t, kova_completion_source_t));
SIGNATURE(kova_reactor_wait_fd_completion, int32_t (*)(void *, int64_t, uint32_t, void *,
          uint64_t, kova_io_completion_t *, void **));
SIGNATURE(kova_fair_take, ready_task_t *(*)(ws_worker_t *, uint64_t, kova_run_lease_t *));
SIGNATURE(kova_run_budget_slow, bool (*)(kova_run_budget_t *, uint32_t));
#undef SIGNATURE

#ifdef METERED
#define MODE "metered_attached"
#else
#define MODE "default"
#endif

static void check(const char *name, uint64_t actual, uint64_t expected) {
    if (actual == expected) return;
    fprintf(stderr, "{\"case\":\"%s\",\"slice\":\"s0\",\"mode\":\"" MODE "\","
            "\"seed\":0,\"generation\":42,\"sequence\":[],"
            "\"expected\":%" PRIu64 ",\"actual\":%" PRIu64 "}\n", name, expected, actual);
    exit(EXIT_FAILURE);
}

static void task_layout(void) {
    kova_sl_slab_stats_t stats = {0};
    kova_sl_slab_stats_read(&stats);
    check("task_platform", stats.sizeof_task_platform, 768);
    check("task_allocation", stats.task_alloc_bytes, 1024);

    /* Probe private storage through a fresh, unpublished allocation. The
     * platform pointer lives in the last word of the reserved prefix. */
    unsigned char *task = kova_sl_task_alloc(offsetof(keel_sl_task_layout_t, bytes));
    check("allocation", task != NULL, 1);
    check("task_alignment", (uintptr_t)task % 64, 0);
    void *platform;
    memcpy(&platform, task + 32, sizeof(platform));
    check("platform_offset", platform == task + 256, 1);
    uint64_t raw;
    memcpy(&raw, task + 256 + 728, sizeof(raw));
    check("ctrl_offset", raw, kova_sl_tc_load(task));
    check("initial_ctrl", raw, kova_tc_pack(KOVA_TC_SCHEDULED, false, 0, 1));
    kova_sl_task_free((struct sl_task_view *)task);

    uint64_t word = kova_tc_pack(KOVA_TC_READY_HELD, true, 2047, KOVA_TC_GEN_MAX);
    check("ctrl_encoding", word, UINT64_C(0xfffffffffffffff4));
    check("ctrl_phase", kova_tc_phase(word), KOVA_TC_READY_HELD);
    check("ctrl_cancel", kova_tc_cancel_req(word), 1);
    check("ctrl_leases", kova_tc_inflight(word), 2047);
    check("ctrl_generation", kova_tc_gen(word), KOVA_TC_GEN_MAX);
}

#ifdef KOVA_RT_TEST_HOOKS
static void record_hook(rt053_hook_t point, void *task, uint64_t generation) {
    check("hook_point", point, RT053_H_OUTCOME_STORED);
    check("hook_generation", generation, 42);
    ++*(unsigned *)task;
}
#endif

static void fixture_contract(void) {
    kova_io_completion_t c;
    rt053_completion_init(&c, 17, 23, 42);
    check("completion_refs", atomic_load(&c.refs), 1);
    check("completion_registered", atomic_load(&c.phase), KOVA_IO_REGISTERED);
    check("completion_unbound", atomic_load(&c.bindings), 0);
    check("pool_generation", c.pool_generation, 17);
    check("slot_generation", c.slot_generation, 23);
    check("wait_generation", c.wait_generation, 42);
    check("invalid_worker", c.home_worker, UINT16_MAX);

    kova_latency_sample_t sample = {0};
    rt053_clock_set(100);
    rt053_stamp(&sample, KOVA_T0_ARRIVAL);
    rt053_clock_set(125);
    rt053_stamp(&sample, KOVA_T3_RESULT);
    rt053_clock_set(133);
    rt053_stamp(&sample, KOVA_T7_RESUMED);
    check("early_validity", sample.valid_mask, 0x89);
    check("return_ns", sample.t[7] - sample.t[0], 33);

    unsigned calls = 0;
#ifdef KOVA_RT_TEST_HOOKS
    rt053_set_hook(record_hook);
    RT053_HOOK(RT053_H_OUTCOME_STORED, &calls, c.wait_generation);
    rt053_set_hook(NULL);
    RT053_HOOK(RT053_H_OUTCOME_STORED, &calls, c.wait_generation);
    check("hook_dispatch", calls, 1);
#else
    RT053_HOOK(RT053_H_OUTCOME_STORED, &calls, ++calls);
    check("disabled_hook", calls, 0);
#endif
}

static bool before_resume(void *opaque, bool can_yield) {
    unsigned *step = opaque;
    check("before_resume", (*step)++, 0);
    return can_yield;
}

static void drop_enter(void *opaque) {
    unsigned *step = opaque;
    check("drop_enter", (*step)++, 1);
}

static void drop_leave(void *opaque) {
    unsigned *step = opaque;
    check("drop_leave", (*step)++, 2);
}

static void callback_abi(void) {
    unsigned step = 0;
    const kova_m23_hooks_t hooks = {&step, before_resume, drop_enter, drop_leave};
    check("hook_return", hooks.before_resume(hooks.opaque, true), 1);
    hooks.drop_enter(hooks.opaque);
    hooks.drop_leave(hooks.opaque);
    check("hook_count", step, 3);
}

extern int32_t kova_sl_local_step(keel_sl_sched_t *sched);

static int32_t resume_frame(keel_coro_frame_hdr_t *frame, keel_task_ctx_t *ctx) {
    check("resume_ctx", ctx == keel_sl_current_ctx(), 1);
    check("resume_once", frame->state++, 0);
    KovaExecutionFactsViewV1 view;
#ifdef METERED
    check("meter_visible", kova_execution_read(&view), 1);
    check("meter_task", view.task_id, 53);
#else
    check("meter_absent", kova_execution_read(&view), 0);
#endif
    return KEEL_POLL_READY;
}

static int32_t destroy_frame(keel_coro_frame_hdr_t *frame, keel_task_ctx_t *ctx) {
    check("destroy_ctx", ctx == keel_sl_current_ctx(), 1);
    check("destroy_once", frame->state++, 1);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t *init_frame(keel_task_ctx_t *ctx, void *arg, void *out) {
    check("init_out", out == NULL, 1);
    keel_coro_frame_link(ctx, arg, resume_frame, destroy_frame, "rt053",
                         sizeof(keel_coro_frame_hdr_t), 0);
    return arg;
}

static void stackless_selection(void) {
    keel_sl_sched_t *sched = keel_sl_sched_create_local(1);
    check("local_scheduler", sched != NULL, 1);
    keel_coro_frame_hdr_t frame = {0};
    KovaExecutionMeter meter;
    kova_meter_init(&meter, 53, 128, 0);
    int32_t rc = kova_sl_spawn_metered(sched, (uintptr_t)init_frame, &frame, NULL, true, &meter);
#ifdef METERED
    check("metered_admission", rc, 0);
#else
    /* The ordinary specialization rejects the same request as overloaded. */
    check("default_rejection", rc, 1);
    check("default_admission", keel_sl_sched_spawn_frame(sched, init_frame, &frame, NULL), 0);
#endif
    check("one_dispatch", kova_sl_local_step(sched), 1);
    keel_sl_sched_destroy(sched);
    check("frame_lifecycle", frame.state, 2);
#ifdef METERED
    check("meter_quiescent", meter.phase, KOVA_FINISHED);
#endif
}

int main(void) {
    task_layout();
    fixture_contract();
    callback_abi();
    stackless_selection();
    puts("rt053_abi " MODE " passed");
    return 0;
}
