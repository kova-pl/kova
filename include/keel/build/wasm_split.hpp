#pragma once

#include "keel/build/global_cache.hpp"
#include "keel/build/wasm_chunks.hpp"
#include "keel/frontend/formatter.hpp"
#include "keel/frontend/lexer.hpp"
#include "keel/frontend/parser.hpp"
#include "keel/sema/json.hpp"

#include <charconv>
#include <cmath>
#include <filesystem>
#include <fstream>
#include <functional>
#include <iterator>
#include <optional>
#include <random>
#include <sstream>
#include <tuple>
#include <type_traits>

namespace keel::build {

struct WasmTraceCall {
    uint32_t callee_fn_id = 0;
    bool suspendable_boundary = false;  // Compiler-proven separation of activations.
    uint32_t line = 0;                 // Call site, or zero to use the caller's declaration.

    static constexpr auto fields = std::tuple{
        std::pair{"callee_fn_id", &WasmTraceCall::callee_fn_id},
        std::pair{"suspendable_boundary", &WasmTraceCall::suspendable_boundary},
        std::pair{"line", &WasmTraceCall::line},
    };
};

struct WasmTraceFunction {
    uint32_t fn_id = 0;
    std::string name, package, file;
    uint32_t line = 0;
    uint64_t raw_bytes = 0;
    bool no_suspend = false;
    std::vector<WasmTraceCall> calls;
    bool is_pub = false;
    WasmLayer layer = WasmLayer::L1;

    static constexpr auto fields = std::tuple{
        std::pair{"fn_id", &WasmTraceFunction::fn_id}, std::pair{"name", &WasmTraceFunction::name},
        std::pair{"package", &WasmTraceFunction::package}, std::pair{"file", &WasmTraceFunction::file},
        std::pair{"line", &WasmTraceFunction::line}, std::pair{"raw_bytes", &WasmTraceFunction::raw_bytes},
        std::pair{"no_suspend", &WasmTraceFunction::no_suspend}, std::pair{"calls", &WasmTraceFunction::calls},
        std::pair{"is_no_suspend", &WasmTraceFunction::no_suspend},
        std::pair{"static_callees", &WasmTraceFunction::calls},
        std::pair{"is_pub", &WasmTraceFunction::is_pub}, std::pair{"layer", &WasmTraceFunction::layer},
    };
};

struct WasmTracePackage {
    std::string name;
    WasmLayer layer = WasmLayer::L1;
    uint64_t raw_bytes = 0;  // Complete, uninstrumented layered artifact.
    std::optional<uint64_t> gzip_bytes = std::nullopt;

    static constexpr auto fields = std::tuple{
        std::pair{"name", &WasmTracePackage::name}, std::pair{"layer", &WasmTracePackage::layer},
        std::pair{"raw_bytes", &WasmTracePackage::raw_bytes},
        std::pair{"gzip_bytes", &WasmTracePackage::gzip_bytes},
    };
};

struct WasmTraceImport {
    std::string file;  // Empty for generated or external imports.
    std::string source_package, target_package;
    bool is_lazy = false;

    static constexpr auto fields = std::tuple{
        std::pair{"file", &WasmTraceImport::file}, std::pair{"source_package", &WasmTraceImport::source_package},
        std::pair{"target_package", &WasmTraceImport::target_package}, std::pair{"is_lazy", &WasmTraceImport::is_lazy},
    };
};

struct WasmTraceSymbols {
    static constexpr std::string_view schema = "keel.wasm-trace-symbols.v1";
    std::string build_id, entry;
    uint64_t monolithic_app_bytes = 0, eager_std_bytes = 0;
    std::vector<WasmTracePackage> packages;
    std::vector<WasmTraceFunction> functions;
    std::vector<WasmTraceImport> imports;
    std::map<std::string, std::string> source_hashes;  // Project-relative path -> BLAKE3 of exact source bytes.
    std::string target;
    std::optional<uint64_t> monolithic_wasm_gzip_bytes, layered_loader_gzip_bytes;

    static constexpr auto fields = std::tuple{
        std::pair{"build_id", &WasmTraceSymbols::build_id}, std::pair{"entry", &WasmTraceSymbols::entry},
        std::pair{"monolithic_app_bytes", &WasmTraceSymbols::monolithic_app_bytes},
        std::pair{"eager_std_bytes", &WasmTraceSymbols::eager_std_bytes},
        std::pair{"packages", &WasmTraceSymbols::packages}, std::pair{"functions", &WasmTraceSymbols::functions},
        std::pair{"imports", &WasmTraceSymbols::imports}, std::pair{"source_hashes", &WasmTraceSymbols::source_hashes},
        std::pair{"target", &WasmTraceSymbols::target},
        std::pair{"monolithic_wasm_gzip_bytes", &WasmTraceSymbols::monolithic_wasm_gzip_bytes},
        std::pair{"layered_loader_gzip_bytes", &WasmTraceSymbols::layered_loader_gzip_bytes},
    };

    [[nodiscard]] std::string json() const;
    [[nodiscard]] static WasmTraceSymbols parse(std::string_view json);
    [[nodiscard]] std::string fingerprint(std::string_view artifact_fingerprint) const;
};

inline constexpr uint32_t wasm_trace_no_caller = UINT32_MAX;

struct WasmTracePhase {
    std::string name;
    double start_ms = 0, end_ms = 0;

    static constexpr auto fields = std::tuple{
        std::pair{"name", &WasmTracePhase::name}, std::pair{"start_ms", &WasmTracePhase::start_ms},
        std::pair{"end_ms", &WasmTracePhase::end_ms},
    };
};

struct WasmTraceHit {
    uint32_t fn_id = 0;
    uint64_t first_call_order = 0;
    double first_call_ms = 0;
    std::string phase;
    uint32_t caller_fn_id = wasm_trace_no_caller;
    uint64_t hit_count = 0;
    std::optional<uint32_t> phase_index = std::nullopt;

    static constexpr auto fields = std::tuple{
        std::pair{"fn_id", &WasmTraceHit::fn_id}, std::pair{"first_call_order", &WasmTraceHit::first_call_order},
        std::pair{"first_call_ms", &WasmTraceHit::first_call_ms}, std::pair{"phase", &WasmTraceHit::phase},
        std::pair{"caller_fn_id", &WasmTraceHit::caller_fn_id}, std::pair{"hit_count", &WasmTraceHit::hit_count},
        std::pair{"phase_index", &WasmTraceHit::phase_index},
    };
};

struct WasmRuntimeTrace {
    static constexpr std::string_view schema = "keel.wasm-trace.v1";
    std::string build_id;
    std::vector<WasmTracePhase> phases;
    std::vector<WasmTraceHit> hits;
    uint64_t total_unique_functions = 0;

    static constexpr auto fields = std::tuple{
        std::pair{"build_id", &WasmRuntimeTrace::build_id}, std::pair{"phases", &WasmRuntimeTrace::phases},
        std::pair{"hits", &WasmRuntimeTrace::hits},
        std::pair{"total_unique_functions", &WasmRuntimeTrace::total_unique_functions},
    };

    [[nodiscard]] std::string json() const;
    [[nodiscard]] static WasmRuntimeTrace parse(std::string_view json);
};

struct WasmImportRewrite {
    std::string file, target_package;
    bool make_lazy = true;

    static constexpr auto fields = std::tuple{
        std::pair{"file", &WasmImportRewrite::file}, std::pair{"target_package", &WasmImportRewrite::target_package},
        std::pair{"make_lazy", &WasmImportRewrite::make_lazy},
    };
};

struct WasmSplitPlan {
    static constexpr std::string_view schema = "keel.wasm-split-plan.v1";
    std::string build_id, entry;
    std::vector<std::string> lazy_packages, eager_packages;
    std::map<std::string, std::vector<std::string>> package_groups, prefetch_hints;
    std::vector<WasmImportRewrite> rewrite_imports;
    std::string rationale;

