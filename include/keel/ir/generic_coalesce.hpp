#pragma once

#include <cstdint>
#include <algorithm>
#include <condition_variable>
#include <map>
#include <mutex>
#include <optional>
#include <set>
#include <sstream>
#include <string>
#include <string_view>
#include <unordered_map>
#include <vector>

#include "keel/build/registry.hpp"

namespace keel::ir::coalesce {

enum class AbiRegClass : uint8_t {
    Void = 0,
    IntScalar = 1,
    FloatScalar = 2,
    OpaquePtrReadOnly = 3,
    OpaquePtrExclMut = 4,
    OpaquePtrRaw = 5,
    AggregateDirect = 6,
    MemoryIndirect = 7
};

// Encodes exact ABI layout, field offsets, padding, and niche bitmasks (RFC-0015 §6.1 & §9.1)
// so `Option[NonNullPtr]` vs `Option[RawUsize]` or structs with distinct padding never mis-coalesce.
struct AbiTypeLayoutDesc {
    uint32_t byte_size = 0;
    uint32_t byte_align = 1;
    AbiRegClass reg_class = AbiRegClass::Void;
    uint64_t niche_valid_mask = ~uint64_t{0};
    bool has_niche_zero = false;
    std::vector<uint32_t> field_byte_offsets{};

