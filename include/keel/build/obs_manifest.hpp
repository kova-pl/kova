#pragma once

#include "keel/build/global_cache.hpp"
#include "keel/common/sha256.hpp"
#include "keel/common/json.hpp"

#include <algorithm>
#include <cmath>
#include <cstdint>
#include <locale>
#include <map>
#include <optional>
#include <set>
#include <span>
#include <sstream>
#include <stdexcept>
#include <string>
#include <string_view>
#include <tuple>
#include <vector>

namespace keel::build {

namespace obs_detail {

using common::Json;
using common::JsonReader;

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
            << ",\"stackful_fallbacks\":" << std::ranges::count(sites, true, &ObsSite::stackful_fallback)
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

struct ObsHotSite {
    std::uint32_t site_id = 0;
    std::string symbol;
    // Retain the JSON number's spelling so large counters keep their precision.
    std::string cost;
    std::vector<std::string> call_path;
    std::string candidate_fix;
    std::string verify_cmd;
};

struct ObsProfileReport {
    std::string build_id;
    std::string metric;
    std::vector<ObsHotSite> hot_sites;

    [[nodiscard]] static ObsProfileReport from_json(std::string_view text) {
        using namespace obs_detail;
        const auto root = JsonReader(text).read();
        ObsProfileReport report{string(root, "build_id"), string(root, "metric"), {}};
        std::set<std::uint32_t> ids;
        for (const auto& item : array(root, "hot_sites")) {
            const auto id = number<std::uint32_t>(item, "site_id");
            if (!ids.insert(id).second) invalid("duplicate hot site_id");
            const auto cost = number<double>(item, "cost");
            if (!std::isfinite(cost) || cost < 0) invalid("cost");
            report.hot_sites.push_back({id, string(item, "symbol"), std::string(item.at("cost").source),
                strings(item, "call_path"), string(item, "candidate_fix", true),
                string(item, "verify_cmd", true)});
        }
        return report;
    }
};

struct GovAck {
    std::string ack_id;
    std::string author;
    std::string reason;
    // An exact baseline path or "<bmeta path>:<package>::<symbol>".
    std::string scope;
    std::int64_t expires_epoch = 0;
    std::string diff_sha256;
    bool ack_all = false;
};

struct GovArtifactChange {
    std::string path;
    std::optional<std::string_view> before;
    std::optional<std::string_view> after;
};

struct TrapHandlerPath {
    std::string_view symbol;
    std::string_view decision;
    // Produced from reachable HIR paths. An unknown lock state may be held.
    std::optional<bool> holding_shared_lock;
    // Diagnostic fields retained by the handler or forwarded to its sink.
    std::vector<std::string> preserved_trap_fields;
};

struct GovFixtureEvidence {
    std::string_view fixture;
    std::string_view protected_manifest;
    std::string_view observed_manifest;
};

struct GovCheckInput {
    // CI provides the exact reviewed diff and its corresponding snapshots.
    std::string_view diff;
    std::int64_t now_epoch = 0;
    std::span<const GovArtifactChange> artifacts;
    std::span<const TrapHandlerPath> trap_paths;
    std::span<const GovFixtureEvidence> fixtures;
    // The CI review system authenticates these records and supplies them
    // independently of the proposed change.
    std::span<const GovAck> trusted_human_acks;
    bool ack_all = false;
};

struct GovFinding {
    std::string code;
    std::string scope;
    std::string message;
};

namespace obs_detail {

inline bool sha256_hex(std::string_view value) {
    return value.size() == 64 && std::ranges::all_of(value, [](char ch) {
        return (ch >= '0' && ch <= '9') || (ch >= 'a' && ch <= 'f');
    });
}

inline bool nonblank(std::string_view text) {
    return text.find_first_not_of(" \r\n\t") != text.npos;
}

inline std::set<std::string> baseline_ids(const Json& root) {
    if (number<unsigned>(root, "schema_version") != 1) invalid("baseline schema_version");
    std::set<std::string> ids;
    for (const auto& item : array(root, "entries"))
        if (!ids.insert(string(item, "id")).second) invalid("duplicate baseline id");
    return ids;
}

inline bool perf_lock_relaxed(const KeelPerfLock& before, const KeelPerfLock& after) {
    std::set<std::pair<std::string, std::string>> prohibitions;
    for (const auto& rule : after.forbid_effects)
        for (const auto& effect : rule.forbid) prohibitions.emplace(rule.symbol, effect);
    for (const auto& rule : before.forbid_effects)
        for (const auto& effect : rule.forbid)
            if (!prohibitions.contains({rule.symbol, effect})) return true;

    for (const auto& old : before.frame_budgets) {
        const auto current = std::ranges::find_if(after.frame_budgets, [&](const auto& rule) {
            return old.key() == rule.key();
        });
        if (current == after.frame_budgets.end() ||
            current->max_coro_frame_bytes > old.max_coro_frame_bytes ||
            current->coro_frame_includes_header_align != old.coro_frame_includes_header_align ||
            (old.require_zero_stackful_fallbacks && !current->require_zero_stackful_fallbacks)) return true;
    }
    return false;
}

inline bool json_equal(const Json& left, const Json& right) {
    if (left.value.index() != right.value.index()) return false;
    if (const auto* items = std::get_if<Json::Array>(&left.value))
        return std::ranges::equal(*items, std::get<Json::Array>(right.value), json_equal);
    if (const auto* items = std::get_if<Json::Object>(&left.value))
        return std::ranges::equal(*items, std::get<Json::Object>(right.value),
            [](const auto& a, const auto& b) { return a.first == b.first && json_equal(a.second, b.second); });
    if (const auto* str = std::get_if<std::string>(&left.value))
        return *str == std::get<std::string>(right.value);
    if (const auto* flag = std::get_if<bool>(&left.value))
        return *flag == std::get<bool>(right.value);
    if (const auto* num = std::get_if<Json::Number>(&left.value))
        return num->text == std::get<Json::Number>(right.value).text;
    return true;
}

enum class Threshold { unspecified, maximum, minimum };

inline Threshold threshold_kind(std::string_view key, bool inside_thresholds) {
    if (key == "min" || key.starts_with("min_")) return Threshold::minimum;
    if (inside_thresholds || key == "max" || key.starts_with("max_")) return Threshold::maximum;
    return Threshold::unspecified;
}

inline bool threshold_tightened(const Json& before, const Json& after, Threshold bound) {
    const auto tightened = [&](auto old_value, auto new_value) {
        return bound == Threshold::maximum ? new_value < old_value : new_value > old_value;
    };
    const auto old_integer = before.number<std::uint64_t>();
    const auto new_integer = after.number<std::uint64_t>();
    if (old_integer && new_integer) return tightened(*old_integer, *new_integer);
    const auto old_number = before.number<double>();
    const auto new_number = after.number<double>();
    // A strict comparison keeps rounding or an out-of-range number from
    // silently accepting changes whose direction we cannot establish.
    return old_number && new_number && tightened(*old_number, *new_number);
}

// Bench threshold maps use upper limits by default. Explicit min/max keys
// work in nested records as well. Unclassified changes require review.
inline bool bench_relaxed(const Json& before, const Json& after,
                          Threshold bound = Threshold::unspecified, bool inside_thresholds = false) {
    if (json_equal(before, after)) return false;
    if (bound != Threshold::unspecified && std::holds_alternative<Json::Number>(before.value))
        return !threshold_tightened(before, after, bound);
    const auto* old_fields = std::get_if<Json::Object>(&before.value);
    const auto* new_fields = std::get_if<Json::Object>(&after.value);
    if (!old_fields || !new_fields) return true;
    for (const auto& [key, old_value] : *old_fields) {
        const auto current = new_fields->find(key);
        if (current == new_fields->end() ||
            bench_relaxed(old_value, current->second, threshold_kind(key, inside_thresholds),
                          inside_thresholds || key == "thresholds")) return true;
    }
    for (const auto& [key, value] : *new_fields) {
        if (!old_fields->contains(key) &&
            (threshold_kind(key, inside_thresholds) == Threshold::unspecified ||
             !std::holds_alternative<Json::Number>(value.value))) return true;
    }
    return false;
}

inline bool baseline_relaxed(const GovArtifactChange& change, std::string_view name) {
    if (name == "keel.perf-lock.json") {
        const auto old_lock = change.before ? KeelPerfLock::from_json(*change.before) : KeelPerfLock{};
        const auto new_lock = change.after ? KeelPerfLock::from_json(*change.after) : KeelPerfLock{};
        return perf_lock_relaxed(old_lock, new_lock);
    }
    const auto old_json = change.before ? JsonReader(*change.before).read() : Json{};
    const auto new_json = change.after ? JsonReader(*change.after).read() : Json{};
    if (name == "keel.baseline.json") {
        const auto old_ids = change.before ? baseline_ids(old_json) : std::set<std::string>{};
        const auto new_ids = change.after ? baseline_ids(new_json) : std::set<std::string>{};
        if (!std::ranges::includes(old_ids, new_ids)) return true;
        const auto configuration = [](Json root) {
            if (auto* fields = std::get_if<Json::Object>(&root.value)) {
                fields->erase("entries");
                fields->erase("schema_version");
            } else {
                root.value = Json::Object{};
            }
            return root;
        };
        return bench_relaxed(configuration(old_json), configuration(new_json));
    }
    if ((change.before && !std::holds_alternative<Json::Object>(old_json.value)) ||
        (change.after && !std::holds_alternative<Json::Object>(new_json.value))) invalid("bench baseline");
    return change.before && (!change.after || bench_relaxed(old_json, new_json));
}

// Effect bits in the bmeta v1 wire format.
inline constexpr unsigned kNoSuspend = 0x01;
inline constexpr unsigned kNoAlloc = 0x02;
inline constexpr unsigned kPure = 0x04;

inline std::map<std::string, unsigned> public_effect_masks(std::optional<std::string_view> bmeta) {
    std::map<std::string, unsigned> result;
    if (!bmeta) return result;
    const auto root = JsonReader(*bmeta).read();
    if (number<unsigned>(root, "version") != 1) invalid("bmeta version");
    const auto& summary = root.at("summary");
    const auto prefix = string(summary, "package", true) + "::";
    const auto add = [&](const Json::Array& functions, const std::string& owner) {
        for (const auto& fn : functions) {
            const auto mask = number<unsigned>(fn, "effect_mask");
            if (!result.emplace(owner + string(fn, "name"), mask).second)
                invalid("duplicate public symbol");
        }
    };
    add(array(summary, "fns"), prefix);
    if (!summary.at("methods").source.empty()) add(array(summary, "methods"), prefix);
    if (!summary.at("traits").source.empty()) for (const auto& trait : array(summary, "traits"))
        add(array(trait, "methods"), prefix + string(trait, "name") + ".");
    return result;
}

struct FixtureManifest {
    std::string semantic_output_sha256;
    std::map<std::string, std::uint64_t> expected_error_buckets;
    bool cancel_delivery_verified;
    bool test_domain_audit_clean;