    static constexpr auto fields = std::tuple{
        std::pair{"build_id", &WasmSplitPlan::build_id}, std::pair{"entry", &WasmSplitPlan::entry},
        std::pair{"lazy_packages", &WasmSplitPlan::lazy_packages}, std::pair{"eager_packages", &WasmSplitPlan::eager_packages},
        std::pair{"package_groups", &WasmSplitPlan::package_groups}, std::pair{"prefetch_hints", &WasmSplitPlan::prefetch_hints},
        std::pair{"rewrite_imports", &WasmSplitPlan::rewrite_imports}, std::pair{"rationale", &WasmSplitPlan::rationale},
    };

    [[nodiscard]] std::string json() const;
    [[nodiscard]] static WasmSplitPlan parse(std::string_view json);
};

struct WasmSplitError {
    std::string code, package, file;
    uint32_t line = 0;
    std::string message, hint;

    static constexpr auto fields = std::tuple{
        std::pair{"code", &WasmSplitError::code}, std::pair{"package", &WasmSplitError::package},
        std::pair{"file", &WasmSplitError::file}, std::pair{"line", &WasmSplitError::line},
        std::pair{"message", &WasmSplitError::message}, std::pair{"hint", &WasmSplitError::hint},
    };
};

struct WasmSplitSavings {
    uint64_t estimated_monolith_wasm_gzip_bytes = 0;
    uint64_t estimated_layered_overhead_gzip_bytes = 0;
    uint64_t estimated_cold_deferred_bytes = 0;  // In gzip transfer bytes, like overhead and delta.
    int64_t estimated_first_load_delta_bytes = 0;  // After minus before.
    bool net_savings_positive = false;
    std::string recommendation = "keep_monolith", recommendation_reason;
    std::vector<std::string> warnings;

    static constexpr auto fields = std::tuple{
        std::pair{"estimated_monolith_wasm_gzip_bytes", &WasmSplitSavings::estimated_monolith_wasm_gzip_bytes},
        std::pair{"estimated_layered_overhead_gzip_bytes", &WasmSplitSavings::estimated_layered_overhead_gzip_bytes},
        std::pair{"estimated_cold_deferred_bytes", &WasmSplitSavings::estimated_cold_deferred_bytes},
        std::pair{"estimated_first_load_delta_bytes", &WasmSplitSavings::estimated_first_load_delta_bytes},
        std::pair{"net_savings_positive", &WasmSplitSavings::net_savings_positive},
        std::pair{"recommendation", &WasmSplitSavings::recommendation},
        std::pair{"recommendation_reason", &WasmSplitSavings::recommendation_reason},
        std::pair{"warnings", &WasmSplitSavings::warnings},
    };
};

struct WasmSplitValidation : WasmSplitSavings {
    bool ok = false;
    std::vector<WasmSplitError> errors;
    uint64_t before_first_load_bytes = 0, after_first_load_bytes = 0;
    int64_t saved_bytes = 0;
    double saved_pct = 0;

    static constexpr auto fields = std::tuple{
        std::pair{"ok", &WasmSplitValidation::ok}, std::pair{"errors", &WasmSplitValidation::errors},
        std::pair{"before_first_load_bytes", &WasmSplitValidation::before_first_load_bytes},
        std::pair{"after_first_load_bytes", &WasmSplitValidation::after_first_load_bytes},
        std::pair{"saved_bytes", &WasmSplitValidation::saved_bytes}, std::pair{"saved_pct", &WasmSplitValidation::saved_pct},
    };
    static constexpr auto optional_fields = WasmSplitSavings::fields;

    [[nodiscard]] std::string json() const;
    [[nodiscard]] static WasmSplitValidation parse(std::string_view json);
};

struct WasmPlanEdit {
    std::string file;
    uint32_t line = 0;
    std::string package, before, after;
    bool applied = false;
    std::string blocked_reason;

    static constexpr auto fields = std::tuple{
        std::pair{"file", &WasmPlanEdit::file}, std::pair{"line", &WasmPlanEdit::line},
        std::pair{"package", &WasmPlanEdit::package}, std::pair{"before", &WasmPlanEdit::before},
        std::pair{"after", &WasmPlanEdit::after}, std::pair{"applied", &WasmPlanEdit::applied},
        std::pair{"blocked_reason", &WasmPlanEdit::blocked_reason},
    };
};

struct WasmApplyPlanResult : WasmSplitSavings {
    bool ok = false, dry_run = false;
    std::vector<WasmPlanEdit> edits;

    static constexpr auto fields = std::tuple{
        std::pair{"ok", &WasmApplyPlanResult::ok}, std::pair{"dry_run", &WasmApplyPlanResult::dry_run},
        std::pair{"edits", &WasmApplyPlanResult::edits},
    };
    static constexpr auto optional_fields = WasmSplitSavings::fields;

    [[nodiscard]] std::string json() const;
    [[nodiscard]] static WasmApplyPlanResult parse(std::string_view json);
};

struct WasmProfileSize {
    uint64_t raw_bytes = 0;
    double pct = 0;

    static constexpr auto fields = std::tuple{
        std::pair{"raw_bytes", &WasmProfileSize::raw_bytes}, std::pair{"pct", &WasmProfileSize::pct},
    };
};

struct WasmProfileFunction {
    std::string classification;
    WasmTraceFunction symbol;
    WasmTraceHit first_touch;
    double pct = 0;

    static constexpr auto fields = std::tuple{
        std::pair{"classification", &WasmProfileFunction::classification}, std::pair{"symbol", &WasmProfileFunction::symbol},
        std::pair{"first_touch", &WasmProfileFunction::first_touch}, std::pair{"pct", &WasmProfileFunction::pct},
    };
};

struct WasmProfilePackage {
    WasmTracePackage symbol;
    std::string classification, phase;
    double pct = 0;
    bool immutable_static = false, deferred_dependency = false;

    static constexpr auto fields = std::tuple{
        std::pair{"symbol", &WasmProfilePackage::symbol}, std::pair{"classification", &WasmProfilePackage::classification},
        std::pair{"phase", &WasmProfilePackage::phase}, std::pair{"pct", &WasmProfilePackage::pct},
        std::pair{"immutable_static", &WasmProfilePackage::immutable_static},
        std::pair{"deferred_dependency", &WasmProfilePackage::deferred_dependency},
    };
};

struct WasmNoSuspendConstraint {
    std::string caller_fn, caller_file;
    uint32_t caller_line = 0;
    std::string callee_package, cut_file;
    uint32_t cut_line = 0;

    static constexpr auto fields = std::tuple{
        std::pair{"caller_fn", &WasmNoSuspendConstraint::caller_fn},
        std::pair{"caller_file", &WasmNoSuspendConstraint::caller_file},
        std::pair{"caller_line", &WasmNoSuspendConstraint::caller_line},
        std::pair{"callee_package", &WasmNoSuspendConstraint::callee_package},
        std::pair{"cut_file", &WasmNoSuspendConstraint::cut_file}, std::pair{"cut_line", &WasmNoSuspendConstraint::cut_line},
    };
};

struct WasmProfileReport : WasmSplitSavings {
    static constexpr std::string_view schema = "keel.wasm-profile-report.v1";
    std::string build_id, entry;
    std::vector<WasmTracePhase> phases;
    uint64_t total_function_bytes = 0, total_package_bytes = 0;
    WasmProfileSize boot_hot, cold_never_called;
    std::map<std::string, WasmProfileSize> deferred_by_phase;
    WasmProfileSize boot_hot_packages, cold_never_called_packages;
    std::map<std::string, WasmProfileSize> deferred_packages_by_phase;
    std::vector<WasmProfileFunction> functions;
    std::vector<WasmProfilePackage> packages;
    std::vector<WasmNoSuspendConstraint> no_suspend_constraints;
    WasmSplitPlan recommended_plan;
    WasmSplitValidation validation;