    [[nodiscard]] std::string canonical_encoding() const {
        std::ostringstream oss;
        oss << byte_size << ':' << byte_align << ':' << static_cast<unsigned>(reg_class)
            << ':' << std::hex << niche_valid_mask << std::dec
            << ':' << (has_niche_zero ? '1' : '0') << '[';
        for (size_t i = 0; i < field_byte_offsets.size(); ++i) {
            if (i > 0) oss << ',';
            oss << field_byte_offsets[i];
        }
        oss << ']';
        return oss.str();
    }
};

struct GenericKirFunctionInput {
    std::string symbol;
    bool is_generic_instantiation = false;
    bool address_taken = false;
    uint32_t effect_mask = 0;
    uint32_t kir_instruction_count = 1;
    AbiTypeLayoutDesc return_layout{};
    std::vector<AbiTypeLayoutDesc> param_layouts{};
    // De Bruijn-normalized KIR instruction skeleton (`%0`, `%1`, opcodes, branch targets).
    std::string normalized_body_ops{};
    // Compile-time surface reflection constants (e.g. `std.meta.type_name[T]()`), isolating reflection fns.
    std::vector<std::string> surface_type_constants{};
    // Ordered list of direct callee symbols referenced inside `normalized_body_ops`.
    std::vector<std::string> direct_callees{};
};

enum class CoalesceActionKind : uint8_t {
    KeepStandalone = 0,       // Non-generic user function or unique singleton
    EmitRepresentative = 1,   // Canonical body emitted once (`__keel_coalesced_<hash>` or primary symbol)
    RewriteDirectToRep = 2,   // `!address_taken` duplicate: omit body, rewrite direct calls to representative
    EmitMustTailThunk = 3     // `address_taken` duplicate: emit 1-inst `musttail` thunk to preserve ptr identity
};

struct CoalesceDecision {
    std::string original_symbol;
    std::string target_representative;
    std::string fingerprint_blake3_128;
    CoalesceActionKind action = CoalesceActionKind::KeepStandalone;
    bool mark_unnamed_addr = false;
};

struct MergedSymbolRangeEntry {
    uint64_t start_pc = 0;
    uint64_t end_pc = 0;
    std::string primary_symbol;
    std::vector<std::string> merged_aliases{};
};

struct CguSlicePlan {
    uint32_t cgu_index = 0;
    uint32_t total_instructions = 0;
    std::string cgu_cas_key_blake3;
    std::string llvm_cas_action_slot{}; // Reserved slot for LLVM 24+ LLVMCAS action cache alignment
    std::vector<std::string> ordered_symbols{};
};

inline std::string blake3_128_hex(std::string_view payload) {
    return build::blake3_hex(payload).substr(0, 32);
}

inline std::string compute_level1_layout_hash(const GenericKirFunctionInput& fn) {
    std::string buf = "L1|eff=" + std::to_string(fn.effect_mask) + "|ret=" + fn.return_layout.canonical_encoding();
    for (const auto& p : fn.param_layouts) {
        buf += "|p=" + p.canonical_encoding();
    }
    return blake3_128_hex(buf);
}

// Deterministic Tarjan SCC + two-tier canonical fingerprint coalescer (RFC-0015 §6.1).
[[nodiscard]] inline std::vector<CoalesceDecision> run_generic_equivalence_coalescer(
    const std::vector<GenericKirFunctionInput>& inputs) {
    const size_t n = inputs.size();
    std::unordered_map<std::string, size_t> sym_to_idx;
    sym_to_idx.reserve(n);
    for (size_t i = 0; i < n; ++i) {
        sym_to_idx.emplace(inputs[i].symbol, i);
    }

    // Tarjan's strongly connected components algorithm (deterministic input order).
    std::vector<int> index_of(n, -1);
    std::vector<int> lowlink(n, -1);
    std::vector<bool> on_stack(n, false);
    std::vector<size_t> st;
    std::vector<std::vector<size_t>> sccs; // Topological reverse order (callees before callers!)
    int next_index = 0;

    auto strongconnect = [&](auto& self, size_t v) -> void {
        index_of[v] = lowlink[v] = next_index++;
        st.push_back(v);
        on_stack[v] = true;

        for (const auto& callee : inputs[v].direct_callees) {
            const auto it = sym_to_idx.find(callee);
            if (it == sym_to_idx.end()) continue;
            const size_t w = it->second;
            if (index_of[w] == -1) {
                self(self, w);
                lowlink[v] = std::min(lowlink[v], lowlink[w]);
            } else if (on_stack[w]) {
                lowlink[v] = std::min(lowlink[v], index_of[w]);
            }
        }

        if (lowlink[v] == index_of[v]) {
            std::vector<size_t> comp;
            while (true) {
                const size_t w = st.back();
                st.pop_back();
                on_stack[w] = false;
                comp.push_back(w);
                if (w == v) break;
            }
            std::sort(comp.begin(), comp.end(), [&](size_t a, size_t b) {
                return inputs[a].symbol < inputs[b].symbol;
            });
            sccs.push_back(std::move(comp));
        }
    };

    for (size_t i = 0; i < n; ++i) {
        if (index_of[i] == -1) {
            strongconnect(strongconnect, i);
        }
    }

    std::vector<std::string> full_fp(n);
    for (size_t i = 0; i < n; ++i) {
        full_fp[i] = compute_level1_layout_hash(inputs[i]);
    }

    // Compute Level-2 body + SCC fixed-point hashes bottom-up along reverse topological SCC order.
    for (const auto& comp : sccs) {
        std::unordered_set<size_t> in_scc(comp.begin(), comp.end());
        // Fixed-point refinement for mutually recursive generic SCCs (converges in <= |comp| + 1 rounds).
        const size_t rounds = comp.size() > 1 ? (comp.size() + 1) : 1;
        for (size_t iter = 0; iter < rounds; ++iter) {
            std::vector<std::string> next_fp;
            next_fp.reserve(comp.size());
            for (const size_t idx : comp) {
                const auto& fn = inputs[idx];
                if (!fn.is_generic_instantiation) {
                    // Hand-written user functions incorporate their own symbol so they stay distinct in GEC.
                    next_fp.push_back(blake3_128_hex("USER|" + fn.symbol + "|" + full_fp[idx]));
                    continue;
                }
                std::string material = "GEC|" + compute_level1_layout_hash(fn) + "|body=" + fn.normalized_body_ops;
                for (const auto& c : fn.surface_type_constants) {
                    material += "|refl=" + std::to_string(c.size()) + ":" + c;
                }
                for (const auto& callee : fn.direct_callees) {
                    const auto it = sym_to_idx.find(callee);
                    if (it == sym_to_idx.end()) {
                        material += "|ext=" + callee;
                    } else if (in_scc.count(it->second)) {
                        material += "|scc_peer=" + full_fp[it->second];
                    } else {
                        material += "|rep=" + full_fp[it->second];
                    }
                }
                next_fp.push_back(blake3_128_hex(material));
            }
            for (size_t k = 0; k < comp.size(); ++k) {
                full_fp[comp[k]] = std::move(next_fp[k]);
            }
        }
    }

    // Group generic instantiations by canonical fingerprint.
    std::map<std::string, std::vector<size_t>> groups;
    for (size_t i = 0; i < n; ++i) {
        if (inputs[i].is_generic_instantiation) {
            groups[full_fp[i]].push_back(i);
        }
    }

    std::vector<CoalesceDecision> decisions(n);
    for (size_t i = 0; i < n; ++i) {
        decisions[i].original_symbol = inputs[i].symbol;
        decisions[i].target_representative = inputs[i].symbol;
        decisions[i].fingerprint_blake3_128 = full_fp[i];
        decisions[i].action = CoalesceActionKind::KeepStandalone;
        decisions[i].mark_unnamed_addr = !inputs[i].address_taken;
    }

    for (auto& [fp, members] : groups) {
        if (members.size() <= 1) {
            continue;
        }
        std::sort(members.begin(), members.end(), [&](size_t a, size_t b) {
            return inputs[a].symbol < inputs[b].symbol;
        });
        const std::string coalesced_rep = "__keel_coalesced_" + fp.substr(0, 16);
        const size_t primary_idx = members.front();
        decisions[primary_idx].target_representative = coalesced_rep;
        decisions[primary_idx].action = CoalesceActionKind::EmitRepresentative;
        decisions[primary_idx].mark_unnamed_addr = true;

        for (size_t m = 1; m < members.size(); ++m) {
            const size_t idx = members[m];
            decisions[idx].target_representative = coalesced_rep;
            decisions[idx].action = inputs[idx].address_taken
                ? CoalesceActionKind::EmitMustTailThunk
                : CoalesceActionKind::RewriteDirectToRep;
            decisions[idx].mark_unnamed_addr = !inputs[idx].address_taken;
        }
        // If the primary instance itself had its address taken, keep a musttail thunk on its public symbol too
        // while still emitting `__keel_coalesced_<hash>` as the shared implementation body.
        if (inputs[primary_idx].address_taken) {
            decisions[primary_idx].mark_unnamed_addr = false;
        }
    }
    return decisions;
}

// Disambiguates a merged PC range in Crash Packet v2 / `ObsManifest` using the caller's static call edges.
[[nodiscard]] inline std::string disambiguate_merged_symbol(
    uint64_t crash_pc,
    std::string_view caller_symbol,
    const std::vector<MergedSymbolRangeEntry>& ranges,
    const std::unordered_map<std::string, std::vector<std::string>>& static_call_edges) {
    for (const auto& r : ranges) {
        if (crash_pc >= r.start_pc && crash_pc < r.end_pc) {
            const auto edge_it = static_call_edges.find(std::string(caller_symbol));
            if (edge_it != static_call_edges.end()) {
                for (const auto& callee : edge_it->second) {
                    if (callee == r.primary_symbol) {
                        return r.primary_symbol;
                    }
                    if (std::find(r.merged_aliases.begin(), r.merged_aliases.end(), callee) !=
                        r.merged_aliases.end()) {
                        return callee;
                    }
                }
            }
            return r.primary_symbol;
        }
    }
    return {};
}

// Deterministic call-affinity CGU partitioner (RFC-0015 §6.3.1): identical output across `--jobs=1..16`.
[[nodiscard]] inline std::vector<CguSlicePlan> partition_module_cgus(
    const std::vector<GenericKirFunctionInput>& deduplicated_fns,
    std::string_view target_abi_fp,
    int opt_level,
    uint32_t split_instruction_threshold = 4000,
    uint32_t max_cgus = 16) {
    uint64_t total_insts = 0;
    for (const auto& fn : deduplicated_fns) {
        total_insts += fn.kir_instruction_count;
    }

    std::vector<size_t> sorted_indices(deduplicated_fns.size());
    for (size_t i = 0; i < sorted_indices.size(); ++i) sorted_indices[i] = i;
    std::sort(sorted_indices.begin(), sorted_indices.end(), [&](size_t a, size_t b) {
        return deduplicated_fns[a].symbol < deduplicated_fns[b].symbol;
    });

    uint32_t num_cgus = 1;
    if (total_insts >= split_instruction_threshold && deduplicated_fns.size() >= 2) {
        const uint64_t desired = (total_insts + split_instruction_threshold - 1) / split_instruction_threshold;
        num_cgus = static_cast<uint32_t>(std::clamp<uint64_t>(
            std::max<uint64_t>(2, desired), 2, std::min<uint64_t>(max_cgus, deduplicated_fns.size())));
    }

    std::vector<CguSlicePlan> plans(num_cgus);
    for (uint32_t c = 0; c < num_cgus; ++c) {
        plans[c].cgu_index = c;
    }

    std::unordered_map<std::string, uint32_t> assigned_cgu;
    const uint64_t target_per_cgu = (total_insts + num_cgus - 1) / num_cgus;

    for (const size_t idx : sorted_indices) {
        const auto& fn = deduplicated_fns[idx];
        std::optional<uint32_t> preferred;
        // Prefer co-locating with an already-assigned direct callee that still has instruction budget.
        for (const auto& callee : fn.direct_callees) {
            const auto it = assigned_cgu.find(callee);
            if (it != assigned_cgu.end() &&
                plans[it->second].total_instructions + fn.kir_instruction_count <= target_per_cgu * 5 / 4) {
                preferred = it->second;
                break;
            }
        }
        uint32_t chosen = 0;
        if (preferred.has_value()) {
            chosen = *preferred;
        } else {
            // Deterministic min-load bin selection (ties broken by lowest cgu_index).
            for (uint32_t c = 1; c < num_cgus; ++c) {
                if (plans[c].total_instructions < plans[chosen].total_instructions) {
                    chosen = c;
                }
            }
        }
        plans[chosen].ordered_symbols.push_back(fn.symbol);
        plans[chosen].total_instructions += fn.kir_instruction_count;
        assigned_cgu.emplace(fn.symbol, chosen);
    }

    // Remove any empty trailing CGUs and compute content-addressed BLAKE3 CAS keys.
    plans.erase(
        std::remove_if(plans.begin(), plans.end(),
                       [](const CguSlicePlan& p) { return p.ordered_symbols.empty(); }),
        plans.end());
    for (size_t i = 0; i < plans.size(); ++i) {
        plans[i].cgu_index = static_cast<uint32_t>(i);
        std::string key = "CGU|abi=" + std::string(target_abi_fp) + "|opt=" + std::to_string(opt_level);
        for (const auto& sym : plans[i].ordered_symbols) {
            key += "|sym=" + sym;
        }
        plans[i].cgu_cas_key_blake3 = build::blake3_hex(key);
        plans[i].llvm_cas_action_slot = "llvmcas-v1:" + plans[i].cgu_cas_key_blake3.substr(0, 32);
    }
    return plans;
}

// Memory-aware concurrency limiter (`RSS Budget Semaphore`, RFC-0015 §11.4).
class RssBudgetSemaphore {
public:
    RssBudgetSemaphore(uint64_t total_rss_budget_bytes, uint64_t per_worker_estimate_bytes, uint32_t requested_jobs)
        : max_permits_(compute_permits(total_rss_budget_bytes, per_worker_estimate_bytes, requested_jobs)),
          available_(max_permits_) {}

    void acquire() {
        std::unique_lock<std::mutex> lk(mu_);
        cv_.wait(lk, [&] { return available_ > 0; });
        --available_;
    }

    void release() {
        {
            std::lock_guard<std::mutex> lk(mu_);
            ++available_;
        }
        cv_.notify_one();
    }

    [[nodiscard]] uint32_t max_permits() const noexcept { return max_permits_; }

private:
    static uint32_t compute_permits(uint64_t budget, uint64_t per_worker, uint32_t jobs) noexcept {
        if (jobs <= 1 || per_worker == 0 || budget <= per_worker) {
            return 1;
        }
        const uint64_t by_mem = budget / per_worker;
        return static_cast<uint32_t>(std::max<uint64_t>(1, std::min<uint64_t>(jobs, by_mem)));
    }

    uint32_t max_permits_;
    uint32_t available_;
    std::mutex mu_;
    std::condition_variable cv_;
};

} // namespace keel::ir::coalesce
