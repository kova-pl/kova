#pragma once

#include <cstdint>

namespace keel::shim {

struct KirLinkTimings {
    int64_t kir_deserialize_us = 0;
    int64_t llvm_lower_us = 0;
    int64_t llvm_codegen_us = 0;
    int64_t lld_link_us = 0;
    int64_t cgu_total = 0;
    int64_t cgu_hits = 0;
    int64_t cgu_misses = 0;
    bool kir_materialization_skipped = false;
};

KirLinkTimings& last_link_timings();
bool take_kir_materialization_request();

}  // namespace keel::shim