    static constexpr auto fields = std::tuple{
        std::pair{"build_id", &WasmProfileReport::build_id}, std::pair{"entry", &WasmProfileReport::entry},
        std::pair{"phases", &WasmProfileReport::phases}, std::pair{"total_function_bytes", &WasmProfileReport::total_function_bytes},
        std::pair{"total_package_bytes", &WasmProfileReport::total_package_bytes}, std::pair{"boot_hot", &WasmProfileReport::boot_hot},
        std::pair{"cold_never_called", &WasmProfileReport::cold_never_called},
        std::pair{"deferred_by_phase", &WasmProfileReport::deferred_by_phase},
        std::pair{"boot_hot_packages", &WasmProfileReport::boot_hot_packages},
        std::pair{"cold_never_called_packages", &WasmProfileReport::cold_never_called_packages},
        std::pair{"deferred_packages_by_phase", &WasmProfileReport::deferred_packages_by_phase},
        std::pair{"functions", &WasmProfileReport::functions}, std::pair{"packages", &WasmProfileReport::packages},
        std::pair{"no_suspend_constraints", &WasmProfileReport::no_suspend_constraints},
        std::pair{"recommended_plan", &WasmProfileReport::recommended_plan}, std::pair{"validation", &WasmProfileReport::validation},
    };
    static constexpr auto optional_fields = WasmSplitSavings::fields;

    [[nodiscard]] std::string json() const;
    [[nodiscard]] static WasmProfileReport parse(std::string_view json);
};

namespace wasm_split_detail {

namespace fs = std::filesystem;
using sema::Json;

inline constexpr std::array<std::string_view, 4> layer_names{"L0", "L0Std", "L1", "L2"};

[[noreturn]] inline void invalid(std::string_view message) {
    throw std::invalid_argument(std::string(message));
}

inline void quote(std::string& json, std::string_view text) {
    json += '"';
    for (unsigned char byte : text) {
        if (byte < 0x20) {
            constexpr std::string_view hex = "0123456789abcdef";
            json += "\\u00";
            json += hex[byte >> 4];
            json += hex[byte & 15];
        } else {
            if (byte == '"' || byte == '\\') json += '\\';
            json += static_cast<char>(byte);
        }
    }
    json += '"';
}

template<class T>
void encode(std::string& json, const T& value) {
    if constexpr (std::is_convertible_v<T, std::string_view>) {
        quote(json, value);
    } else if constexpr (std::is_same_v<T, bool>) {
        json += value ? "true" : "false";
    } else if constexpr (std::is_arithmetic_v<T>) {
        if constexpr (std::is_floating_point_v<T>)
            if (!std::isfinite(value)) invalid("nonfinite WASM JSON number");
        char buffer[64];
        const auto number = std::to_chars(buffer, buffer + sizeof(buffer), value);
        if (number.ec != std::errc{}) invalid("cannot encode WASM JSON number");
        json.append(buffer, number.ptr);
    } else if constexpr (std::is_same_v<T, WasmLayer>) {
        quote(json, layer_names.at(static_cast<size_t>(value)));
    } else if constexpr (requires { T::fields; }) {
        json += '{';
        bool comma = false;
        const auto append_field = [&](std::string_view key, const auto& member) {
            if (comma) json += ',';
            comma = true;
            quote(json, key);
            json += ':';
            encode(json, member);
        };
        const auto field = [&](std::string_view key, const auto& member) {
            if constexpr (requires { member.has_value(); }) {
                if (member) append_field(key, *member);
            } else {
                append_field(key, member);
            }
        };
        if constexpr (requires { T::schema; }) field("schema", T::schema);
        std::apply([&](const auto&... entry) { (field(entry.first, value.*entry.second), ...); }, T::fields);
        if constexpr (requires { T::optional_fields; })
            std::apply([&](const auto&... entry) { (field(entry.first, value.*entry.second), ...); }, T::optional_fields);
        json += '}';
    } else if constexpr (requires { typename T::mapped_type; }) {
        json += '{';
        bool comma = false;
        for (const auto& [key, item] : value) {
            if (comma) json += ',';
            comma = true;
            quote(json, key);
            json += ':';
            encode(json, item);
        }
        json += '}';
    } else {
        json += '[';
        bool comma = false;
        for (const auto& item : value) {
            if (comma) json += ',';
            comma = true;
            encode(json, item);
        }
        json += ']';
    }
}

template<class T>
T decode(const Json& json) {
    if constexpr (std::is_same_v<T, std::string> || std::is_same_v<T, bool>) {
        if (const auto* value = std::get_if<T>(&json.value)) return *value;
        invalid("unexpected WASM JSON field type");
    } else if constexpr (std::is_arithmetic_v<T>) {
        if (const auto number = json.number<T>()) {
            if constexpr (std::is_floating_point_v<T>)
                if (!std::isfinite(*number)) invalid("nonfinite WASM JSON number");
            return *number;
        }
        invalid("invalid WASM JSON number");
    } else if constexpr (std::is_same_v<T, WasmLayer>) {
        const auto name = decode<std::string>(json);
        const auto found = std::ranges::find(layer_names, name);
        if (found == layer_names.end()) invalid("unknown WASM layer");
        return static_cast<WasmLayer>(found - layer_names.begin());
    } else if constexpr (requires { T::fields; }) {
        if (!std::holds_alternative<Json::Object>(json.value)) invalid("expected a WASM JSON object");
        if constexpr (requires { T::schema; })
            if (json.at("schema").text() != T::schema) invalid("unexpected WASM JSON schema");
        T value{};
        const auto field = [&](std::string_view key, auto& member) {
            const auto& source = json.at(key);
            if constexpr (std::is_same_v<T, WasmTraceFunction> || std::is_same_v<T, WasmTraceSymbols>) {
                if (source.source.empty() && (key == "target" || key == "is_pub" || key == "layer" ||
                    key == "is_no_suspend" || key == "static_callees")) return;
            }
            try {
                using Member = std::remove_cvref_t<decltype(member)>;
                if constexpr (requires { member.has_value(); }) {
                    if (!source.source.empty()) member = decode<typename Member::value_type>(source);
                } else {
                    member = decode<Member>(source);
                }
            } catch (const std::invalid_argument& error) {
                invalid(std::string(key) + ": " + error.what());
            }
        };
        std::apply([&](const auto&... entry) { (field(entry.first, value.*entry.second), ...); }, T::fields);
        if constexpr (requires { T::optional_fields; }) {
            const auto optional_field = [&](const auto& entry) {
                if (!json.at(entry.first).source.empty()) field(entry.first, value.*entry.second);
            };
            std::apply([&](const auto&... entry) { (optional_field(entry), ...); }, T::optional_fields);
        }
        return value;
    } else if constexpr (requires { typename T::mapped_type; }) {
        const auto* object = std::get_if<Json::Object>(&json.value);
        if (!object) invalid("expected a WASM JSON object");
        T result;
        for (const auto& [key, item] : *object)
            result.emplace(key, decode<typename T::mapped_type>(item));
        return result;
    } else {
        const auto* array = std::get_if<Json::Array>(&json.value);
        if (!array) invalid("expected a WASM JSON array");
        T result;
        result.reserve(array->size());
        for (const auto& item : *array) result.push_back(decode<typename T::value_type>(item));
        return result;
    }
}

inline std::string serialize(const auto& value) {
    std::string result;
    encode(result, value);
    result += '\n';
    return result;
}

template<class T>
T parse(std::string_view json) {
    try {
        return decode<T>(sema::JsonReader(json).read());
    } catch (const std::runtime_error& error) {
        invalid(std::string("invalid WASM JSON: ") + error.what());
    }
}

}  // namespace wasm_split_detail

inline std::string WasmTraceSymbols::json() const { return wasm_split_detail::serialize(*this); }
inline WasmTraceSymbols WasmTraceSymbols::parse(std::string_view json) {
    return wasm_split_detail::parse<WasmTraceSymbols>(json);
}
inline std::string WasmTraceSymbols::fingerprint(std::string_view artifact_fingerprint) const {
    auto metadata = *this;
    metadata.build_id.clear();
    return blake3_hex(metadata.json() + std::string(artifact_fingerprint));
}

inline std::string WasmRuntimeTrace::json() const { return wasm_split_detail::serialize(*this); }
inline WasmRuntimeTrace WasmRuntimeTrace::parse(std::string_view json) {
    return wasm_split_detail::parse<WasmRuntimeTrace>(json);
}

inline std::string WasmSplitPlan::json() const { return wasm_split_detail::serialize(*this); }
inline WasmSplitPlan WasmSplitPlan::parse(std::string_view json) {
    return wasm_split_detail::parse<WasmSplitPlan>(json);
}

inline std::string WasmSplitValidation::json() const { return wasm_split_detail::serialize(*this); }
inline WasmSplitValidation WasmSplitValidation::parse(std::string_view json) {
    return wasm_split_detail::parse<WasmSplitValidation>(json);
}

inline std::string WasmApplyPlanResult::json() const { return wasm_split_detail::serialize(*this); }
inline WasmApplyPlanResult WasmApplyPlanResult::parse(std::string_view json) {
    return wasm_split_detail::parse<WasmApplyPlanResult>(json);
}

inline std::string WasmProfileReport::json() const { return wasm_split_detail::serialize(*this); }
inline WasmProfileReport WasmProfileReport::parse(std::string_view json) {
    return wasm_split_detail::parse<WasmProfileReport>(json);
}

namespace wasm_split_detail {

inline bool project_source(std::string_view name) {
    if (name.empty() || name.find_first_of("\\:") != name.npos || name.find('\0') != name.npos) return false;
    const fs::path path{name};
    return !path.has_root_path() && path.extension() == ".keel" && path.generic_string() == name &&
        std::ranges::none_of(path, [](const auto& part) { return part == "." || part == ".."; });
}

inline WasmLayer static_layer(const WasmTracePackage& package) {
    if (package.name.starts_with("keel_rt_")) return WasmLayer::L0;
    if (is_wasm_standard_package(package.name)) return WasmLayer::L0Std;
    return package.layer;
}

inline bool immutable(const WasmTracePackage& package) {
    const auto layer = static_layer(package);
    return layer == WasmLayer::L0 || layer == WasmLayer::L0Std;
}

inline uint64_t add_bytes(uint64_t a, uint64_t b) {
    if (a > uint64_t(INT64_MAX) || b > uint64_t(INT64_MAX) - a) invalid("WASM byte total exceeds int64 range");
    return a + b;
}

inline double percent(double numerator, uint64_t total) {
    return total ? 100.0 * (numerator / static_cast<double>(total)) : 0;
}

inline uint64_t estimate_gzip(uint64_t raw_bytes) {
    // Older traces only record raw sizes. Assume a 2:1 compression ratio.
    return raw_bytes / 2 + raw_bytes % 2;
}

using ImportKey = std::pair<std::string, std::string>;

struct SymbolsIndex {
    std::map<std::string, const WasmTracePackage*> packages;
    std::map<uint32_t, const WasmTraceFunction*> functions;
    std::map<ImportKey, std::string> import_owners;
    std::map<std::string, std::vector<const WasmTraceImport*>> incoming_imports;
    std::set<std::string> baseline_first_load, baseline_lazy_packages;
    uint64_t total_function_bytes = 0, total_package_bytes = 0;

