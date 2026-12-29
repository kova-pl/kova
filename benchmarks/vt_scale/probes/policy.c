// P1 isolates target and batch selection from task admission.
#include "rt_sched_internal.h"
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static uint32_t target(void *context, const keel_sched_submit_view_t *v) {
    ++*(uint64_t *)context;
    return v->default_target;
}

static uint32_t batch(void *context, const keel_sched_batch_view_t *v) {
    ++*(uint64_t *)context;
    return v->default_limit;
}

int main(void) {
    size_t n = strtoul(getenv("VT_N"), NULL, 10);
    uint32_t workers = strtoul(getenv("VT_WORKERS"), NULL, 10);
    const char *mode = getenv("VT_POLICY");
    bool custom = strcmp(mode, "default") != 0;
    bool batching = strcmp(mode, "batch") == 0;
    uint64_t calls = 0, sum = 0;
    keel_sched_policy_t policy = {
        .abi_version = KEEL_SCHED_POLICY_ABI_VERSION, .struct_size = sizeof(policy),
        .context = &calls, .choose_target = target, .batch_limit = batch
    };
    keel_sched_options_t options = {.policy = custom ? &policy : NULL};
    ready_sched_t sched = {.num_workers = workers};
    if (!kova_sched_policy_init(&sched, &options)) return 77;
    uint64_t start = keel_monotonic_now_ns();
    for (size_t i = 0; i < n; ++i) {
        keel_sched_submit_view_t view = {.worker_count = workers, .default_target = i % workers};
        uint32_t selected = kova_sched_policy_choose_target(&sched, &view);
        if (selected != view.default_target) return 2;
        if (batching) {
            keel_sched_batch_view_t b = {.worker_count = workers, .worker = selected,
                .available = 32, .default_limit = 16};
            if (kova_sched_policy_batch(&sched, &b) != 16) return 3;
        }
        sum += i + 1;
    }
    uint64_t elapsed = keel_monotonic_now_ns() - start;
    kova_sched_policy_destroy(&sched);
    uint64_t expected = custom ? n * (batching ? 2 : 1) : 0;
    if (calls != expected) {
        fprintf(stderr, "expected %" PRIu64 " policy callbacks, got %" PRIu64 "\n",
                expected, calls);
        return 4;
    }
    printf("result %" PRIu64 " %zu %" PRIu64 " %" PRIu64 "\n", elapsed, n, sum, calls);
    return 0;
}
