#pragma once

#include "keel/build/global_cache.hpp"
#include "keel/sema/json.hpp"

#include <algorithm>
#include <cstdint>
#include <locale>
#include <optional>
#include <set>
#include <sstream>
#include <stdexcept>
#include <string>
#include <string_view>
#include <tuple>
#include <vector>

namespace keel::build {

namespace obs_detail {

using sema::Json;
using sema::JsonReader;

[[noreturn]] inline void invalid(std::string_view field) {
    throw std::runtime_error("invalid or missing " + std::string(field));
}

inline const Json::Array& array(const Json& value, std::string_view field) {
    if (const auto* items = std::get_if<Json::Array>(&value.at(field).value)) return *items;
    invalid(field);
}

inline std::string string(const Json& value, std::string_view field, bool allow_empty = false) {
    if (const auto* text = std::get_if<std::string>(&value.at(field).value);
        text && (allow_empty || !text->empty())) return *text;
    invalid(field);
}

inline std::vector<std::string> strings(const Json& value, std::string_view field) {
    std::vector<std::string> result;
    for (const auto& item : array(value, field)) {
        if (const auto* text = std::get_if<std::string>(&item.value)) result.push_back(*text);
        else invalid(field);
    }
    return result;
}

template<class T>
inline T number(const Json& value, std::string_view field) {
    if (const auto parsed = value.at(field).template number<T>()) return *parsed;
    invalid(field);
}

inline bool boolean(const Json& value, std::string_view field) {
    if (const auto* flag = std::get_if<bool>(&value.at(field).value)) return *flag;
    invalid(field);
}

inline std::string quote(std::string_view text) {
    std::string result = "\"";
    constexpr char hex[] = "0123456789abcdef";
    for (const unsigned char ch : text) {
        switch (ch) {
            case '"': result += "\\\""; break;
            case '\\': result += "\\\\"; break;
            case '\b': result += "\\b"; break;
            case '\f': result += "\\f"; break;
            case '\n': result += "\\n"; break;
            case '\r': result += "\\r"; break;
            case '\t': result += "\\t"; break;
            default:
                if (ch < 0x20) {
                    result += "\\u00";
                    result += hex[ch >> 4];
                    result += hex[ch & 0xf];
                } else {
                    result += static_cast<char>(ch);
                }
        }
    }
    return result + '"';
}

inline void write_strings(std::ostream& out, const std::vector<std::string>& values) {
    out << '[';
    bool first = true;
    for (const auto& value : values) {
        if (!first) out << ',';
        first = false;
        out << quote(value);
    }
    out << ']';
}

inline bool virtual_path(std::string_view path) {
    if (!(path.starts_with("/keel-pkg/") || path.starts_with("/keel-ws/")) ||
        path.find('\\') != path.npos || path.find('\0') != path.npos) return false;
    path.remove_prefix(1);
    while (!path.empty()) {
        const auto slash = path.find('/');
        const auto component = path.substr(0, slash);
        if (component.empty() || component == "." || component == "..") return false;
        if (slash == path.npos) return true;
        path.remove_prefix(slash + 1);
    }
    return false;
}

}  // namespace obs_detail

struct ObsSite {
    std::uint32_t site_id = 0;
    unsigned tier = 0;
    std::string symbol;
    std::string virtual_file;
    std::uint32_t line = 0;
    std::string generic_specialization;
    std::optional<std::uint32_t> coro_resume_point;
    std::string inlined_into;
    std::string elided_reason;
    // Field positions are used by sensitive_mask and must retain their order.
    std::vector<std::string> allowed_fields;
    std::uint64_t sensitive_mask = 0;
    std::optional<std::uint64_t> coro_frame_bytes;
    std::optional<bool> coro_frame_includes_header_align;
    bool stackful_fallback = false;

    void set_source_file(std::string_view file, const PathVirtualizer& paths) {
        auto path = paths.virtualize(file);
        if (!obs_detail::virtual_path(path)) obs_detail::invalid("virtual_file");
        virtual_file = std::move(path);
    }

    bool operator==(const ObsSite&) const = default;
};

struct ObsManifest {
    static constexpr std::string_view schema = "keel.obs-manifest.v1";
    std::string build_id;
    std::string target;
    std::string anchor_mode = "explicit";
    std::vector<ObsSite> sites;

