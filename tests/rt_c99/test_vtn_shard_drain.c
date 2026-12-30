#include "rt_sched_tpc.h"

#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

#define CHECK(condition) do { \
    if (!(condition)) { \
        fprintf(stderr, "line %d: %s\n", __LINE__, #condition); \
        abort(); \
    } \
} while (0)

#define WAIT_LIMIT_NS UINT64_C(3000000000)

enum {
    ADMISSION_CAPACITY = 3,
    REPEAT_ROUNDS = 16,
};

typedef struct {
    atomic_uint entered;
    atomic_uint canceled;
    atomic_uint completed;
    atomic_uint live_args;
    atomic_uint freed_args;
} probe_t;

typedef struct {
    probe_t* probe;
    unsigned id;
} child_arg_t;

typedef struct {
    keel_carrier_waker_t waker;
} wait_arg_t;

typedef struct {
    kova_tpc_group_t* group;
    unsigned capacity;
    unsigned child_count;
    unsigned expected_rejected;
    int expected_join;
    int32_t attempt_status;
    bool close_first;
    probe_t probe;
    _Atomic(kova_tpc_scope_t) scope;
    atomic_bool attempt_done;
    atomic_bool finish_done;
} stage_t;

typedef struct {
    _Atomic(kova_tpc_scope_t) scope;
    atomic_bool created;
    atomic_bool attempted;
    atomic_bool finish_done;
    atomic_int status;
    probe_t probe;
} foreign_stage_t;

static void probe_init(probe_t* probe) {
    atomic_init(&probe->entered, 0);
    atomic_init(&probe->canceled, 0);
    atomic_init(&probe->completed, 0);
    atomic_init(&probe->live_args, 0);
    atomic_init(&probe->freed_args, 0);
}

static void wake_child(void* arg) {
    wait_arg_t* wait = arg;
    keel_waker_wake(wait->waker);
}

static void child_arg_release(child_arg_t* child_arg) {
    probe_t* probe = child_arg->probe;
    free(child_arg);
    atomic_fetch_sub(&probe->live_args, 1);
    atomic_fetch_add(&probe->freed_args, 1);
}

static int parking_child(keel_cancel_state_t* cancel, void* arg, int64_t* result) {
    child_arg_t* child_arg = arg;
    probe_t* probe = child_arg->probe;
    unsigned id = child_arg->id;
    child_arg_release(child_arg);
    atomic_fetch_add(&probe->entered, 1);
    if (!keel_cancel_is_canceled(cancel)) {
        keel_carrier_waker_t waker = keel_coro_arm_waker();
        CHECK(waker.target != NULL);
        wait_arg_t wait = {.waker = waker};
        keel_cancel_subscription_t* subscription = keel_cancel_subscribe(cancel, wake_child, &wait);
        if (subscription != NULL) {
            if (!keel_cancel_is_canceled(cancel)) keel_coro_park_with_waker(waker, 0);
            keel_cancel_unsubscribe(subscription);
        }
        keel_coro_disarm_waker(waker);
        keel_waker_release(waker);
    }
    CHECK(keel_cancel_is_canceled(cancel));
    atomic_fetch_add(&probe->canceled, 1);
    atomic_fetch_add(&probe->completed, 1);
    if (result) *result = (int64_t)id;
    return 0;
}

static int immediate_child(keel_cancel_state_t* cancel, void* arg, int64_t* result) {
    (void)cancel;
    child_arg_t* child_arg = arg;
    probe_t* probe = child_arg->probe;
    unsigned id = child_arg->id;
    child_arg_release(child_arg);
    atomic_fetch_add(&probe->entered, 1);
    atomic_fetch_add(&probe->completed, 1);
    if (result) *result = (int64_t)id;
    return 0;
}

static int32_t spawn_task(kova_tpc_scope_t scope, probe_t* probe, unsigned id,
                          kova_tpc_scope_task_fn fn) {
    child_arg_t* arg = calloc(1, sizeof(*arg));
    CHECK(arg);
    arg->probe = probe;
    arg->id = id;
    atomic_fetch_add(&probe->live_args, 1);
    int32_t status = kova_tpc_scope_spawn(scope, fn, arg);
    if (status != KEEL_SPAWN_OK) {
        atomic_fetch_sub(&probe->live_args, 1);
        free(arg);
    }
    return status;
}

