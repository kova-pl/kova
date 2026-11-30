#pragma once

#include <cstdint>
#include <algorithm>
#include <functional>
#include <sstream>
#include <string>
#include <string_view>
#include <unordered_set>
#include <vector>

namespace keel::driver::reduce {

struct ReduceModuleUnit {
    std::string module_path;
    bool is_entry_root = false;
    std::vector<std::string> imports{};
    std::vector<std::string> semantic_items{}; // Top-level functions, structs, impls, or KIR blocks
};

struct ReduceStats {
    size_t initial_modules = 0;
    size_t surviving_modules = 0;
    size_t initial_items = 0;
    size_t surviving_items = 0;
    size_t predicate_evaluations = 0;
    std::string flattened_reproducer;
};

using InterestingnessPredicate = std::function<bool(const std::vector<ReduceModuleUnit>&)>;

// Classic Zeller O(n log n) `ddmin` algorithm adapted for structure-valid Keel module & HIR/KIR chunks.
template <typename Elem, typename Pred>
[[nodiscard]] inline std::vector<Elem> run_ddmin_chunks(
    std::vector<Elem> current,
    Pred&& is_interesting,
    std::function<bool(const Elem&)> must_keep = {}) {
    if (current.size() <= 1) {
        return current;
    }
    size_t granularity = 2;
    while (current.size() >= 2) {
        const size_t n = current.size();
        granularity = std::min(granularity, n);
        const size_t chunk_sz = (n + granularity - 1) / granularity;
        bool reduced = false;

        for (size_t i = 0; i < granularity; ++i) {
            const size_t start = i * chunk_sz;
            if (start >= n) break;
            const size_t end = std::min(n, start + chunk_sz);

            bool touches_pinned = false;
            if (must_keep) {
                for (size_t k = start; k < end; ++k) {
                    if (must_keep(current[k])) {
                        touches_pinned = true;
                        break;
                    }
                }
            }
            if (touches_pinned) {
                continue;
            }

            std::vector<Elem> complement;
            complement.reserve(n - (end - start));
            complement.insert(complement.end(), current.begin(), current.begin() + static_cast<ptrdiff_t>(start));
            complement.insert(complement.end(), current.begin() + static_cast<ptrdiff_t>(end), current.end());

            if (!complement.empty() && is_interesting(complement)) {
                current = std::move(complement);
                granularity = std::max<size_t>(2, granularity - 1);
                reduced = true;
                break;
            }
        }

        if (!reduced) {
            if (granularity >= current.size()) {
                break;
            }
            granularity = std::min(current.size(), granularity * 2);
        }
    }
    return current;
}

// Stage A + Stage B (`keelc reduce`): prunes unreferenced modules via `ddmin`, shrinks semantic items
// while preserving modal blocks / `main` entry, and flattens surviving declarations into one reproducer.
[[nodiscard]] inline ReduceStats run_keelc_structured_reduce(
    const std::vector<ReduceModuleUnit>& workspace_units,
    const InterestingnessPredicate& repro_predicate) {
    ReduceStats stats{};
    stats.initial_modules = workspace_units.size();
    for (const auto& u : workspace_units) {
        stats.initial_items += u.semantic_items.size();
    }

    auto eval_pred = [&](const std::vector<ReduceModuleUnit>& cand) -> bool {
        ++stats.predicate_evaluations;
        return repro_predicate(cand);
    };

    // Stage A: Module-Graph Delta Pass (never drop `is_entry_root`).
    auto surviving_mods = run_ddmin_chunks<ReduceModuleUnit>(
        workspace_units,
        eval_pred,
        [](const ReduceModuleUnit& u) { return u.is_entry_root; });

    // Prune dangling `import` statements referencing removed modules.
    std::unordered_set<std::string> live_paths;
    for (const auto& m : surviving_mods) {
        live_paths.insert(m.module_path);
    }
    for (auto& m : surviving_mods) {
        m.imports.erase(
            std::remove_if(m.imports.begin(), m.imports.end(),
                           [&](const std::string& imp) { return !live_paths.count(imp); }),
            m.imports.end());
    }

    // Stage B: Per-module Semantic HIR/KIR Item Pass + body stubbing (`{ trap("reduced") }`).
    for (size_t idx = 0; idx < surviving_mods.size(); ++idx) {
        auto candidate_items = surviving_mods[idx].semantic_items;
        auto shrunk_items = run_ddmin_chunks<std::string>(
            candidate_items,
            [&](const std::vector<std::string>& items_try) {
                auto snapshot = surviving_mods;
                snapshot[idx].semantic_items = items_try;
                return eval_pred(snapshot);
            });
        surviving_mods[idx].semantic_items = std::move(shrunk_items);

        // Try replacing surviving non-minimal function bodies with `trap` stubs if failure persists.
        for (size_t item_i = 0; item_i < surviving_mods[idx].semantic_items.size(); ++item_i) {
            const std::string orig = surviving_mods[idx].semantic_items[item_i];
            const auto brace_pos = orig.find('{');
            if (orig.starts_with("fn ") && brace_pos != std::string::npos && orig.size() > brace_pos + 24) {
                const std::string stubbed = orig.substr(0, brace_pos) + "{ trap(\"reduced\") }";
                surviving_mods[idx].semantic_items[item_i] = stubbed;
                if (!eval_pred(surviving_mods)) {
                    surviving_mods[idx].semantic_items[item_i] = orig;
                }
            }
        }
    }

    stats.surviving_modules = surviving_mods.size();
    std::ostringstream flat;
    for (const auto& m : surviving_mods) {
        stats.surviving_items += m.semantic_items.size();
        flat << "// module: " << m.module_path << "\n";
        for (const auto& item : m.semantic_items) {
            flat << item << "\n";
        }
    }
    stats.flattened_reproducer = flat.str();
    return stats;
}

// Stage C: Builds hermetic `llvm-reduce-23` invocation for instruction-level CGU minimization.
[[nodiscard]] inline std::vector<std::string> build_llvm_reduce_23_args(
    std::string_view llvm_reduce_bin,
    std::string_view predicate_script,
    std::string_view input_cgu_bc,
    std::string_view output_reduced_ll) {
    return {
        std::string(llvm_reduce_bin),
        "--delta-passes=functions,basic-blocks,instructions,arguments,global-values,metadata",
        "--test=" + std::string(predicate_script),
        "-o=" + std::string(output_reduced_ll),
        std::string(input_cgu_bc)
    };
}

struct DebugLocalVarSnapshot {
    std::string name;
    std::string type_name;
    std::string formatted_summary;
    bool is_sensitive = false; // `@sensitive` / `SecretBytes`
};

struct FailureInspectionFrame {
    std::string function_symbol;
    std::string virtual_file_line;
    uint64_t arena_watermark_bytes = 0;
    uint64_t mut_island_live_objects = 0;
    std::vector<DebugLocalVarSnapshot> locals{};
};

// Validates LLDB MCP bridge commands: strictly read-only inspection, blocking write/shell escapes (RFC-0017 §6.4).
[[nodiscard]] inline bool is_allowed_readonly_lldb_mcp_command(std::string_view lldb_cmd) noexcept {
    while (!lldb_cmd.empty() && lldb_cmd.front() == ' ') {
        lldb_cmd.remove_prefix(1);
    }
    return lldb_cmd.starts_with("frame variable") ||
           lldb_cmd.starts_with("thread backtrace") ||
           lldb_cmd.starts_with("bt") ||
           lldb_cmd.starts_with("register read") ||
           lldb_cmd.starts_with("image lookup");
}

// Serializes `debug.inspect_failure` JSON while enforcing RFC-0006 `@sensitive` / `SecretBytes` redaction.
[[nodiscard]] inline std::string render_sanitized_failure_inspection_json(
    std::string_view test_target,
    const FailureInspectionFrame& frame) {
    auto esc = [](std::string_view s) {
        std::string out;
        out.reserve(s.size());
        for (const char ch : s) {
            if (ch == '"') out += "\\\"";
            else if (ch == '\\') out += "\\\\";
            else if (ch == '\n') out += "\\n";
            else out += ch;
        }
        return out;
    };

    std::ostringstream oss;
    oss << "{\"target\":\"" << esc(test_target) << "\","
        << "\"function\":\"" << esc(frame.function_symbol) << "\","
        << "\"location\":\"" << esc(frame.virtual_file_line) << "\","
        << "\"arena_watermark_bytes\":" << frame.arena_watermark_bytes << ","
        << "\"mut_island_live_objects\":" << frame.mut_island_live_objects << ","
        << "\"locals\":[";
    for (size_t i = 0; i < frame.locals.size(); ++i) {
        if (i > 0) oss << ',';
        const auto& v = frame.locals[i];
        const bool redact = v.is_sensitive || v.type_name == "SecretBytes" ||
                            v.type_name.find("@sensitive") != std::string::npos;
        oss << "{\"name\":\"" << esc(v.name) << "\","
            << "\"type\":\"" << esc(v.type_name) << "\","
            << "\"value\":\"" << (redact ? "<redacted:@sensitive>" : esc(v.formatted_summary)) << "\"}";
    }
    oss << "]}";
    return oss.str();
}

} // namespace keel::driver::reduce