    [[nodiscard]] std::string to_json() const {
        using namespace obs_detail;
        validate();
        std::vector<const ObsSite*> ordered;
        for (const auto& site : sites) ordered.push_back(&site);
        std::ranges::sort(ordered, {}, &ObsSite::site_id);
        std::ostringstream out;
        out.imbue(std::locale::classic());
        out << "{\"schema\":" << quote(schema) << ",\"build_id\":" << quote(build_id)
            << ",\"target\":" << quote(target) << ",\"anchor_mode\":" << quote(anchor_mode)
            << ",\"sites\":[";
        bool first = true;
        for (const auto* site : ordered) {
            if (!first) out << ',';
            first = false;
            out << "{\"site_id\":" << site->site_id << ",\"tier\":" << site->tier
                << ",\"symbol\":" << quote(site->symbol)
                << ",\"virtual_file\":" << quote(site->virtual_file) << ",\"line\":" << site->line
                << ",\"generic_specialization\":" << quote(site->generic_specialization)
                << ",\"coro_resume_point\":"
                << (site->coro_resume_point ? std::to_string(*site->coro_resume_point) : "null")
                << ",\"inlined_into\":" << quote(site->inlined_into)
                << ",\"elided_reason\":" << quote(site->elided_reason)
                << ",\"allowed_fields\":";
            write_strings(out, site->allowed_fields);
            out << ",\"sensitive_mask\":" << site->sensitive_mask << ",\"coro_frame_bytes\":"
                << (site->coro_frame_bytes ? std::to_string(*site->coro_frame_bytes) : "null")
                << ",\"coro_frame_includes_header_align\":";
            if (site->coro_frame_includes_header_align)
                out << (*site->coro_frame_includes_header_align ? "true" : "false");
            else out << "null";
            out << ",\"stackful_fallback\":" << (site->stackful_fallback ? "true" : "false") << '}';
        }
        out << "]}";
        return out.str();
    }

    [[nodiscard]] static ObsManifest from_json(std::string_view text) {
        using namespace obs_detail;
        const auto root = JsonReader(text).read();
        if (string(root, "schema") != schema) invalid("manifest schema");
        ObsManifest manifest;
        manifest.build_id = string(root, "build_id");
        manifest.target = string(root, "target");
        manifest.anchor_mode = string(root, "anchor_mode");
        for (const auto& item : array(root, "sites")) {
            ObsSite site;
            site.site_id = number<std::uint32_t>(item, "site_id");
            site.tier = number<unsigned>(item, "tier");
            site.symbol = string(item, "symbol");
            site.virtual_file = string(item, "virtual_file");
            site.line = number<std::uint32_t>(item, "line");
            site.generic_specialization = string(item, "generic_specialization", true);
            if (!std::holds_alternative<std::monostate>(item.at("coro_resume_point").value))
                site.coro_resume_point = number<std::uint32_t>(item, "coro_resume_point");
            site.inlined_into = string(item, "inlined_into", true);
            site.elided_reason = string(item, "elided_reason", true);
            site.allowed_fields = strings(item, "allowed_fields");
            site.sensitive_mask = number<std::uint64_t>(item, "sensitive_mask");
            if (!std::holds_alternative<std::monostate>(item.at("coro_frame_bytes").value))
                site.coro_frame_bytes = number<std::uint64_t>(item, "coro_frame_bytes");
            if (!std::holds_alternative<std::monostate>(item.at("coro_frame_includes_header_align").value))
                site.coro_frame_includes_header_align = boolean(item, "coro_frame_includes_header_align");
            site.stackful_fallback = boolean(item, "stackful_fallback");
            manifest.sites.push_back(std::move(site));
        }
        manifest.validate();
        return manifest;
    }

private:
    void validate() const {
        using namespace obs_detail;
        if (build_id.empty() || target.empty()) invalid("manifest build_id or target");
        if (anchor_mode != "explicit" && anchor_mode != "service-boundaries") invalid("anchor_mode");
        std::set<std::uint32_t> ids;
        for (const auto& site : sites) {
            if (!ids.insert(site.site_id).second) invalid("duplicate site_id");
            if (site.symbol.empty() || site.tier > 2) invalid("site symbol or tier");
            if (!virtual_path(site.virtual_file)) invalid("virtual_file");
        }
    }
};

struct PerfEffectRule {
    std::string symbol;
    std::vector<std::string> forbid;
};

struct PerfFrameRule {
    std::string symbol;
    std::string target;
    std::string opt_mode;
    std::uint64_t max_coro_frame_bytes = 0;
    bool require_zero_stackful_fallbacks = false;
    std::string generic_specialization;
    bool coro_frame_includes_header_align = true;

    auto key() const { return std::tie(symbol, target, opt_mode, generic_specialization); }
};

struct PerfEffectCheck {
    std::string symbol;
    std::string effect;
    // Unknown semantic evidence cannot satisfy a prohibition.
    std::optional<bool> observed;

