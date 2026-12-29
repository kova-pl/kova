#include "rt_sched_internal.h"
#include <stdlib.h>

#define CHECK(x) do { if (!(x)) abort(); } while (0)

uintptr_t kova_sched_adapter(uint32_t, uintptr_t, size_t, uint32_t (*)(uint32_t, uint32_t));
void kova_sched_adapter_release(uintptr_t);

static uint32_t batch(void* ctx, const keel_sched_batch_view_t* view) {
    (void)view;
    return *(uint32_t*)ctx;
}

int main(void) {
    ready_sched_t sched = {.num_workers = 3};
    uint32_t table[] = {1, 2, 1};
    for (uint32_t kind = 1; kind <= 2; kind++) {
        uintptr_t temp = kova_sched_adapter(kind, (uintptr_t)table, 3, NULL);
        CHECK(temp);
        CHECK(kova_sched_policy_init(&sched, &(keel_sched_options_t){
            .policy = (const keel_sched_policy_t*)temp}));
        kova_sched_adapter_release(temp);
        table[1] = 1;
        if (kind == 1) {
            CHECK(kova_sched_policy_choose_victim(&sched, &(keel_sched_steal_view_t){
                .worker_count = 3, .thief = 0, .default_victim = 1}) == 2);
        } else {
            CHECK(kova_sched_policy_choose_target(&sched, &(keel_sched_submit_view_t){
                .worker_count = 3, .default_target = 1}) == 2);
        }
        table[1] = 2;
        kova_sched_policy_destroy(&sched);
    }
    uint32_t hint = UINT32_MAX;
    keel_sched_policy_t policy = {.abi_version = 1, .struct_size = sizeof(policy),
                                   .batch_limit = batch, .context = &hint};
    CHECK(kova_sched_policy_init(&sched, &(keel_sched_options_t){.policy = &policy}));
    keel_sched_batch_view_t view = {.worker_count = 3, .available = 6, .default_limit = 8};
    CHECK(kova_sched_policy_batch(&sched, &view) == 6);
    hint = 2;
    CHECK(kova_sched_policy_batch(&sched, &view) == 2);
    hint = 0;
    CHECK(kova_sched_policy_batch(&sched, &view) == 6);
    kova_sched_policy_destroy(&sched);
    return 0;
}