    explicit SymbolsIndex(const WasmTraceSymbols& symbols) {
        if (symbols.build_id.empty()) invalid("missing trace symbols build_id");
        for (const auto& package : symbols.packages) {
            if (package.name.empty() || static_cast<size_t>(package.layer) >= layer_names.size() ||
                !packages.emplace(package.name, &package).second) invalid("invalid or duplicate trace package");
            total_package_bytes = add_bytes(total_package_bytes, package.raw_bytes);
        }
        if (!packages.contains(symbols.entry) || immutable(*packages.at(symbols.entry)))
            invalid("missing or immutable trace entry");
        std::vector<std::string> pending{symbols.entry};
        for (const auto& [name, package] : packages)
            if (static_layer(*package) == WasmLayer::L0 || name == WasmChunkPlan::std_core) pending.push_back(name);
        for (const auto& fn : symbols.functions) {
            if (fn.fn_id == wasm_trace_no_caller || !packages.contains(fn.package) ||
                !functions.emplace(fn.fn_id, &fn).second) invalid("invalid or duplicate trace function");
            total_function_bytes = add_bytes(total_function_bytes, fn.raw_bytes);
        }
        for (const auto& fn : symbols.functions)
            for (const auto& call : fn.calls)
                if (!functions.contains(call.callee_fn_id)) invalid("unknown static callee function id");
        std::map<std::string, std::vector<std::string>> eager_dependencies;
        for (const auto& import : symbols.imports) {
            if (!packages.contains(import.source_package) || !packages.contains(import.target_package))
                invalid("unknown package in trace import");
            incoming_imports[import.target_package].push_back(&import);
            if (import.is_lazy) baseline_lazy_packages.insert(import.target_package);
            else eager_dependencies[import.source_package].push_back(import.target_package);
            if (import.file.empty()) continue;
            if (!project_source(import.file)) invalid("trace import path must be a project-relative .keel file");
            const auto [it, inserted] = import_owners.emplace(ImportKey{import.file, import.target_package},
                                                            import.source_package);
            if (!inserted && it->second != import.source_package) invalid("ambiguous trace import owner");
        }
        for (const auto& [path, hash] : symbols.source_hashes)
            if (!project_source(path) || hash.size() != 64 || hash.find_first_not_of("0123456789abcdef") != hash.npos)
                invalid("invalid trace source fingerprint");
        (void)add_bytes(symbols.monolithic_app_bytes, symbols.eager_std_bytes);
        for (size_t i = 0; i < pending.size(); ++i) {
            if (!baseline_first_load.insert(pending[i]).second) continue;
            const auto deps = eager_dependencies.find(pending[i]);
            if (deps != eager_dependencies.end()) pending.insert(pending.end(), deps->second.begin(), deps->second.end());
        }
    }
};

inline std::vector<WasmNoSuspendConstraint> no_suspend_constraints(const SymbolsIndex& index) {
    std::vector<WasmNoSuspendConstraint> result;
    for (const auto& [id, root] : index.functions) {
        if (!root->no_suspend) continue;
        std::vector pending{root};
        std::set<uint32_t> visited;
        std::set<std::tuple<std::string, std::string, uint32_t>> cuts;
        while (!pending.empty()) {
            const auto* caller = pending.back();
            pending.pop_back();
            if (!visited.insert(caller->fn_id).second) continue;
            for (const auto& call : caller->calls) {
                if (call.suspendable_boundary) continue;
                const auto* callee = index.functions.at(call.callee_fn_id);
                pending.push_back(callee);
                if (caller->package == callee->package) continue;
                cuts.emplace(callee->package, caller->file, call.line ? call.line : caller->line);
            }
        }
        for (const auto& [package, file, line] : cuts)
            result.push_back({root->name, root->file, root->line, package, file, line});
    }
    return result;
}

struct PlanValidation {
    WasmSplitValidation result;
    WasmChunkPlan chunks;
    std::set<std::string> first_load;

    void error(std::string_view code, const std::string& package, const std::string& file,
               uint32_t line, std::string message, std::string hint) {
        result.errors.push_back({std::string(code), package, file, line, std::move(message), std::move(hint)});
    }