static void wait_flag_main(atomic_bool* flag, const char* label) {
    uint64_t end = keel_monotonic_now_ns() + WAIT_LIMIT_NS;
    while (!atomic_load(flag) && keel_monotonic_now_ns() < end) {
        keel_wait_spin_yield();
    }
    if (!atomic_load(flag)) {
        fprintf(stderr, "timeout waiting for %s\n", label);
        abort();
    }
}

static void wait_entered_main(probe_t* probe, unsigned expected) {
    uint64_t end = keel_monotonic_now_ns() + WAIT_LIMIT_NS;
    while (atomic_load(&probe->entered) < expected) {
        CHECK(keel_monotonic_now_ns() < end);
        keel_wait_spin_yield();
    }
}

static void wait_drained_main(kova_tpc_scope_t scope) {
    uint64_t end = keel_monotonic_now_ns() + WAIT_LIMIT_NS;
    while (kova_tpc_scope_active(scope) != 0 || kova_tpc_scope_registrations(scope) != 0) {
        CHECK(keel_monotonic_now_ns() < end);
        keel_wait_spin_yield();
    }
}

static void check_counts(kova_tpc_scope_t scope, probe_t* probe,
                         uint64_t admitted, uint64_t rejected, bool expect_canceled) {
    CHECK(kova_tpc_scope_active(scope) == 0);
    CHECK(kova_tpc_scope_registrations(scope) == 0);
    CHECK(kova_tpc_scope_admitted(scope) == admitted);
    CHECK(kova_tpc_scope_rejected(scope) == rejected);
    CHECK(kova_tpc_scope_completed(scope) == admitted);
    CHECK(atomic_load(&probe->live_args) == 0);
    CHECK(atomic_load(&probe->freed_args) == atomic_load(&probe->entered));
    CHECK(atomic_load(&probe->completed) == atomic_load(&probe->entered));
    if (expect_canceled) {
        CHECK(atomic_load(&probe->canceled) == atomic_load(&probe->entered));
    }
}

static void create_stage_scope(void* arg) {
    stage_t* stage = arg;
    kova_tpc_scope_t scope = kova_tpc_scope_create(stage->capacity, 0);
    CHECK(scope);
    atomic_store(&stage->scope, scope);
    for (unsigned i = 0; i < stage->child_count; ++i) {
        CHECK(spawn_task(scope, &stage->probe, i, parking_child) == KEEL_SPAWN_OK);
    }
    CHECK(kova_tpc_scope_rejected(scope) == 0);
    if (stage->close_first) CHECK(!kova_tpc_scope_close(scope));
    stage->attempt_status = spawn_task(scope, &stage->probe, 99, immediate_child);
    atomic_store(&stage->attempt_done, true);
}

static void launch_create_stage(void* arg) {
    CHECK(keel_vthread_spawn_native(kova_tpc_local_manager(), create_stage_scope, arg) == 0);
}

static void finish_stage_scope(void* arg) {
    stage_t* stage = arg;
    kova_tpc_scope_t scope = atomic_load(&stage->scope);
    CHECK(kova_tpc_scope_join(scope) == stage->expected_join);
    check_counts(scope, &stage->probe, stage->child_count, stage->expected_rejected, true);
    CHECK(kova_tpc_scope_destroy(scope) == 0);
    atomic_store(&stage->finish_done, true);
}

static void launch_finish_stage(void* arg) {
    CHECK(keel_vthread_spawn_native(kova_tpc_local_manager(), finish_stage_scope, arg) == 0);
}

