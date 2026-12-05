#pragma once
// Kovar Compiler Optimization Phase 2 (C2-02 / KOV-734):
// Signature-level `may_suspend` SCC coloring & `ContextSlot` schema contract,
// lifting `llvm_backend.cpp:9368` (`!stackless_enabled`) monolithic fallback
// and `llvm_backend.cpp:9073` (`ctx_get` / `WITH_CTX`) full-module body rescanning.

#include <algorithm>
#include <cstddef>
#include <cstdint>
#include <span>
#include <unordered_map>
#include <vector>

namespace keel::compile_v2 {

enum FnAsyncFlags : uint32_t {
    kAsyncNone = 0,
    kDirectSuspend = 1U << 0,
    kMaySuspend = 1U << 1,
    kUsesContext = 1U << 2,
};

struct alignas(8) FnAsyncCtxSummary32 {
    uint32_t fn_id;
    uint32_t flags;
    uint32_t cgu_shard;
    uint32_t ctx_slot_count;
    uint64_t body_hash64;
    uint64_t ctx_schema_hash64;
};
static_assert(sizeof(FnAsyncCtxSummary32) == 32, "FnAsyncCtxSummary32 must be 32 bytes");

struct ContextSlotUse {
    uint64_t slot_key_hash64;
    uint64_t slot_type_hash64;
    uint32_t fn_id;
};

struct ContextContractResult {
    bool ok = true;
    uint64_t conflicting_slot_key = 0;
    uint32_t first_fn_id = 0;
    uint32_t second_fn_id = 0;
};

// Iterative Tarjan SCC + topological fixed-point `kMaySuspend` propagation in O(V + E).
inline void propagate_may_suspend_scc(std::span<FnAsyncCtxSummary32> fns,
                                      const std::vector<std::vector<uint32_t>>& call_edges) {
    const size_t n = fns.size();
    if (n == 0) return;
    for (auto& f : fns) {
        if ((f.flags & kDirectSuspend) != 0U) {
            f.flags |= kMaySuspend;
        } else {
            f.flags &= ~kMaySuspend;
        }
    }

    std::vector<int32_t> index(n, -1);
    std::vector<int32_t> lowlink(n, -1);
    std::vector<uint8_t> on_stack(n, 0);
    std::vector<uint32_t> tarjan_stack;
    tarjan_stack.reserve(n);
    int32_t next_idx = 0;

    struct Frame {
        uint32_t u;
        size_t edge_idx;
    };
    std::vector<Frame> dfs;
    dfs.reserve(n);

    // Note: Tarjan yields SCCs in reverse topological order (callees before callers!).
    // Therefore propagating callee -> caller as each SCC pops computes the exact global fixed point in one pass!
    for (uint32_t root = 0; root < n; ++root) {
        if (index[root] != -1) continue;
        index[root] = lowlink[root] = next_idx++;
        on_stack[root] = 1;
        tarjan_stack.push_back(root);
        dfs.push_back({root, 0});

        while (!dfs.empty()) {
            auto& top = dfs.back();
            const uint32_t u = top.u;
            const auto& adj = call_edges[u];
            if (top.edge_idx < adj.size()) {
                const uint32_t v = adj[top.edge_idx++];
                if (index[v] == -1) {
                    index[v] = lowlink[v] = next_idx++;
                    on_stack[v] = 1;
                    tarjan_stack.push_back(v);
                    dfs.push_back({v, 0});
                } else if (on_stack[v]) {
                    lowlink[u] = std::min(lowlink[u], index[v]);
                }
            } else {
                dfs.pop_back();
                if (!dfs.empty()) {
                    const uint32_t parent = dfs.back().u;
                    lowlink[parent] = std::min(lowlink[parent], lowlink[u]);
                }
                if (lowlink[u] == index[u]) {
                    std::vector<uint32_t> scc;
                    bool any_suspend = false;
                    for (;;) {
                        const uint32_t w = tarjan_stack.back();
                        tarjan_stack.pop_back();
                        on_stack[w] = 0;
                        scc.push_back(w);
                        if ((fns[w].flags & kMaySuspend) != 0U) any_suspend = true;
                        for (uint32_t callee : call_edges[w]) {
                            if ((fns[callee].flags & kMaySuspend) != 0U) any_suspend = true;
                        }
                        if (w == u) break;
                    }
                    if (any_suspend) {
                        for (uint32_t w : scc) fns[w].flags |= kMaySuspend;
                    }
                }
            }
        }
    }
}

[[nodiscard]] inline ContextContractResult verify_context_slot_contracts(std::span<const ContextSlotUse> uses) {
    std::unordered_map<uint64_t, std::pair<uint64_t, uint32_t>> seen;
    seen.reserve(uses.size());
    for (const auto& u : uses) {
        auto [it, inserted] = seen.emplace(u.slot_key_hash64, std::make_pair(u.slot_type_hash64, u.fn_id));
        if (!inserted && it->second.first != u.slot_type_hash64) {
            return ContextContractResult{
                .ok = false,
                .conflicting_slot_key = u.slot_key_hash64,
                .first_fn_id = it->second.second,
                .second_fn_id = u.fn_id,
            };
        }
    }
    return ContextContractResult{.ok = true};
}

// Compute deterministic per-CGU cache keys incorporating body hashes + callee `kMaySuspend` ABI contracts.
[[nodiscard]] inline std::vector<uint64_t> compute_coro_cgu_keys(
    std::span<const FnAsyncCtxSummary32> fns,
    const std::vector<std::vector<uint32_t>>& call_edges,
    uint32_t shard_count) {
    std::vector<uint64_t> keys(shard_count, 0x9E3779B97F4A7C15ULL);
    auto mix = [](uint64_t h, uint64_t v) noexcept -> uint64_t {
        v ^= v >> 30;
        v *= 0xBF58476D1CE4E5B9ULL;
        return (h ^ v) * 0x94D049BB133111EBULL;
    };
    for (size_t i = 0; i < fns.size(); ++i) {
        const auto& f = fns[i];
        uint64_t h = keys[f.cgu_shard];
        h = mix(h, f.fn_id);
        h = mix(h, f.flags);
        h = mix(h, f.body_hash64);
        h = mix(h, f.ctx_schema_hash64);
        for (uint32_t callee : call_edges[i]) {
            const uint64_t callee_abi = (static_cast<uint64_t>(callee) << 8) |
                                        static_cast<uint64_t>(fns[callee].flags & kMaySuspend);
            h = mix(h, callee_abi);
        }
        keys[f.cgu_shard] = h;
    }
    return keys;
}


// Hardware-aware adaptive CGU shard count (avoids 16-way over-sharding overhead on 2-4 vCPU hosts).
[[nodiscard]] inline constexpr uint32_t adaptive_coro_shard_count(uint32_t defined_fns, uint32_t hw_threads) noexcept {
    if (defined_fns < 16U) return 1U;
    const uint32_t cap = std::clamp(hw_threads * 2U, 4U, 16U);
    return std::clamp(defined_fns / 16U, 2U, cap);
}

}  // namespace keel::compile_v2