    void compute_preloads() {
        std::map<std::string, size_t> waiting;
        std::map<std::string, std::vector<std::string>> dependents;
        for (auto& [name, chunk] : chunks.chunks) {
            auto& deps = chunk.dependencies;
            std::ranges::sort(deps);
            deps.erase(std::unique(deps.begin(), deps.end()), deps.end());
            waiting[name] = deps.size();
            if (deps.empty()) chunks.order.push_back(name);
            for (const auto& dep : deps) dependents[dep].push_back(name);
        }
        for (size_t i = 0; i < chunks.order.size(); ++i) {
            const auto name = chunks.order[i];
            auto& chunk = chunks.chunks.at(name);
            std::set<std::string> seen;
            for (const auto& dep : chunk.dependencies) {
                const auto& dependency = chunks.chunks.at(dep);
                for (const auto& id : dependency.preload)
                    if (seen.insert(id).second) chunk.preload.push_back(id);
                if (seen.insert(dep).second) chunk.preload.push_back(dep);
            }
            for (const auto& dependent : dependents[name])
                if (--waiting.at(dependent) == 0) chunks.order.push_back(dependent);
        }
        if (chunks.order.size() != chunks.chunks.size())
            error("E_SPLIT_CYCLE", {}, {}, 0, "Eager WASM imports contain a cycle",
                  "Break the cycle at a safe lazy import boundary.");
    }
};

inline WasmSplitSavings estimate_split_savings(const WasmTraceSymbols& symbols, const SymbolsIndex& index,
                                              const std::set<std::string>& first_load,
                                              const std::set<std::string>& lazy_packages) {
    constexpr uint64_t loader_gzip_budget = 3000;  // Loader + host budget in test_wasm_cli.mjs.
    constexpr uint64_t lazy_boundary_gzip_budget = 256;  // Reserve for eager-side imports and suspension stubs per new route.
    WasmSplitSavings savings;
    savings.estimated_monolith_wasm_gzip_bytes = symbols.monolithic_wasm_gzip_bytes.value_or(
        estimate_gzip(add_bytes(symbols.monolithic_app_bytes, symbols.eager_std_bytes)));
    const bool already_layered = !index.baseline_lazy_packages.empty();
    const auto gzip = [&](const std::string& name) {
        const auto& package = *index.packages.at(name);
        return package.gzip_bytes.value_or(estimate_gzip(package.raw_bytes));
    };
    uint64_t baseline_layered_gzip = 0;
    auto& deferred = savings.estimated_cold_deferred_bytes;
    auto& overhead = savings.estimated_layered_overhead_gzip_bytes;
    for (const auto& name : index.baseline_first_load) {
        const auto bytes = gzip(name);
        baseline_layered_gzip = add_bytes(baseline_layered_gzip, bytes);
        if (!first_load.contains(name)) deferred = add_bytes(deferred, bytes);
        if (lazy_packages.contains(name) && !index.baseline_lazy_packages.contains(name))
            overhead = add_bytes(overhead, lazy_boundary_gzip_budget);
    }
    for (const auto& name : first_load)
        if (!index.baseline_first_load.contains(name)) overhead = add_bytes(overhead, gzip(name));
    if (!already_layered) {
        // Charge for the measured eager-layout premium (dylink.0, separate modules and their ABI)
        // and for the loader/host. Ignore any eager-layout discount when recommending a lazy cut.
        if (baseline_layered_gzip > savings.estimated_monolith_wasm_gzip_bytes)
            overhead = add_bytes(overhead, baseline_layered_gzip - savings.estimated_monolith_wasm_gzip_bytes);
        overhead = add_bytes(overhead, symbols.layered_loader_gzip_bytes.value_or(loader_gzip_budget));
    }
    savings.estimated_first_load_delta_bytes = static_cast<int64_t>(overhead) - static_cast<int64_t>(deferred);
    savings.net_savings_positive = savings.estimated_first_load_delta_bytes < 0;
    if (savings.net_savings_positive) {
        savings.recommendation = "split";
        savings.recommendation_reason = "Deferred gzip bytes exceed the estimated first-load overhead.";
    } else {
        savings.recommendation = already_layered ? "keep_monolith" : "keep_standalone";
        savings.recommendation_reason = deferred == 0 ? "The plan defers no first-load bytes." :
            "Deferred gzip bytes do not exceed the estimated first-load overhead.";
        savings.warnings.push_back(savings.recommendation_reason);
    }
    return savings;
}

inline PlanValidation check_plan(const WasmSplitPlan& plan, const WasmTraceSymbols& symbols,
                                 const SymbolsIndex& index,
                                 const std::vector<WasmNoSuspendConstraint>& constraints) {
    PlanValidation checked{};
    auto& result = checked.result;
    const auto error = [&](std::string_view code, const std::string& package, const std::string& file,
                           std::string message, std::string hint) {
        checked.error(code, package, file, 0, std::move(message), std::move(hint));
    };
    const auto known = [&](const std::string& package, const std::string& file = "") {
        if (index.packages.contains(package)) return true;
        error("E_SPLIT_UNKNOWN_PKG", package, file, "Unknown WASM package", "Use a package from the trace symbols.");
        return false;
    };
    const auto mutable_package = [&](const std::string& package, const std::string& file = "") {
        if (!immutable(*index.packages.at(package))) return true;
        error("E_SPLIT_IMMUTABLE", package, file, "Static WASM package cannot change layers or import mode",
              "Keep the published static chunk intact and defer its consumers.");
        return false;
    };
    result.before_first_load_bytes = add_bytes(symbols.monolithic_app_bytes, symbols.eager_std_bytes);
    if (plan.build_id != symbols.build_id)
        error("E_SPLIT_BUILD_ID", {}, {}, "Split plan and compiler metadata identify different builds",
              "Analyze a trace from the current build.");
    if (plan.entry != symbols.entry) {
        known(plan.entry);
        error("E_SPLIT_ENTRY", plan.entry, {}, "Split plan must preserve the build entry",
              "Use the entry recorded in the trace symbols.");
    }

    const std::set lazy(plan.lazy_packages.begin(), plan.lazy_packages.end());
    const std::set eager(plan.eager_packages.begin(), plan.eager_packages.end());
    for (const auto& package : lazy) {
        if (!known(package)) continue;
        mutable_package(package);
        if (package == symbols.entry)
            error("E_SPLIT_ENTRY", package, {}, "The entry package cannot be lazy", "Keep the entry on the first load.");
        if (eager.contains(package))
            error("E_SPLIT_MODE", package, {}, "Package is both lazy and eager", "Choose one load mode.");
    }
    for (const auto& package : eager) known(package);
    std::map<std::string, const std::vector<std::string>*> groups;
    for (const auto& [group, packages] : plan.package_groups) {
        if (group.empty() || packages.empty())
            error("E_SPLIT_GROUP", {}, {}, "A co-fetch group needs an ID and a package", "Name and populate the group.");
        for (const auto& package : packages) {
            if (!known(package)) continue;
            mutable_package(package);
            if (!groups.emplace(package, &packages).second)
                error("E_SPLIT_GROUP", package, {}, "Package appears in multiple group positions",
                      "Include each package in at most one co-fetch group.");
        }
    }
    for (const auto& [route, packages] : plan.prefetch_hints) {
        if (route.empty()) error("E_SPLIT_PREFETCH", {}, {}, "Empty prefetch route", "Use a route or interaction name.");
        for (const auto& package : packages) known(package);
    }

    std::map<ImportKey, bool> rewrites;
    for (const auto& rewrite : plan.rewrite_imports) {
        if (!known(rewrite.target_package, rewrite.file)) continue;
        const ImportKey key{rewrite.file, rewrite.target_package};
        const auto owner = index.import_owners.find(key);
        if (!project_source(rewrite.file) || owner == index.import_owners.end()) {
            error("E_SPLIT_IMPORT", rewrite.target_package, rewrite.file, "No recorded import at this source path",
                  "Use a project-relative import site from the trace symbols.");
            continue;
        }
        mutable_package(owner->second, rewrite.file);
        mutable_package(rewrite.target_package, rewrite.file);
        if (rewrite.make_lazy != lazy.contains(rewrite.target_package))
            error("E_SPLIT_MODE", rewrite.target_package, rewrite.file, "Import rewrite conflicts with its package load mode",
                  "Match make_lazy to lazy_packages.");
        if (!rewrites.emplace(key, rewrite.make_lazy).second)
            error("E_SPLIT_IMPORT", rewrite.target_package, rewrite.file, "Duplicate import rewrite",
                  "Specify only one rewrite per file and target package.");
    }

    auto& chunks = checked.chunks;
    chunks.entry = symbols.entry;
    for (const auto& [name, package] : index.packages) {
        // Only the topology is needed here. Physical keys and URLs belong to
        // the build's WasmChunkPlanner and use its actual sources and ABI.
        WasmChunk chunk{};
        chunk.package.name = chunk.logical_id = name;
        chunk.layer = immutable(*package) ? static_layer(*package) :
            (name == symbols.entry || lazy.contains(name)) ? WasmLayer::L2 : WasmLayer::L1;
        chunks.chunks.emplace(name, std::move(chunk));
    }
    for (const auto& import : symbols.imports) {
        const auto rewrite = rewrites.find({import.file, import.target_package});
        const bool is_lazy = rewrite == rewrites.end() ? import.is_lazy : rewrite->second;
        if (is_lazy) {
            if (immutable(*index.packages.at(import.source_package)))
                mutable_package(import.source_package, import.file);
            if (immutable(*index.packages.at(import.target_package)))
                mutable_package(import.target_package, import.file);
        }
        if (is_lazy != lazy.contains(import.target_package))
            error("E_SPLIT_IMPORT", import.target_package, import.file, "Import mode disagrees with the split plan",
                  "Account for all incoming imports of this route in rewrite_imports.");
        if (!is_lazy) chunks.chunks.at(import.source_package).dependencies.push_back(import.target_package);
    }
    for (auto& [name, chunk] : chunks.chunks) {
        const auto base = chunk.layer == WasmLayer::L0 || name == WasmChunkPlan::std_core ?
            WasmChunkPlan::runtime : WasmChunkPlan::std_core;
        if (name != base && index.packages.contains(std::string(base))) chunk.dependencies.emplace_back(base);
    }
    checked.compute_preloads();
    for (const auto& [name, chunk] : chunks.chunks) {
        for (const auto& dep : chunk.dependencies) {
            const auto layer = chunks.chunks.at(dep).layer;
            if (layer > chunk.layer || layer == WasmLayer::L2)
                error("E_SPLIT_LAYER", dep, {}, "Invalid eager WASM dependency from " + name,
                      "Preserve the RFC-0002 eager dependency order.");
        }
    }
    for (const auto& constraint : constraints) {
        if (!lazy.contains(constraint.callee_package)) continue;
        checked.error("E0920", constraint.callee_package, constraint.cut_file, constraint.cut_line,
                      "@no_suspend function " + constraint.caller_fn + " can reach this lazy import",
                      "Keep the dependency eager or introduce a compiler-proven suspendable boundary.");
    }
    if (!result.errors.empty()) return checked;

    std::vector<std::string> pending{chunks.entry};
    pending.insert(pending.end(), eager.begin(), eager.end());
    if (const auto preload = plan.prefetch_hints.find(chunks.entry); preload != plan.prefetch_hints.end())
        pending.insert(pending.end(), preload->second.begin(), preload->second.end());
    for (const auto& [name, chunk] : chunks.chunks)
        if (chunk.layer == WasmLayer::L0 || name == WasmChunkPlan::std_core) pending.push_back(name);
    while (!pending.empty()) {
        auto name = std::move(pending.back());
        pending.pop_back();
        if (!checked.first_load.insert(name).second) continue;
        const auto& preload = chunks.chunks.at(name).preload;
        pending.insert(pending.end(), preload.begin(), preload.end());
        if (const auto group = groups.find(name); group != groups.end())
            pending.insert(pending.end(), group->second->begin(), group->second->end());
        result.after_first_load_bytes = add_bytes(result.after_first_load_bytes, index.packages.at(name)->raw_bytes);
    }
    result.saved_bytes = static_cast<int64_t>(result.before_first_load_bytes) -
        static_cast<int64_t>(result.after_first_load_bytes);
    result.saved_pct = percent(static_cast<double>(result.saved_bytes), result.before_first_load_bytes);
    static_cast<WasmSplitSavings&>(result) = estimate_split_savings(symbols, index, checked.first_load, lazy);
    result.ok = true;
    return checked;
}

}  // namespace wasm_split_detail

[[nodiscard]] inline WasmSplitValidation validate_wasm_split_plan(const WasmSplitPlan& plan,
                                                                const WasmTraceSymbols& symbols) {
    using namespace wasm_split_detail;
    try {
        const SymbolsIndex index(symbols);
        return check_plan(plan, symbols, index, no_suspend_constraints(index)).result;
    } catch (const std::invalid_argument& error) {
        WasmSplitValidation result;
        result.errors.push_back({"E_SPLIT_SYMBOLS", {}, {}, 0, error.what(), "Regenerate the trace symbols."});
        return result;
    }
}

[[nodiscard]] inline WasmProfileReport analyze_wasm_trace(const WasmTraceSymbols& symbols,
                                                        const WasmRuntimeTrace& trace) {
    using namespace wasm_split_detail;
    const SymbolsIndex index(symbols);
    if (trace.build_id != symbols.build_id) invalid("trace and symbols build_id mismatch");
    if (trace.phases.empty() || trace.total_unique_functions != trace.hits.size())
        invalid("missing trace phases or inconsistent function count");

    double previous_end = 0;
    const auto phase_count = trace.phases.size();
    std::vector<size_t> next_same_phase(phase_count, phase_count);
    std::map<std::string_view, size_t> last_phase_by_name;
    for (size_t i = 0; i < phase_count; ++i) {
        const auto& phase = trace.phases[i];
        if (phase.name.empty() || !std::isfinite(phase.start_ms) || !std::isfinite(phase.end_ms) ||
            phase.start_ms < previous_end || phase.end_ms < phase.start_ms) invalid("invalid trace phase interval");
        previous_end = phase.end_ms;
        const auto [previous, first] = last_phase_by_name.try_emplace(phase.name, i);
        if (!first) {
            next_same_phase[previous->second] = i;
            previous->second = i;
        }
    }
    std::vector<const WasmTraceHit*> ordered;
    for (const auto& hit : trace.hits) ordered.push_back(&hit);
    std::ranges::sort(ordered, {}, &WasmTraceHit::first_call_order);

    constexpr std::string_view boot = "boot_hot", deferred = "deferred_by_phase", cold = "cold_never_called";
    WasmProfileReport report;
    report.build_id = symbols.build_id;
    report.entry = symbols.entry;
    report.phases = trace.phases;
    report.total_function_bytes = index.total_function_bytes;
    report.total_package_bytes = index.total_package_bytes;
    report.no_suspend_constraints = no_suspend_constraints(index);

    std::map<uint32_t, std::pair<const WasmTraceHit*, size_t>> first_touches;
    std::map<std::string, size_t> package_phase;
    size_t phase_index = 0;
    double previous_hit = 0;
    for (size_t i = 0; i < ordered.size(); ++i) {
        const auto& hit = *ordered[i];
        if (!std::isfinite(hit.first_call_ms) || hit.first_call_ms < previous_hit || hit.first_call_order != i ||
            !hit.hit_count || !index.functions.contains(hit.fn_id) ||
            (hit.caller_fn_id != wasm_trace_no_caller && !index.functions.contains(hit.caller_fn_id)))
            invalid("invalid first-touch event");
        if (hit.phase_index) {
            if (*hit.phase_index < phase_index) invalid("first-touch phase indices are out of order");
            phase_index = *hit.phase_index;
        } else {
            while (phase_index < phase_count && (hit.phase != trace.phases[phase_index].name ||
                                                hit.first_call_ms > trace.phases[phase_index].end_ms))
                ++phase_index;
        }
        if (phase_index >= phase_count) invalid("invalid first-touch phase");
        const auto& phase = trace.phases[phase_index];
        if (hit.phase != phase.name || hit.first_call_ms < phase.start_ms || hit.first_call_ms > phase.end_ms)
            invalid("invalid first-touch phase");
        const auto next_same = next_same_phase[phase_index];
        if (!hit.phase_index && next_same < phase_count && trace.phases[next_same].start_ms <= hit.first_call_ms)
            invalid("ambiguous legacy first-touch phase; record phase_index");
        if (!first_touches.emplace(hit.fn_id, std::pair{&hit, phase_index}).second)
            invalid("invalid first-touch event");
        previous_hit = hit.first_call_ms;
        package_phase.try_emplace(index.functions.at(hit.fn_id)->package, phase_index);
    }
    for (const auto& [id, fn] : index.functions) {
        const auto found = first_touches.find(id);
        WasmProfileFunction entry;
        entry.symbol = *fn;
        entry.first_touch.fn_id = id;
        entry.pct = percent(static_cast<double>(fn->raw_bytes), index.total_function_bytes);
        auto* size = &report.cold_never_called;
        entry.classification = cold;
        if (found != first_touches.end()) {
            const auto [hit, phase] = found->second;
            entry.first_touch = *hit;
            entry.classification = phase == 0 ? boot : deferred;
            size = phase == 0 ? &report.boot_hot : &report.deferred_by_phase[hit->phase];
        }
        size->raw_bytes += fn->raw_bytes;
        report.functions.push_back(std::move(entry));
    }
    const auto finalize_pct = [](WasmProfileSize& size, uint64_t total) {
        size.pct = percent(static_cast<double>(size.raw_bytes), total);
    };
    finalize_pct(report.boot_hot, index.total_function_bytes);
    finalize_pct(report.cold_never_called, index.total_function_bytes);
    for (auto& [phase, size] : report.deferred_by_phase) finalize_pct(size, index.total_function_bytes);

    const auto is_boot_package = [&](const std::string& package) {
        const auto phase = package_phase.find(package);
        return package == symbols.entry || (phase != package_phase.end() && phase->second == 0);
    };
    auto& recommended = report.recommended_plan;
    recommended.build_id = symbols.build_id;
    recommended.entry = symbols.entry;
    recommended.rationale = "Defer unobserved boot imports at validated route boundaries.";
    const auto& existing_routes = index.baseline_lazy_packages;
    recommended.lazy_packages.assign(existing_routes.begin(), existing_routes.end());
    auto validated = check_plan(recommended, symbols, index, report.no_suspend_constraints);
    if (!validated.result.ok) invalid("invalid baseline WASM layout: " + validated.result.errors.front().message);

    // Preserve a deferred route's dependency tree, including static std chunks.
    // Only cut incoming imports when a first-load consumer would otherwise pull
    // the candidate in. Try one package at a time and keep verified reductions.
    for (const auto& [name, package] : index.packages) {
        const auto incoming = index.incoming_imports.find(name);
        if (is_boot_package(name) || immutable(*package) || existing_routes.contains(name) ||
            !validated.first_load.contains(name) || incoming == index.incoming_imports.end() ||
            std::ranges::none_of(incoming->second, [&](const auto* site) {
                return is_boot_package(site->source_package);
            })) continue;
        auto candidate = recommended;
        candidate.lazy_packages.push_back(name);
        std::set<std::string> files;
        for (const auto* site : incoming->second) files.insert(site->file);
        for (const auto& file : files) candidate.rewrite_imports.push_back({file, name, true});
        auto cut = check_plan(candidate, symbols, index, report.no_suspend_constraints);
        if (cut.result.ok && cut.result.after_first_load_bytes < validated.result.after_first_load_bytes &&
            std::ranges::none_of(validated.first_load, [&](const std::string& loaded) {
                return is_boot_package(loaded) && !cut.first_load.contains(loaded);
            })) {
            recommended = std::move(candidate);
            validated = std::move(cut);
        }
    }
    std::ranges::sort(recommended.lazy_packages);
    for (const auto& [name, package] : index.packages) {
        const auto found = package_phase.find(name);
        constexpr auto none = SIZE_MAX;
        const auto phase = found == package_phase.end() ? none : found->second;
        const auto incoming = index.incoming_imports.find(name);
        const auto layer = static_layer(*package);
        const bool deferred_dependency = phase != 0 && !validated.first_load.contains(name) &&
            (layer == WasmLayer::L0Std || layer == WasmLayer::L1) &&
            !std::ranges::binary_search(recommended.lazy_packages, name) &&
            incoming != index.incoming_imports.end() &&
            std::ranges::all_of(incoming->second, [&](const auto* site) {
                return !is_boot_package(site->source_package) && !validated.first_load.contains(site->source_package);
            });
        report.packages.push_back({*package, std::string(phase == none ? cold : phase == 0 ? boot : deferred),
            phase == none ? std::string{} : trace.phases[phase].name,
            percent(static_cast<double>(package->raw_bytes), index.total_package_bytes),
            immutable(*package), deferred_dependency});
        auto& size = phase == none ? report.cold_never_called_packages :
            phase == 0 ? report.boot_hot_packages : report.deferred_packages_by_phase[trace.phases[phase].name];
        size.raw_bytes += package->raw_bytes;
    }
    finalize_pct(report.boot_hot_packages, index.total_package_bytes);
    finalize_pct(report.cold_never_called_packages, index.total_package_bytes);
    for (auto& [phase, size] : report.deferred_packages_by_phase) finalize_pct(size, index.total_package_bytes);
    static_cast<WasmSplitSavings&>(report) = validated.result;
    if (!report.net_savings_positive) recommended.rationale = report.recommendation_reason;
    report.validation = std::move(validated.result);
    return report;
}

namespace wasm_split_detail {

inline std::string package_name(const std::vector<std::string>& path) {
    std::string name;
    for (const auto& part : path) {
        if (!name.empty()) name += '.';
        name += part;
    }
    return name;
}

inline fs::path resolve_source(const fs::path& root, std::string_view relative) {
    if (!project_source(relative)) invalid("expected a project-relative .keel file");
    auto path = root;
    for (const auto& part : fs::path(relative)) {
        path /= part;
        if (fs::is_symlink(fs::symlink_status(path))) invalid("symlink in project source path");
    }
    if (!fs::is_regular_file(path)) invalid("project source is missing or is not a regular file");
    return path;
}

inline std::string read_source(const fs::path& path) {
    std::ifstream input(path, std::ios::binary);
    if (!input) invalid("cannot open project source");
    std::ostringstream output;
    output << input.rdbuf();
    if (input.bad() || output.bad()) invalid("cannot read project source");
    return std::move(output).str();
}

struct StagedSource {
    fs::path path;
    std::string before, after;
    std::vector<size_t> edits;
};

inline void replace_source(const fs::path& root, const std::string& name, const fs::path& source,
                           std::string_view before, std::string_view after) {
    // A private directory on the same filesystem gives each writer a unique
    // temporary path and allows atomic replacement with the original mode.
    struct TempDir {
        fs::path path;
        ~TempDir() {
            if (path.empty()) return;
            std::error_code ignored;
            fs::remove_all(path, ignored);
        }
    } temp;
    std::random_device random;
    for (unsigned attempt = 0; attempt < 16 && temp.path.empty(); ++attempt) {
        auto path = source.parent_path() / (".keel-split-" + std::to_string(random()));
        if (fs::create_directory(path)) temp.path = std::move(path);
    }
    if (temp.path.empty()) invalid("cannot reserve an atomic source staging directory");
    const auto output_path = temp.path / "source";
    std::ofstream output(output_path, std::ios::binary);
    output.write(after.data(), static_cast<std::streamsize>(after.size()));
    output.close();
    if (!output) invalid("cannot stage updated project source");
    if (resolve_source(root, name) != source || read_source(source) != before)
        invalid("project source changed during plan application");
    fs::permissions(output_path, fs::status(source).permissions());
    fs::rename(output_path, source);
}

inline bool parses(const SourceFile& source) {
    DiagEngine diagnostics;
    AstContext ast;
    const auto tokens = Lexer(source, diagnostics).tokenize();
    (void)Parser(source, tokens, ast, diagnostics).parse_file();
    return !diagnostics.has_errors();
}

}  // namespace wasm_split_detail

using WasmSplitSources = std::map<std::string, std::string>;
// Return an empty string on success, or a diagnostic for the staged sources.
using WasmSplitSourceVerifier = std::function<std::string(const WasmSplitSources&)>;

[[nodiscard]] inline WasmApplyPlanResult apply_wasm_split_plan(const WasmSplitPlan& plan,
                                                               const WasmTraceSymbols& symbols,
                                                               const std::filesystem::path& project_root,
                                                               bool dry_run,
                                                               const WasmSplitSourceVerifier& verify_sources,
                                                               WasmSplitSources* preview_sources = nullptr) {
    using namespace wasm_split_detail;
    const auto validation = validate_wasm_split_plan(plan, symbols);
    WasmApplyPlanResult result{validation, validation.ok, dry_run, {}};
    if (plan.rewrite_imports.empty()) return result;

    std::map<std::string, std::map<std::string, bool>> requests;
    for (const auto& rewrite : plan.rewrite_imports)
        requests[rewrite.file][rewrite.target_package] = rewrite.make_lazy;
    std::map<ImportKey, std::string> owners;
    for (const auto& import : symbols.imports)
        owners.emplace(ImportKey{import.file, import.target_package}, import.source_package);
    std::map<std::string, StagedSource> staged;
    const auto blocked = [&](const std::string& file, const std::string& package, std::string reason) {
        result.ok = false;
        result.edits.push_back({file, 0, package, {}, {}, false, std::move(reason)});
    };
    std::error_code root_error;
    const auto root = fs::canonical(project_root, root_error);
    std::optional<SingleflightLock> lock;
    try {
        if (root_error) invalid("cannot resolve project root");
        if (!dry_run) {
            // Every writer for this project uses the same lock, including
            // writers with different cache overrides.
            const GlobalCacheLayout cache(root / ".keel-cache");
            const auto key = blake3_hex("wasm-split-apply\n" + root.generic_string());
            lock.emplace(cache.lock_path(key));
            if (!lock->owns_lock()) invalid("cannot acquire WASM split application lock");
        }
    } catch (const std::exception& error) {
        for (const auto& rewrite : plan.rewrite_imports)
            blocked(rewrite.file, rewrite.target_package, error.what());
        return result;
    }
    for (const auto& [file, targets] : requests) {
        const auto first_edit = result.edits.size();
        try {
            auto path = resolve_source(root, file);
            auto text = read_source(path);
            if (text.size() > UINT32_MAX) invalid("project source exceeds the parser's offset range");
            SourceFile source(file, text);
            DiagEngine diagnostics;
            AstContext ast;
            const auto tokens = Lexer(source, diagnostics).tokenize();
            const auto parsed = Parser(source, tokens, ast, diagnostics).parse_file();
            if (diagnostics.has_errors()) invalid("source does not parse with the Keel frontend");

            struct Patch { uint32_t offset, length; bool make_lazy; };
            std::vector<Patch> patches;
            std::vector<size_t> edits;
            std::set<std::string> matched;
            const auto declared = package_name(parsed.package_path);
            for (const auto& import : parsed.imports) {
                const auto package = package_name(import.path);
                const auto target = targets.find(package);
                if (target == targets.end()) continue;
                matched.insert(package);
                if (import.is_lazy == target->second) continue;
                const auto start = std::ranges::lower_bound(tokens, import.span.offset, {}, &Token::offset);
                const auto end = std::ranges::lower_bound(tokens, import.span.end(), {}, &Token::offset);
                if (start == end || (start->kind != TokenKind::KwImport && start->kind != TokenKind::KwLazy))
                    invalid("cannot locate import tokens");
                const auto last = std::prev(end);
                const auto before = std::string(source.slice({start->offset, last->span().end() - start->offset}));
                const uint32_t prefix = import.is_lazy ? std::next(start)->offset - start->offset : 0;
                const auto after = target->second ? "lazy " + before : before.substr(prefix);
                std::string reason;
                if (!validation.ok) {
                    const auto blocker = std::ranges::find_if(validation.errors, [&](const auto& error) {
                        return error.code == "E0920" && error.package == package && error.file == file;
                    });
                    const auto& error = blocker == validation.errors.end() ? validation.errors.front() : *blocker;
                    reason = error.code + ": " + error.message;
                } else if (const auto owner = owners.find({file, package});
                           !declared.empty() && (owner == owners.end() || declared != owner->second)) {
                    reason = "source package differs from trace symbols";
                }
                if (!reason.empty()) result.ok = false;
                edits.push_back(result.edits.size());
                result.edits.push_back({file, source.line_col(start->offset).line, package, before, after,
                    false, std::move(reason)});
                patches.push_back({start->offset, prefix, target->second});
            }
            for (const auto& [package, make_lazy] : targets)
                if (!matched.contains(package)) blocked(file, package, "import is absent from project source");
            if (patches.empty() || !validation.ok) continue;

            auto updated = text;
            for (const auto& patch : patches | std::views::reverse)
                updated.replace(patch.offset, patch.length, patch.make_lazy ? "lazy " : "");
            const SourceFile candidate(file, updated);
            DiagEngine format_diagnostics;
            const auto formatted = Formatter::format(candidate, format_diagnostics);
            // Keep the token patch so import diffs are exact and existing
            // whitespace, ordering and comment placement survive unchanged.
            if (!parses(candidate) || !formatted || !parses(SourceFile(file, *formatted)))
                invalid("rewritten file failed Keel parser or formatter checks");
            staged.emplace(file, StagedSource{std::move(path), std::move(text), std::move(updated), std::move(edits)});
        } catch (const std::exception& error) {
            if (result.edits.size() == first_edit) {
                for (const auto& [package, mode] : targets) blocked(file, package, error.what());
            } else {
                result.ok = false;
                for (size_t i = first_edit; i < result.edits.size(); ++i)
                    if (result.edits[i].blocked_reason.empty()) result.edits[i].blocked_reason = error.what();
            }
        }
    }
    if (result.ok && !staged.empty()) {
        // When the compiler supplies a source snapshot, check all recorded
        // files: a changed caller outside the edit set can invalidate E0920.
        for (const auto& [file, hash] : symbols.source_hashes) {
            try {
                if (blake3_hex(read_source(resolve_source(root, file))) != hash)
                    invalid("project source changed since trace symbols were generated");
            } catch (const std::exception& error) {
                blocked(file, {}, error.what());
            }
        }
    }
    WasmSplitSources candidates;
    if (result.ok && !staged.empty()) {
        for (const auto& [file, source] : staged) candidates.emplace(file, source.after);
        std::string reason;
        try {
            reason = verify_sources ? verify_sources(candidates) : "Stage-1 source verifier is unavailable";
        } catch (const std::exception& error) {
            reason = error.what();
        }
        if (!reason.empty()) {
            result.ok = false;
            for (auto& edit : result.edits) edit.blocked_reason = reason;
        }
    }
    if (!result.ok) {
        for (auto& edit : result.edits)
            if (edit.blocked_reason.empty()) edit.blocked_reason = "another edit or plan precondition failed";
        return result;
    }
    if (preview_sources)
        preview_sources->merge(candidates);
    if (dry_run) return result;
    auto next = staged.cbegin();
    for (; next != staged.cend(); ++next) {
        const auto& [file, source] = *next;
        try {
            replace_source(root, file, source.path, source.before, source.after);
            for (const auto index : source.edits) result.edits[index].applied = true;
        } catch (const std::exception& error) {
            result.ok = false;
            for (const auto index : source.edits) result.edits[index].blocked_reason = error.what();
            break;
        }
    }
    if (!result.ok) {
        for (auto previous = std::make_reverse_iterator(next); previous != staged.crend(); ++previous) {
            const auto& [file, source] = *previous;
            try {
                replace_source(root, file, source.path, source.after, source.before);
                for (const auto index : source.edits) {
                    auto& edit = result.edits[index];
                    edit.applied = false;
                    edit.blocked_reason = "restored after a later source write failed";
                }
            } catch (const std::exception& error) {
                for (const auto index : source.edits)
                    result.edits[index].blocked_reason = std::string("could not restore source: ") + error.what();
            }
        }
        for (auto& edit : result.edits)
            if (edit.blocked_reason.empty()) edit.blocked_reason = "an earlier source write failed";
    }
    return result;
}

}  // namespace keel::build
