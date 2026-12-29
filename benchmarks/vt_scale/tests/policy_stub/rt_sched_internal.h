// Simulate a provider that accepts a policy but silently bypasses its callbacks.
#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>

#define KEEL_SCHED_POLICY_ABI_VERSION 1
typedef struct { uint32_t worker_count, default_target; } keel_sched_submit_view_t;
typedef struct { uint32_t worker_count, worker, available, default_limit; } keel_sched_batch_view_t;
typedef struct {
    uint32_t abi_version;
    size_t struct_size;
    void *context;
    uint32_t (*choose_target)(void *, const keel_sched_submit_view_t *);
    uint32_t (*batch_limit)(void *, const keel_sched_batch_view_t *);
} keel_sched_policy_t;
typedef struct { keel_sched_policy_t *policy; } keel_sched_options_t;
typedef struct { uint32_t num_workers; } ready_sched_t;

static bool kova_sched_policy_init(ready_sched_t *sched, const keel_sched_options_t *options) {
    return sched->num_workers && options->policy && !getenv("VT_TEST_UNSUPPORTED");
}

#define kova_sched_policy_choose_target(sched, view) ((view)->default_target)
#define kova_sched_policy_batch(sched, view) ((view)->default_limit)
#define kova_sched_policy_destroy(sched) ((void)0)

static uint64_t keel_monotonic_now_ns(void) {
    static uint64_t tick;
    return ++tick;
}
