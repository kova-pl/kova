#include "keel/runtime/rt_conc.h"

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

#define CHECK(cond)                                                            \
    do {                                                                       \
        if (!(cond)) {                                                         \
            fprintf(stderr, "FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond);    \
            exit(1);                                                           \
        }                                                                      \
    } while (0)

typedef struct {
    int status;
    int64_t value;
    bool respect_cancel;
    bool ran;
    bool saw_cancel;
} branch_spec_t;

static int run_branch(keel_cancel_state_t* cancel, void* arg, int64_t* result_out) {
    branch_spec_t* spec = (branch_spec_t*)arg;
    spec->ran = true;
    spec->saw_cancel = keel_cancel_is_canceled(cancel);
    if (spec->respect_cancel && spec->saw_cancel) {
        *result_out = -1;
        return -1;
    }
    *result_out = spec->value;
    return spec->status;
}

static int noop_branch(keel_cancel_state_t* cancel, void* arg, int64_t* result_out) {
    (void)cancel;
    (void)arg;
    *result_out = 0;
    return 0;
}

static void test_all_fail_first_error_and_sentinel_guard(void) {
    keel_task_scope_group_t scope;
    branch_spec_t b0 = {.status = 17, .value = 101, .respect_cancel = true};
    branch_spec_t b1 = {.status = 23, .value = 202, .respect_cancel = true};
    size_t winner_idx = (size_t)0xdeadbeefU;
    int64_t winner_val = INT64_C(0x123456789abcdef);

    keel_task_scope_group_init(&scope, NULL, 0);
    CHECK(keel_task_scope_spawn(&scope, run_branch, &b0) == 0);
    CHECK(keel_task_scope_spawn(&scope, run_branch, &b1) == 1);

    int rc = keel_task_scope_race(&scope, &winner_idx, &winner_val);
    CHECK(rc == 17);
    CHECK(scope.first_error == 17);
    CHECK(scope.error_count == 2);
    CHECK(!scope.fail_fast_triggered);
    CHECK(b0.ran && !b0.saw_cancel);
    CHECK(b1.ran && !b1.saw_cancel);
    CHECK(scope.tasks[0].finished && scope.tasks[0].status == 17);
    CHECK(scope.tasks[1].finished && scope.tasks[1].status == 23);
    CHECK(winner_idx == (size_t)0xdeadbeefU);
    CHECK(winner_val == INT64_C(0x123456789abcdef));
}

static void test_cancel_then_business_error(void) {
    keel_task_scope_group_t scope;
    branch_spec_t b0 = {.status = -1, .value = -1, .respect_cancel = false};
    branch_spec_t b1 = {.status = 42, .value = 420, .respect_cancel = true};
    size_t winner_idx = (size_t)0x55aa55aaU;
    int64_t winner_val = INT64_C(-777);

    keel_task_scope_group_init(&scope, NULL, 0);
    CHECK(keel_task_scope_spawn(&scope, run_branch, &b0) == 0);
    CHECK(keel_task_scope_spawn(&scope, run_branch, &b1) == 1);

    int rc = keel_task_scope_race(&scope, &winner_idx, &winner_val);
    CHECK(rc == 42);
    CHECK(scope.first_error == 42);
    CHECK(scope.error_count == 1);
    CHECK(!scope.fail_fast_triggered);
    CHECK(b0.ran && b1.ran && !b1.saw_cancel);
    CHECK(winner_idx == (size_t)0x55aa55aaU);
    CHECK(winner_val == INT64_C(-777));
}

static void test_fail_then_win(void) {
    keel_task_scope_group_t scope;
    branch_spec_t b0 = {.status = 17, .value = 170, .respect_cancel = true};
    branch_spec_t b1 = {.status = 0, .value = 9001, .respect_cancel = true};
    size_t winner_idx = SIZE_MAX;
    int64_t winner_val = -1;

    keel_task_scope_group_init(&scope, NULL, 0);
    CHECK(keel_task_scope_spawn(&scope, run_branch, &b0) == 0);
    CHECK(keel_task_scope_spawn(&scope, run_branch, &b1) == 1);

    int rc = keel_task_scope_race(&scope, &winner_idx, &winner_val);
    CHECK(rc == 0);
    CHECK(winner_idx == 1);
    CHECK(winner_val == 9001);
    CHECK(b0.ran && !b0.saw_cancel);
    CHECK(b1.ran && !b1.saw_cancel);
    CHECK(scope.first_error == 17);
    CHECK(scope.error_count == 1);
    CHECK(!scope.fail_fast_triggered);
}

static void test_first_win_cancels_siblings(void) {
    keel_task_scope_group_t scope;
    branch_spec_t b0 = {.status = 0, .value = 111, .respect_cancel = true};
    branch_spec_t b1 = {.status = 0, .value = 222, .respect_cancel = false};
    size_t winner_idx = SIZE_MAX;
    int64_t winner_val = -1;

    keel_task_scope_group_init(&scope, NULL, 0);
    CHECK(keel_task_scope_spawn(&scope, run_branch, &b0) == 0);
    CHECK(keel_task_scope_spawn(&scope, run_branch, &b1) == 1);

    int rc = keel_task_scope_race(&scope, &winner_idx, &winner_val);
    CHECK(rc == 0);
    CHECK(winner_idx == 0);
    CHECK(winner_val == 111);
    CHECK(b0.ran && !b0.saw_cancel);
    CHECK(b1.ran && b1.saw_cancel);
    CHECK(scope.tasks[0].finished && scope.tasks[0].status == 0);
    CHECK(scope.tasks[1].finished);
    CHECK(scope.error_count == 0);
}

static void test_all_canceled(void) {
    keel_task_scope_group_t scope;
    branch_spec_t b0 = {.status = -1, .value = -1, .respect_cancel = false};
    branch_spec_t b1 = {.status = -1, .value = -1, .respect_cancel = false};
    size_t winner_idx = (size_t)77U;
    int64_t winner_val = INT64_C(88);

    keel_task_scope_group_init(&scope, NULL, 0);
    CHECK(keel_task_scope_spawn(&scope, run_branch, &b0) == 0);
    CHECK(keel_task_scope_spawn(&scope, run_branch, &b1) == 1);

    int rc = keel_task_scope_race(&scope, &winner_idx, &winner_val);
    CHECK(rc == -1);
    CHECK(scope.first_error == 0);
    CHECK(scope.error_count == 0);
    CHECK(winner_idx == (size_t)77U);
    CHECK(winner_val == INT64_C(88));
}

static void test_empty_scope(void) {
    keel_task_scope_group_t scope;
    size_t winner_idx = (size_t)1234U;
    int64_t winner_val = INT64_C(5678);

    keel_task_scope_group_init(&scope, NULL, 0);
    int rc = keel_task_scope_race(&scope, &winner_idx, &winner_val);
    CHECK(rc == -1);
    CHECK(scope.task_count == 0);
    CHECK(scope.first_error == 0);
    CHECK(scope.error_count == 0);
    CHECK(winner_idx == (size_t)1234U);
    CHECK(winner_val == INT64_C(5678));
}

static void test_null_entry_rejected(void) {
    keel_task_scope_group_t scope;
    keel_task_scope_group_init(&scope, NULL, 0);

    CHECK(keel_task_scope_spawn(NULL, noop_branch, NULL) == -1);
    CHECK(keel_task_scope_spawn(&scope, NULL, NULL) == -1);
    CHECK(scope.task_count == 0);
    CHECK(scope.tasks[0].fn == NULL);

    CHECK(keel_task_scope_spawn(&scope, noop_branch, NULL) == 0);
    CHECK(scope.task_count == 1);
    CHECK(keel_task_scope_spawn(&scope, NULL, NULL) == -1);
    CHECK(scope.task_count == 1);
    CHECK(scope.tasks[1].fn == NULL);
}

static void test_capacity_limit(void) {
    keel_task_scope_group_t scope;
    keel_task_scope_group_init(&scope, NULL, 0);

    for (size_t i = 0; i < KEEL_SCOPE_MAX_TASKS; ++i) {
        CHECK(keel_task_scope_spawn(&scope, noop_branch, NULL) == (int)i);
    }
    CHECK(scope.task_count == KEEL_SCOPE_MAX_TASKS);
    CHECK(keel_task_scope_spawn(&scope, noop_branch, NULL) == -1);
    CHECK(scope.task_count == KEEL_SCOPE_MAX_TASKS);
}

static void test_join_all_fail_fast_regression(void) {
    keel_task_scope_group_t scope;
    branch_spec_t b0 = {.status = 17, .value = 17, .respect_cancel = true};
    branch_spec_t b1 = {.status = 23, .value = 23, .respect_cancel = true};

    keel_task_scope_group_init(&scope, NULL, 0);
    CHECK(keel_task_scope_spawn(&scope, run_branch, &b0) == 0);
    CHECK(keel_task_scope_spawn(&scope, run_branch, &b1) == 1);

    int rc = keel_task_scope_join_all(&scope);
    CHECK(rc == 17);
    CHECK(scope.first_error == 17);
    CHECK(scope.error_count == 1);
    CHECK(scope.fail_fast_triggered);
    CHECK(b0.ran && !b0.saw_cancel);
    CHECK(b1.ran && b1.saw_cancel);
    CHECK(scope.tasks[0].finished && scope.tasks[0].status == 17);
    CHECK(scope.tasks[1].finished && scope.tasks[1].status == -1);
}

int main(void) {
    test_all_fail_first_error_and_sentinel_guard();
    test_cancel_then_business_error();
    test_fail_then_win();
    test_first_win_cancels_siblings();
    test_all_canceled();
    test_empty_scope();
    test_null_entry_rejected();
    test_capacity_limit();
    test_join_all_fail_fast_regression();
    return 0;
}
