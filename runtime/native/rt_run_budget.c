#include "rt_run_budget.h"
#include "rt_stackless_internal.h"
#include <stdlib.h>

/* Workers keep their estimate across task migrations. The active budget
 * belongs to the dispatch stack, including when a nested driver takes over. */
static KEEL_THREAD_LOCAL uint64_t checkpoint_ns;
static KEEL_THREAD_LOCAL kova_run_budget_t* active;

/* The sealed inline helper decrements clock_countdown exactly once per
 * fast checkpoint. Fold those calls into the dispatch count at each reset
 * and at exit. A slow checkpoint bypasses the inline decrement. */
typedef struct calibration {
    struct calibration* parent;
    uint64_t checkpoints;
    uint16_t countdown;
} calibration_t;

static KEEL_THREAD_LOCAL calibration_t root;
static KEEL_THREAD_LOCAL calibration_t* calibration;

static uint64_t checkpoints(const kova_run_budget_t* b) {
    if (!calibration || active != b || !b->level) return 0;
    uint16_t start = calibration->countdown;
    return calibration->checkpoints +
           (start > b->clock_countdown ? start - b->clock_countdown : 0);
}

#ifdef KOVA_RT_TEST_HOOKS
uint64_t kova_run_test_checkpoints(void) { return checkpoints(active); }
uint64_t kova_run_test_estimate(void) { return checkpoint_ns; }
static KEEL_THREAD_LOCAL uint64_t (*clock_override)(bool);
void kova_run_test_clock(uint64_t (*clock)(bool)) {
    clock_override = clock;
    checkpoint_ns = 0;
}
#endif

static uint64_t now(bool thread) {
#ifdef KOVA_RT_TEST_HOOKS
    if (clock_override) return clock_override(thread);
#endif
    return kova_execution_clock(thread);
}

static uint64_t add_time(uint64_t start, uint64_t delta) {
    return delta > UINT64_MAX - start ? UINT64_MAX : start + delta;
}

kova_run_budget_t* kova_run_current(void* task) {
    return active && active->task == task ? active : NULL;
}

/* At pause, replace each baseline with elapsed time. At resume the same
 * subtraction restores a baseline excluding the entire nested interval.
 * Lease timestamps and absolute wall deadlines stay unchanged. */
static void rebase(kova_run_budget_t* b, uint64_t wall, uint64_t cpu) {
    if (cpu == UINT64_MAX || cpu < b->cpu_start_ns)
        b->flags |= KOVA_RUN_CONSERVATIVE_WALL;
    else
        b->cpu_start_ns = cpu - b->cpu_start_ns;
    b->next_clock_check_ns = wall != UINT64_MAX && wall >= b->next_clock_check_ns
        ? wall - b->next_clock_check_ns : UINT64_MAX;
}

/* A lease supplies the grant and service slice. Without one the legacy
 * scheduler has no time cap. An attached meter still enables L2. */
kova_run_budget_t* kova_run_enter(kova_run_budget_t* b, void* task,
                                  kova_run_lease_t* lease, KovaExecutionMeter* meter) {
    kova_run_budget_t* previous = active;
    *b = (kova_run_budget_t){
        .task = task, .lease = lease, .meter = meter,
        .level = meter ? KOVA_RUN_L2 : lease ? KOVA_RUN_L1 : KOVA_RUN_L0,
        .fuel = KOVA_RUN_INITIAL_FUEL, .clock_countdown = KOVA_RUN_CLOCK_INTERVAL,
        .wall_end_ns = UINT64_MAX, .cpu_limit_ns = UINT64_MAX
    };
    if (b->level || (previous && previous->level)) {
        uint64_t wall = now(false);
        b->next_clock_check_ns = wall;
        b->cpu_start_ns = now(true);
        if (previous && previous->level)
            rebase(previous, wall, b->cpu_start_ns);
        if (lease) {
            lease->start_wall_ns = wall;
            lease->start_cpu_ns = b->cpu_start_ns;
            b->cpu_limit_ns = lease->reserved_cpu_ns;
            uint64_t slice = lease->dispatch_limit_ns;
            if (slice > b->cpu_limit_ns) slice = b->cpu_limit_ns;
            b->wall_end_ns = add_time(wall, slice);
        }
    }
    if (b->level) {
        calibration_t* sample = calibration ? malloc(sizeof(*sample)) : &root;
        if (!sample) keel_rt_fatal_trap("out of memory nesting run calibration");
        *sample = (calibration_t){.parent = calibration, .countdown = b->clock_countdown};
        calibration = sample;
    }
    active = b;
    return previous;
}

static uint64_t measured(kova_run_budget_t* b, uint64_t wall, uint64_t cpu) {
    if (cpu == UINT64_MAX || cpu <= b->cpu_start_ns ||
        (b->flags & KOVA_RUN_CONSERVATIVE_WALL)) {
        b->flags |= KOVA_RUN_CONSERVATIVE_WALL;
        uint64_t start = b->next_clock_check_ns;
        return wall >= start ? wall - start : UINT64_MAX;
    }
    return cpu - b->cpu_start_ns;
}

