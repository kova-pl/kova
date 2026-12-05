#pragma once
// Kovar Compiler Optimization Phase 2 (C2-05 / KOV-737):
// Compiler Self-Optimization Contract: Hot/Cold Code Partitioning Attributes,
// 2 MiB Transparent HugePage `.text` Advice, and Train-vs-Holdout Leakage Verifier.

#include <algorithm>
#include <cstddef>
#include <cstdint>
#include <span>
#include <string>
#include <string_view>
#include <unordered_set>

#if defined(__linux__)
#include <sys/mman.h>
#include <unistd.h>
#endif

namespace keel::compile_v2 {

#if defined(__clang__) || defined(__GNUC__)
#define KEEL_COMPILER_HOT __attribute__((hot))
#define KEEL_COMPILER_COLD __attribute__((cold, noinline))
#define KEEL_LIKELY(x) __builtin_expect(!!(x), 1)
#define KEEL_UNLIKELY(x) __builtin_expect(!!(x), 0)
#else
#define KEEL_COMPILER_HOT
#define KEEL_COMPILER_COLD
#define KEEL_LIKELY(x) (x)
#define KEEL_UNLIKELY(x) (x)
#endif

// Advise Linux kernel THP to back hot compiler text region with 2 MiB huge pages to cut iTLB misses.
inline bool advise_hot_text_hugepages(const void* fn_anchor_addr, size_t region_bytes = 2U * 1024U * 1024U) noexcept {
#if defined(__linux__) && defined(MADV_HUGEPAGE)
    const uintptr_t page_sz = static_cast<uintptr_t>(::sysconf(_SC_PAGESIZE));
    if (page_sz == 0) return false;
    const uintptr_t aligned = reinterpret_cast<uintptr_t>(fn_anchor_addr) & ~(page_sz - 1U);
    // Advisory hint only; never fatal on kernels with THP disabled.
    return ::madvise(reinterpret_cast<void*>(aligned), region_bytes, MADV_HUGEPAGE) == 0;
#else
    (void)fn_anchor_addr;
    (void)region_bytes;
    return false;
#endif
}

// Enforce Corpus Registry 05 §4.3 anti-leakage rule: PGO train paths must have zero intersection with holdout paths.
[[nodiscard]] inline bool verify_pgo_split_disjoint(std::span<const std::string> train_paths,
                                                    std::span<const std::string> holdout_paths) {
    if (train_paths.empty() || holdout_paths.empty()) return false;
    std::unordered_set<std::string_view> train_set;
    train_set.reserve(train_paths.size());
    for (const auto& p : train_paths) train_set.insert(p);
    for (const auto& h : holdout_paths) {
        if (train_set.contains(h)) return false;
    }
    return true;
}

}  // namespace keel::compile_v2