static void run_stage(kova_tpc_group_t* group, unsigned capacity, unsigned children,
                      bool close_first) {
    stage_t stage = {
        .group = group,
        .capacity = capacity,
        .child_count = children,
        .expected_rejected = 1,
        .expected_join = -1,
        .attempt_status = KEEL_SPAWN_SHUTTING_DOWN,
        .close_first = close_first,
    };
    probe_init(&stage.probe);
    atomic_init(&stage.scope, 0);
    atomic_init(&stage.attempt_done, false);
    atomic_init(&stage.finish_done, false);
    CHECK(kova_tpc_send(group, 0, launch_create_stage, NULL, &stage) == KOVA_TPC_ACCEPTED);
    wait_entered_main(&stage.probe, children);
    kova_tpc_scope_t scope = atomic_load(&stage.scope);
    CHECK(scope != 0);
    CHECK(kova_tpc_scope_capacity(scope) == capacity);
    CHECK(kova_tpc_scope_active(scope) == children);
    CHECK(kova_tpc_scope_registrations(scope) == children);
    CHECK(kova_tpc_scope_admitted(scope) == children);
    wait_flag_main(&stage.attempt_done, "stage attempt");
    if (close_first) {
        CHECK(kova_tpc_scope_is_closed(scope));
        CHECK(stage.attempt_status == KEEL_SPAWN_SHUTTING_DOWN);
    } else {
        CHECK(stage.attempt_status == KEEL_SPAWN_OVERLOADED);
    }
    CHECK(kova_tpc_scope_active(scope) == children);
    CHECK(kova_tpc_scope_registrations(scope) == children);
    CHECK(kova_tpc_scope_admitted(scope) == children);
    CHECK(kova_tpc_scope_rejected(scope) == 1);
    kova_tpc_scope_cancel(scope);
    wait_drained_main(scope);
    CHECK(kova_tpc_send(group, 0, launch_finish_stage, NULL, &stage) == KOVA_TPC_ACCEPTED);
    wait_flag_main(&stage.finish_done, "stage finish");
}

static void basic_checks_task(void* arg) {
    atomic_bool* done = arg;
    CHECK(kova_tpc_local_manager() != 0);
    CHECK(kova_tpc_scope_create(0, 0) == 0);
    CHECK(kova_tpc_scope_create(1, -1) == 0);

    probe_t closed_probe;
    probe_init(&closed_probe);
    kova_tpc_scope_t closed = kova_tpc_scope_create(1, 0);
    CHECK(closed);
    CHECK(kova_tpc_scope_capacity(closed) == 1);
    CHECK(kova_tpc_scope_close(closed));
    CHECK(kova_tpc_scope_is_closed(closed));
    CHECK(spawn_task(closed, &closed_probe, 20, immediate_child) == KEEL_SPAWN_SHUTTING_DOWN);
    check_counts(closed, &closed_probe, 0, 1, false);
    CHECK(kova_tpc_scope_destroy(closed) == 0);
    CHECK(kova_tpc_scope_capacity(closed) == 0);
    CHECK(spawn_task(closed, &closed_probe, 22, immediate_child) == KEEL_SPAWN_SHUTTING_DOWN);

    probe_t joined_probe;
    probe_init(&joined_probe);
    kova_tpc_scope_t joined = kova_tpc_scope_create(1, 0);
    CHECK(joined);
    CHECK(joined != closed);
    CHECK(kova_tpc_scope_capacity(closed) == 0);
    CHECK(kova_tpc_scope_join(joined) == 0);
    CHECK(kova_tpc_scope_is_closed(joined));
    CHECK(spawn_task(joined, &joined_probe, 21, immediate_child) == KEEL_SPAWN_SHUTTING_DOWN);
    check_counts(joined, &joined_probe, 0, 1, false);
    CHECK(kova_tpc_scope_destroy(joined) == 0);

    for (unsigned round = 0; round < REPEAT_ROUNDS; ++round) {
        probe_t probe;
        probe_init(&probe);
        kova_tpc_scope_t scope = kova_tpc_scope_create(2, 0);
        CHECK(scope);
        CHECK(spawn_task(scope, &probe, 0, immediate_child) == KEEL_SPAWN_OK);
        CHECK(spawn_task(scope, &probe, 1, immediate_child) == KEEL_SPAWN_OK);
        CHECK(kova_tpc_scope_join(scope) == 0);
        check_counts(scope, &probe, 2, 0, false);
        CHECK(kova_tpc_scope_destroy(scope) == 0);
    }
    atomic_store(done, true);
}