static void calibrate(uint64_t elapsed, uint64_t checks) {
    if (!checks || elapsed == UINT64_MAX) return;
    uint64_t sample = elapsed / checks;
    if (!sample) sample = 1;
    if (!checkpoint_ns) checkpoint_ns = sample;
    else {
        /* floor((7 * previous + sample) / 8), without overflow. */
        checkpoint_ns = 7 * (checkpoint_ns / 8) + sample / 8 +
                        (7 * (checkpoint_ns % 8) + sample % 8) / 8;
    }
}

uint64_t kova_run_leave(kova_run_budget_t* b, kova_run_budget_t* previous) {
    uint64_t checks = b->level ? checkpoints(b) : 0;
    if (b->level) {
        calibration_t* sample = calibration;
        calibration = sample->parent;
        if (sample != &root) free(sample);
    }
    active = previous;
    if (!b->level && (!previous || !previous->level)) return 0;
    uint64_t cpu = now(true);
    uint64_t wall = now(false);
    if (previous && previous->level) {
        if (cpu < b->cpu_start_ns) previous->flags |= KOVA_RUN_CONSERVATIVE_WALL;
        rebase(previous, wall, cpu);
    }
    if (!b->level) return 0;
    uint64_t start = b->next_clock_check_ns;
    if (wall >= start && wall != UINT64_MAX)
        calibrate(wall - start, checks);
    return measured(b, wall, cpu);
}

static bool check(kova_run_budget_t* b, uint32_t caps, uint64_t wall, bool io_due, uint64_t checks) {
    keel_task_ctx_t* ctx = keel_sl_current_ctx();
    if (ctx && ctx->sched_task_view != b->task) ctx = NULL;
    KovaExecutionMeter* m = b->meter;
    bool safe = (caps & KOVA_CAP_YIELD) && !(b->flags & KOVA_RUN_UNSAFE) &&
                (!m || (m->phase != KOVA_DROP && m->phase != KOVA_CLEANUP)) &&
                (!ctx || (!ctx->cleanup_depth && !ctx->draining_frames &&
                          !ctx->ctx_frame.shared_write_lock_depth && !ctx->park_kind &&
                          !keel_task_ctx_has_park_cancel(ctx)));
    bool cancelled = (caps & KOVA_CAP_CANCEL) && ctx && !ctx->cancel_shield_depth &&
                     atomic_load_explicit(&ctx->canceled, memory_order_acquire);
    bool due = io_due || !b->fuel || (b->flags & KOVA_RUN_LATCHED) || cancelled ||
               (m && m->phase == KOVA_RUNNING && m->quantum && !m->view.fuel);
    if (b->level) {
        uint64_t cpu = measured(b, wall, now(true));
        due |= wall >= b->wall_end_ns || cpu >= b->cpu_limit_ns;
    }
    if (due) {
        b->clock_countdown = 1;
        if (!safe) b->flags |= KOVA_RUN_LATCHED;
        else b->flags &= ~KOVA_RUN_LATCHED;
        return safe;
    }
    if (!b->level) {
        b->clock_countdown = KOVA_RUN_CLOCK_INTERVAL;
        return false;
    }
    uint64_t interval = (b->wall_end_ns - wall) / 4;
    if (interval > 5000) interval = 5000;
    uint64_t estimate = checkpoint_ns;
    if (!estimate && checks && wall > b->next_clock_check_ns)
        estimate = (wall - b->next_clock_check_ns) / checks;
    uint64_t count = interval / (estimate ? estimate : 1);
    b->clock_countdown = count > 32 ? 32 : count ? (uint16_t)count : 1;
    return false;
}

static bool probe(kova_run_budget_t* b, uint32_t caps, uint64_t wall, bool io_due, bool checkpoint) {
    uint64_t checks = checkpoints(b) + checkpoint;
    bool due = check(b, caps, wall, io_due, checks);
    if (b->level && active == b) {
        calibration->checkpoints = checks;
        calibration->countdown = b->clock_countdown;
    }
    return due;
}

bool kova_run_budget_slow(kova_run_budget_t* b, uint32_t caps) {
    /* Both slow branches of the sealed helper bypass the decrement.
     * A forced clock probe between checkpoints has neither condition. */
    return b && probe(b, caps, b->level ? now(false) : 0, false,
                      !b->fuel || b->clock_countdown <= 1);
}

bool kova_io_slice_due(kova_run_budget_t* b, uint64_t started_ns) {
    uint64_t wall = now(false);
    bool expired = wall == UINT64_MAX || wall < started_ns || wall - started_ns >= KOVA_TCP_TURN_NS;
    if (!b) return expired;
    if (b->fuel) --b->fuel;
    return probe(b, KOVA_CAP_YIELD | KOVA_CAP_CANCEL, wall, expired, true);
}