    bool operator==(const FixtureManifest&) const = default;

    static FixtureManifest from_json(std::string_view text) {
        const auto root = JsonReader(text).read();
        FixtureManifest manifest{string(root, "semantic_output_sha256"), {},
            boolean(root, "cancel_delivery_verified"), boolean(root, "test_domain_audit_clean")};
        if (!sha256_hex(manifest.semantic_output_sha256)) invalid("semantic_output_sha256");
        const auto* buckets = std::get_if<Json::Object>(&root.at("expected_error_buckets").value);
        if (!buckets) invalid("expected_error_buckets");
        for (const auto& [name, item] : *buckets) {
            const auto count = item.number<std::uint64_t>();
            if (name.empty() || !count) invalid("expected_error_buckets");
            manifest.expected_error_buckets.emplace(name, *count);
        }
        return manifest;
    }
};

}  // namespace obs_detail

[[nodiscard]] inline std::vector<GovFinding> check_ci_governance(const GovCheckInput& input) {
    using namespace obs_detail;
    std::vector<GovFinding> findings;
    const bool ack_all = input.ack_all || std::ranges::any_of(input.trusted_human_acks, &GovAck::ack_all);
    if (ack_all) findings.push_back({"E1901", "--ack-all", "blanket acknowledgement is prohibited in CI"});
    const auto diff_hash = !ack_all && !input.diff.empty() && !input.trusted_human_acks.empty()
        ? common::sha256_hex(input.diff) : std::string{};
    const auto acknowledged = [&](std::string_view scope) {
        return !diff_hash.empty() && std::ranges::any_of(input.trusted_human_acks, [&](const GovAck& ack) {
            return nonblank(ack.ack_id) && nonblank(ack.author) && nonblank(ack.reason) &&
                ack.scope == scope && ack.expires_epoch > input.now_epoch && ack.diff_sha256 == diff_hash;
        });
    };
    for (const auto& change : input.artifacts) {
        const auto name = std::string_view(change.path).substr(change.path.find_last_of("/\\") + 1);
        if (name == "keel.baseline.json" || name == "keel.bench.baseline.json" ||
            name == "keel.perf-lock.json") {
            try {
                if (baseline_relaxed(change, name) && !acknowledged(change.path))
                    findings.push_back({"E1901", change.path, "baseline relaxation requires a bound human acknowledgement"});
            } catch (const std::runtime_error& error) {
                findings.push_back({"E1901", change.path, error.what()});
            }
        } else if (name.ends_with(".bmeta") || name.ends_with(".bmeta.json")) {
            try {
                const auto old_masks = public_effect_masks(change.before);
                const auto new_masks = public_effect_masks(change.after);
                for (const auto& [symbol, old] : old_masks) {
                    const auto current = new_masks.find(symbol);
                    const auto mask = current == new_masks.end() ? 0u : current->second;
                    constexpr auto guarantees = kNoAlloc | kNoSuspend | kPure;
                    const auto removed = old & ~mask & guarantees;
                    const auto scope = change.path + ":" + symbol;
                    if (removed == 0 || acknowledged(scope)) continue;
                    std::string message = "public contract lost";
                    if (removed & kNoAlloc) message += " @no_alloc";
                    if (removed & kNoSuspend) message += " @no_suspend";
                    if (removed & kPure) message += " @pure";
                    findings.push_back({"E1904", scope, std::move(message)});
                }
            } catch (const std::runtime_error& error) {
                findings.push_back({"E1904", change.path, error.what()});
            }
        }
    }
    for (const auto& path : input.trap_paths) {
        if (path.decision == "IsolateTask" && path.holding_shared_lock != false)
            findings.push_back({"E1902", std::string(path.symbol), "recovery can run while holding a shared lock"});
        for (const auto field : {"kind", "message", "pcs", "pc_count", "holding_shared_lock"})
            if (std::ranges::find(path.preserved_trap_fields, field) == path.preserved_trap_fields.end())
                findings.push_back({"E1902", std::string(path.symbol), std::string("TrapInfo drops ") + field});
    }
    for (const auto& evidence : input.fixtures) {
        try {
            const auto expected = FixtureManifest::from_json(evidence.protected_manifest);
            const auto actual = FixtureManifest::from_json(evidence.observed_manifest);
            if (expected != actual || !actual.cancel_delivery_verified || !actual.test_domain_audit_clean)
                findings.push_back({"E1903", std::string(evidence.fixture), "fixture output, error buckets, cancellation, or domain audit changed"});
        } catch (const std::runtime_error& error) {
            findings.push_back({"E1903", std::string(evidence.fixture), error.what()});
        }
    }
    return findings;
}

}  // namespace keel::build