static void launch_basic_checks(void* arg) {
    CHECK(keel_vthread_spawn_native(kova_tpc_local_manager(), basic_checks_task, arg) == 0);
}

static void foreign_create_scope(void* arg) {
    foreign_stage_t* stage = arg;
    CHECK(kova_tpc_current_id() == 0);
    kova_tpc_scope_t scope = kova_tpc_scope_create(1, 0);
    CHECK(scope);
    atomic_store(&stage->scope, scope);
    atomic_store(&stage->created, true);
}

static void foreign_spawn_scope(void* arg) {
    foreign_stage_t* stage = arg;
    CHECK(kova_tpc_current_id() == 1);
    kova_tpc_scope_t scope = atomic_load(&stage->scope);
    CHECK(scope != 0);
    int32_t status = spawn_task(scope, &stage->probe, 30, immediate_child);
    atomic_store(&stage->status, (int)status);
    atomic_store(&stage->attempted, true);
}

static void foreign_destroy_scope(void* arg) {
    foreign_stage_t* stage = arg;
    CHECK(kova_tpc_current_id() == 0);
    kova_tpc_scope_t scope = atomic_load(&stage->scope);
    CHECK(scope != 0);
    CHECK(atomic_load(&stage->status) == KOVA_TPC_SCOPE_WRONG_SHARD);
    CHECK(kova_tpc_scope_join(scope) == 0);
    check_counts(scope, &stage->probe, 0, 1, false);
    CHECK(kova_tpc_scope_destroy(scope) == 0);
    atomic_store(&stage->finish_done, true);
}

static void run_foreign_shard_rejection(void) {
    kova_tpc_group_t* group = kova_tpc_start(2, 4, false);
    CHECK(group);
    foreign_stage_t stage;
    probe_init(&stage.probe);
    atomic_init(&stage.scope, 0);
    atomic_init(&stage.created, false);
    atomic_init(&stage.attempted, false);
    atomic_init(&stage.finish_done, false);
    atomic_init(&stage.status, KEEL_SPAWN_OK);
    CHECK(kova_tpc_send(group, 0, foreign_create_scope, NULL, &stage) == KOVA_TPC_ACCEPTED);
    wait_flag_main(&stage.created, "foreign create");
    CHECK(kova_tpc_send(group, 1, foreign_spawn_scope, NULL, &stage) == KOVA_TPC_ACCEPTED);
    wait_flag_main(&stage.attempted, "foreign spawn");
    CHECK(atomic_load(&stage.status) == KOVA_TPC_SCOPE_WRONG_SHARD);
    kova_tpc_scope_t scope = atomic_load(&stage.scope);
    CHECK(scope != 0);
    CHECK(kova_tpc_scope_active(scope) == 0);
    CHECK(kova_tpc_scope_registrations(scope) == 0);
    CHECK(kova_tpc_scope_admitted(scope) == 0);
    CHECK(kova_tpc_scope_rejected(scope) == 1);
    CHECK(kova_tpc_scope_completed(scope) == 0);
    CHECK(atomic_load(&stage.probe.live_args) == 0);
    CHECK(kova_tpc_send(group, 0, foreign_destroy_scope, NULL, &stage) == KOVA_TPC_ACCEPTED);
    wait_flag_main(&stage.finish_done, "foreign finish");
    CHECK(kova_tpc_join(group));
    kova_tpc_destroy(group);
}

int main(void) {
    CHECK(kova_tpc_scope_create(1, 0) == 0);
    kova_tpc_group_t* group = kova_tpc_start(1, 4, false);
    CHECK(group);
    run_stage(group, ADMISSION_CAPACITY, ADMISSION_CAPACITY, false);
    run_stage(group, 2, 1, true);
    atomic_bool basic_done;
    atomic_init(&basic_done, false);
    CHECK(kova_tpc_send(group, 0, launch_basic_checks, NULL, &basic_done) == KOVA_TPC_ACCEPTED);
    wait_flag_main(&basic_done, "basic checks");
    CHECK(kova_tpc_join(group));
    kova_tpc_destroy(group);
    run_foreign_shard_rejection();
    printf("test_vtn_shard_drain: PASS\n");
    return 0;
}
