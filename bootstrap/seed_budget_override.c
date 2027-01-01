/* Strong cold-seed-only override linked exclusively into the materialized
 * stage1-bin/kova executable from frozen LLVM bitcode (NEVER into
 * self-hosted-bin/kova, obsd-bin/kova-obsd, or user programs).
 *
 * The frozen v0.5.0 stage1_seed.bc contains legacy recursive type-walker
 * arena leaks that exceed the 512 MiB REGION_BUDGET_PASS cap when lowering
 * 0.5.2. Returning INT64_MAX here lets stage1-bin/kova complete bootstrap
 * while self-hosted-bin/kova and all user binaries enforce the exact budget
 * via the default implementation in runtime/native/rt_mem_storage.c. */
#include <stdint.h>

int64_t kova_seed_bootstrap_arena_budget_override(int64_t budget) {
    (void)budget;
    return INT64_MAX;
}