    [[nodiscard]] bool passed() const { return observed == false; }
};

struct PerfFrameCheck {
    std::string symbol;
    std::string status;
    std::optional<std::uint32_t> site_id;
    std::optional<std::uint64_t> coro_frame_bytes;
    std::optional<bool> coro_frame_includes_header_align;
    bool passed = false;
};

namespace obs_detail {

inline std::string_view effect_field(std::string_view effect) {
    if (effect == "alloc") return "may_allocate";
    if (effect == "suspend") return "may_suspend";
    if (effect == "evacuate") return "may_evacuate";
    if (effect == "cold_err") return "may_cold_err";
    invalid("forbidden effect");
}

}  // namespace obs_detail

// Public annotations and runtime benchmarks are enforced at their existing stages.
// This sidecar provides the internal HIR and post-CoroSplit checks.
struct KeelPerfLock {
    static constexpr std::string_view schema = "keel.perf-lock.v1";
    std::vector<PerfEffectRule> forbid_effects;
    std::vector<PerfFrameRule> frame_budgets;

    [[nodiscard]] static KeelPerfLock from_json(std::string_view text) {
        using namespace obs_detail;
        const auto root = JsonReader(text).read();
        if (string(root, "schema") != schema) invalid("perf-lock schema");
        KeelPerfLock lock;
        for (const auto& item : array(root, "forbid_effects")) {
            PerfEffectRule rule{string(item, "symbol"), strings(item, "forbid")};
            for (const auto& effect : rule.forbid) (void)effect_field(effect);
            lock.forbid_effects.push_back(std::move(rule));
        }
        for (const auto& item : array(root, "frame_budgets")) {
            PerfFrameRule rule;
            rule.symbol = string(item, "symbol");
            rule.target = string(item, "target");
            rule.opt_mode = string(item, "opt_mode");
            rule.max_coro_frame_bytes = number<std::uint64_t>(item, "max_coro_frame_bytes");
            rule.require_zero_stackful_fallbacks = boolean(item, "require_zero_stackful_fallbacks");
            if (!item.at("generic_specialization").source.empty())
                rule.generic_specialization = string(item, "generic_specialization", true);
            if (!item.at("coro_frame_includes_header_align").source.empty())
                rule.coro_frame_includes_header_align = boolean(item, "coro_frame_includes_header_align");
            if (std::ranges::any_of(lock.frame_budgets, [&](const auto& existing) {
                    return existing.key() == rule.key();
                })) invalid("duplicate frame budget");
            lock.frame_budgets.push_back(std::move(rule));
        }
        return lock;
    }

    [[nodiscard]] std::vector<PerfEffectCheck> check_effects(std::string_view sema_json) const {
        using namespace obs_detail;
        const auto root = JsonReader(sema_json).read();
        std::vector<PerfEffectCheck> results;
        for (const auto& rule : forbid_effects) {
            for (const auto& effect : rule.forbid) {
                const auto field = effect_field(effect);
                bool present = false;
                bool unknown = false;
                bool observed = false;
                for (const auto& facts : root.at("inferred_effects").items()) {
                    if (facts.at("function").text() != rule.symbol) continue;
                    present = true;
                    if (const auto* flag = std::get_if<bool>(&facts.at(field).value)) observed |= *flag;
                    else unknown = true;
                }
                results.push_back({rule.symbol, effect,
                                   observed || (present && !unknown) ? std::optional(observed) : std::nullopt});
            }
        }
        return results;
    }

    // target and opt_mode describe the verified build configuration.
    [[nodiscard]] std::vector<PerfFrameCheck> check_frames(const ObsManifest& manifest,
                                                          std::string_view target,
                                                          std::string_view opt_mode) const {
        std::vector<PerfFrameCheck> results;
        for (const auto& rule : frame_budgets) {
            if (rule.target != target || rule.opt_mode != opt_mode) continue;
            const auto start = results.size();
            if (manifest.target == target) for (const auto& site : manifest.sites) {
                if (site.symbol != rule.symbol ||
                    (!rule.generic_specialization.empty() &&
                     site.generic_specialization != rule.generic_specialization)) continue;
                if (!site.coro_frame_bytes && !site.coro_resume_point &&
                    !site.stackful_fallback && site.elided_reason.empty()) continue;
                PerfFrameCheck result{rule.symbol, "missing_mapping", site.site_id,
                    site.coro_frame_bytes, site.coro_frame_includes_header_align, false};
                if (site.stackful_fallback) {
                    result.status = "fallback";
                    result.passed = !rule.require_zero_stackful_fallbacks && !site.coro_frame_bytes;
                } else if (!site.elided_reason.empty() && !site.coro_frame_bytes) {
                    result.status = "elided";
                    result.passed = true;
                } else if (site.coro_frame_bytes &&
                           site.coro_frame_includes_header_align == rule.coro_frame_includes_header_align) {
                    result.passed = *site.coro_frame_bytes <= rule.max_coro_frame_bytes;
                    result.status = result.passed ? "ok" : "exceeded";
                }
                results.push_back(std::move(result));
            }
            if (start == results.size())
                results.push_back({rule.symbol, "missing_mapping", {}, {}, {}, false});
        }
        return results;
    }
};

}  // namespace keel::build
