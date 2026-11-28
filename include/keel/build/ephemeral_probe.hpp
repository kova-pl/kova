#pragma once

#include "keel/build/registry.hpp"
#include "keel/common/json.hpp"

#include <algorithm>
#include <array>
#include <charconv>
#include <cstdint>
#include <filesystem>
#include <fstream>
#include <limits>
#include <map>
#include <optional>
#include <random>
#include <span>
#include <string>
#include <string_view>
#include <tuple>
#include <utility>
#include <vector>

namespace keel::build {

inline constexpr unsigned ephemeral_probe_max_hits = 1024;
inline constexpr unsigned ephemeral_probe_max_fields = 16;
inline constexpr unsigned ephemeral_probe_max_ops = 32;

enum class ProbeOp { field, integer, boolean, eq, ne, lt, le, gt, ge, logical_and, logical_or, logical_not };

struct ProbePredicateNode {
    ProbeOp op;
    unsigned left = 0;
    unsigned right = 0;
    std::int64_t value = 0;
    std::string field;
};

namespace ephemeral_probe_detail {
class Parser;
}

class EphemeralProbeSpec {
public:
    [[nodiscard]] const std::string& target() const { return target_; }
    [[nodiscard]] std::span<const ProbePredicateNode> predicate() const { return predicate_; }
    [[nodiscard]] std::span<const std::string> capture() const { return capture_; }
    [[nodiscard]] unsigned max_hits() const { return max_hits_; }
    [[nodiscard]] std::string canonical() const;

private:
    EphemeralProbeSpec() = default;
    friend class ephemeral_probe_detail::Parser;
    std::string target_; // Dotted spelling used by Stage-1 qualified_name.
    std::vector<ProbePredicateNode> predicate_; // Postorder, with the root last.
    std::vector<std::string> capture_;
    unsigned max_hits_ = 16;
};

namespace ephemeral_probe_detail {

using namespace std::string_view_literals;

inline constexpr std::array comparisons{
    std::pair{"=="sv, ProbeOp::eq}, std::pair{"!="sv, ProbeOp::ne},
    std::pair{"<="sv, ProbeOp::le}, std::pair{">="sv, ProbeOp::ge},
    std::pair{"<"sv, ProbeOp::lt}, std::pair{">"sv, ProbeOp::gt},
};

inline bool digit(char ch) { return ch >= '0' && ch <= '9'; }
inline bool ident_start(char ch) {
    return (ch >= 'a' && ch <= 'z') || (ch >= 'A' && ch <= 'Z') || ch == '_';
}
inline bool ident_char(char ch) { return ident_start(ch) || digit(ch); }

class Parser {
public:
    explicit Parser(std::string_view input) : input_(input) {}

    std::optional<EphemeralProbeSpec> parse() {
        if (input_.size() > 4096 || !word("at")) return {};
        spec_.target_ = identifier();
        if (spec_.target_.empty() || !separator()) return {};
        do {
            const auto part = identifier();
            if (part.empty()) return {};
            spec_.target_ += '.';
            spec_.target_ += part;
        } while (separator());

        if (word("when") && !logical_or(0)) return {};
        if (!word("capture") || !take("{")) return {};
        if (!take("}")) {
            do {
                const auto name = identifier();
                if (name.empty() || spec_.capture_.size() == ephemeral_probe_max_fields ||
                    std::ranges::find(spec_.capture_, name) != spec_.capture_.end()) return {};
                spec_.capture_.emplace_back(name);
            } while (take(","));
            if (!take("}")) return {};
        }
        if (word("max_hits")) {
            if (!take("=")) return {};
            unsigned hits = 0;
            while (digit(peek())) {
                hits = std::min(ephemeral_probe_max_hits, hits * 10 + (peek() - '0'));
                input_.remove_prefix(1);
            }
            if (hits == 0) return {};
            spec_.max_hits_ = hits;
        }
        skip_space();
        if (!input_.empty()) return {};
        return std::move(spec_);
    }

private:
    std::string_view input_;
    EphemeralProbeSpec spec_;

    char peek() const { return input_.empty() ? '\0' : input_.front(); }

    void skip_space() {
        constexpr std::string_view whitespace = " \t\r\n";
        while (!input_.empty() && whitespace.find(peek()) != whitespace.npos) input_.remove_prefix(1);
    }

    bool take(std::string_view token) {
        skip_space();
        if (!input_.starts_with(token)) return false;
        input_.remove_prefix(token.size());
        return true;
    }

    bool word(std::string_view token) {
        skip_space();
        if (!input_.starts_with(token)) return false;
        if (input_.size() > token.size() && ident_char(input_[token.size()])) return false;
        input_.remove_prefix(token.size());
        return true;
    }

    bool separator() { return take("::") || take("."); }

    std::string_view identifier() {
        skip_space();
        if (!ident_start(peek())) return {};
        std::size_t size = 1;
        while (size < input_.size() && ident_char(input_[size])) ++size;
        const auto name = input_.substr(0, size);
        input_.remove_prefix(size);
        return name;
    }

    using Node = std::optional<unsigned>;

    Node append(ProbePredicateNode node) {
        if (spec_.predicate_.size() == ephemeral_probe_max_ops) return {};
        spec_.predicate_.push_back(std::move(node));
        return static_cast<unsigned>(spec_.predicate_.size() - 1);
    }

    Node logical_or(unsigned depth) {
        auto left = logical_and(depth);
        while (left && take("||")) {
            const auto right = logical_and(depth);
            if (!right) return {};
            left = append({.op = ProbeOp::logical_or, .left = *left, .right = *right});
        }
        return left;
    }

    Node logical_and(unsigned depth) {
        auto left = comparison(depth);
        while (left && take("&&")) {
            const auto right = comparison(depth);
            if (!right) return {};
            left = append({.op = ProbeOp::logical_and, .left = *left, .right = *right});
        }
        return left;
    }

    Node comparison(unsigned depth) {
        auto left = operand(depth);
        if (!left) return {};
        for (const auto& [token, op] : comparisons) {
            if (take(token)) {
                const auto right = operand(depth);
                if (!right) return {};
                return append({.op = op, .left = *left, .right = *right});
            }
        }
        return left;
    }

    Node operand(unsigned depth) {
        if (depth == ephemeral_probe_max_ops) return {};
        if (take("!")) {
            const auto value = operand(depth + 1);
            if (!value) return {};
            return append({.op = ProbeOp::logical_not, .left = *value});
        }
        if (take("(")) {
            const auto value = logical_or(depth + 1);
            if (!take(")")) return {};
            return value;
        }
        const auto name = identifier();
        if (name == "true" || name == "false") {
            return append({.op = ProbeOp::boolean, .value = name == "true"});
        }
        if (!name.empty()) return append({.op = ProbeOp::field, .field = std::string(name)});
        if (!digit(peek()) && peek() != '-') return {};
        std::int64_t value = 0;
        const auto result = std::from_chars(input_.data(), input_.data() + input_.size(), value);
        if (result.ec != std::errc{} ||
            (result.ptr != input_.data() + input_.size() && ident_char(*result.ptr))) return {};
        input_.remove_prefix(static_cast<std::size_t>(result.ptr - input_.data()));
        return append({.op = ProbeOp::integer, .value = value});
    }
};

inline std::string quote(std::string_view value) {
    std::string result = "\"";
    constexpr std::string_view hex = "0123456789abcdef";
    for (unsigned char byte : value) {
        if (byte < 32) {
            result += "\\u00";
            result += hex[byte >> 4];
            result += hex[byte & 15];
        } else {
            if (byte == '"' || byte == '\\') result += '\\';
            result += static_cast<char>(byte);
        }
    }
    return result + '"';
}

} // namespace ephemeral_probe_detail

[[nodiscard]] inline std::optional<EphemeralProbeSpec> parse_ephemeral_probe(std::string_view text) {
    return ephemeral_probe_detail::Parser(text).parse();
}

inline std::string EphemeralProbeSpec::canonical() const {
    std::string result = "at ";
    for (char ch : target_) {
        if (ch == '.') result += "::";
        else result += ch;
    }
    if (!predicate_.empty()) {
        std::array<std::string, ephemeral_probe_max_ops> expressions;
        for (std::size_t i = 0; i < predicate_.size(); ++i) {
            const auto& node = predicate_[i];
            switch (node.op) {
                case ProbeOp::field: expressions[i] = node.field; break;
                case ProbeOp::integer: expressions[i] = std::to_string(node.value); break;
                case ProbeOp::boolean: expressions[i] = node.value ? "true" : "false"; break;
                case ProbeOp::logical_not: expressions[i] = "!" + expressions[node.left]; break;
                default: {
                    std::string_view op;
                    if (node.op == ProbeOp::logical_and) op = "&&";
                    else if (node.op == ProbeOp::logical_or) op = "||";
                    else for (const auto& [token, comparison] : ephemeral_probe_detail::comparisons) {
                        if (node.op == comparison) op = token;
                    }
                    auto& expression = expressions[i];
                    expression = '(' + expressions[node.left];
                    expression += op;
                    expression += expressions[node.right] + ')';
                    break;
                }
            }
        }
        result += " when " + expressions[predicate_.size() - 1];
    }
    result += " capture {";
    for (std::size_t i = 0; i < capture_.size(); ++i) {
        if (i != 0) result += ',';
        result += capture_[i];
    }
    return result + "} max_hits=" + std::to_string(max_hits_);
}

enum class ProbeScalar { unsupported, integer, boolean };

struct ProbeFieldOrigin {
    // The qualified declaration name, before generic specialization.
    std::string type_name;
    // An empty ordinal denotes the value of the type itself (e.g. an enum tag).
    std::optional<unsigned> field_index;
};

struct ProbeField {
    std::string name;
    ProbeScalar scalar = ProbeScalar::unsupported;
    // The trusted CGU map supplies every enclosing field/type for projections
    // and any sensitivity tracked by lowering (e.g. a propagated taint).
    std::vector<ProbeFieldOrigin> origins;
    bool sensitive = false;
};

struct ProbeCguSymbol {
    std::string qualified_name;
    std::string symbol;
    std::string cgu_key;
    std::uint32_t site_id = 0; // 0 selects the source function entry for a shadow CGU.
    std::vector<ProbeField> fields;
};

struct ProbeSite {
    std::string symbol;
    std::string cgu_key;
    std::uint32_t site_id;
};

enum class ProbeStatus { ok, ambiguous, site_unavailable, denied };

class EphemeralProbeResolution {
public:
    [[nodiscard]] ProbeStatus status() const { return status_; }
    [[nodiscard]] std::span<const ProbeSite> candidates() const { return candidates_; }
    [[nodiscard]] const std::string& canonical_spec() const { return canonical_spec_; }

    [[nodiscard]] std::string json() const {
        using ephemeral_probe_detail::quote;
        std::string_view name = "site_unavailable";
        if (status_ == ProbeStatus::ok) name = "ok";
        if (status_ == ProbeStatus::ambiguous) name = "ambiguous";
        if (status_ == ProbeStatus::denied) name = "denied";
        std::string result = "{\"status\":" + quote(name) + ",\"candidates\":[";
        for (std::size_t i = 0; i < candidates_.size(); ++i) {
            if (i != 0) result += ',';
            const auto& site = candidates_[i];
            result += "{\"symbol\":" + quote(site.symbol) + ",\"cgu_key\":" + quote(site.cgu_key) +
                ",\"site_id\":" + std::to_string(site.site_id) + "}";
        }
        return result + "]}";
    }

private:
    friend EphemeralProbeResolution resolve_ephemeral_probe(
        const EphemeralProbeSpec&, std::string_view, std::span<const ProbeCguSymbol>);

    ProbeStatus status_ = ProbeStatus::site_unavailable;
    std::vector<ProbeSite> candidates_;
    std::string canonical_spec_;
};

namespace ephemeral_probe_detail {

struct SensitiveType {
    std::uint64_t mask;
    bool whole;
};
using SensitiveTypes = std::map<std::string, SensitiveType, std::less<>>;

inline ProbeScalar permitted_scalar(std::string_view name, const ProbeCguSymbol& symbol,
                                    const SensitiveTypes& types) {
    const auto field = std::ranges::find(symbol.fields, name, &ProbeField::name);
    if (field == symbol.fields.end() || field->sensitive ||
        std::ranges::find(field + 1, symbol.fields.end(), name, &ProbeField::name) != symbol.fields.end()) {
        return ProbeScalar::unsupported;
    }
    for (const auto& origin : field->origins) {
        if (origin.type_name.empty()) return ProbeScalar::unsupported;
        const auto type = types.find(origin.type_name);
        if (type == types.end()) continue;
        const auto [mask, whole] = type->second;
        if (whole || !origin.field_index || *origin.field_index >= 64 ||
            (mask & (std::uint64_t{1} << *origin.field_index)) != 0) return ProbeScalar::unsupported;
    }
    return field->scalar;
}

inline bool valid_projection(const EphemeralProbeSpec& spec, const ProbeCguSymbol& symbol,
                             const SensitiveTypes& types) {
    for (const auto& name : spec.capture()) {
        if (permitted_scalar(name, symbol, types) == ProbeScalar::unsupported) return false;
    }
    std::array<ProbeScalar, ephemeral_probe_max_ops> kind{};
    auto nodes = spec.predicate();
    for (std::size_t i = 0; i < nodes.size(); ++i) {
        const auto& node = nodes[i];
        switch (node.op) {
            case ProbeOp::field: kind[i] = permitted_scalar(node.field, symbol, types); break;
            case ProbeOp::integer: kind[i] = ProbeScalar::integer; break;
            case ProbeOp::eq: case ProbeOp::ne:
                if (kind[node.left] != kind[node.right]) return false;
                kind[i] = ProbeScalar::boolean;
                break;
            case ProbeOp::lt: case ProbeOp::le: case ProbeOp::gt: case ProbeOp::ge:
                if (kind[node.left] != ProbeScalar::integer || kind[node.right] != ProbeScalar::integer) return false;
                kind[i] = ProbeScalar::boolean;
                break;
            case ProbeOp::logical_and: case ProbeOp::logical_or:
                if (kind[node.right] != ProbeScalar::boolean) return false;
                [[fallthrough]];
            case ProbeOp::logical_not:
                if (kind[node.left] != ProbeScalar::boolean) return false;
                [[fallthrough]];
            case ProbeOp::boolean: kind[i] = ProbeScalar::boolean; break;
        }
        if (kind[i] == ProbeScalar::unsupported) return false;
    }
    return nodes.empty() || kind[nodes.size() - 1] == ProbeScalar::boolean;
}

} // namespace ephemeral_probe_detail

// The symbol map and snapshot must describe the same -O0 build. Its fields
// are the compiler's by-value whitelist, keyed by the probe's flat names.
[[nodiscard]] inline EphemeralProbeResolution resolve_ephemeral_probe(
    const EphemeralProbeSpec& spec, std::string_view sema_json, std::span<const ProbeCguSymbol> symbols) {
    using namespace ephemeral_probe_detail;
    const auto unavailable = EphemeralProbeResolution{};
    common::Json root;
    try {
        root = common::JsonReader(sema_json).read();
    } catch (const std::runtime_error&) {
        return unavailable;
    }

    const auto* masks = std::get_if<common::Json::Array>(&root.at("sensitive_types").value);
    if (!masks) return unavailable;
    for (const auto& diag : root.at("diagnostics").items()) {
        if (diag.at("severity").text() == "error") return unavailable;
    }
    SensitiveTypes types;
    for (const auto& mask : *masks) {
        auto name = mask.at("type_name").text();
        const auto bits = mask.at("sensitive_field_mask").number<std::uint64_t>();
        const auto& whole = mask.at("all_fields_sensitive");
        if (!whole.source.empty() && !std::holds_alternative<bool>(whole.value)) return unavailable;
        if (name.empty() || !bits ||
            !types.emplace(std::move(name), SensitiveType{*bits, whole.flag()}).second) {
            return unavailable;
        }
    }

    std::vector<std::uint32_t> anchor_ids;
    for (const auto& anchor : root.at("obs_anchors").items()) {
        if (anchor.at("qualified_name").text() == spec.target()) {
            if (const auto id = anchor.at("site_id").number<std::uint32_t>(); id && *id != 0) {
                anchor_ids.push_back(*id);
            }
        }
    }
    const auto source_declared = std::ranges::any_of(root.at("symbols").items(), [&](const auto& declaration) {
        return declaration.at("kind").text() == "fn" && declaration.at("qualified_name").text() == spec.target();
    });

    EphemeralProbeResolution result;
    const ProbeCguSymbol* selected = nullptr;
    for (const auto& symbol : symbols) {
        if (symbol.qualified_name != spec.target()) continue;
        // An inconsistent map must never make a multi-CGU target appear unique.
        if (symbol.symbol.empty() || symbol.cgu_key.empty() ||
            (symbol.site_id == 0 && !source_declared) ||
            (symbol.site_id != 0 && std::ranges::find(anchor_ids, symbol.site_id) == anchor_ids.end())) {
            return unavailable;
        }
        result.candidates_.push_back({symbol.symbol, symbol.cgu_key, symbol.site_id});
        selected = &symbol;
    }
    if (!selected) return unavailable;
    if (result.candidates_.size() > 1) {
        std::ranges::sort(result.candidates_, {}, [](const ProbeSite& site) {
            return std::tie(site.symbol, site.cgu_key, site.site_id);
        });
        result.status_ = ProbeStatus::ambiguous;
        return result;
    }
    if (!valid_projection(spec, *selected, types)) {
        result.candidates_.clear();
        result.status_ = ProbeStatus::denied;
        return result;
    }
    result.status_ = ProbeStatus::ok;
    result.canonical_spec_ = spec.canonical();
    return result;
}

[[nodiscard]] inline std::string ephemeral_probe_cgu_key(
    std::string_view orig_cgu_key, std::string_view canonical_probe_spec, unsigned probe_abi_rev,
    std::string_view toolchain_id) {
    std::string material;
    const auto append = [&](std::string_view field) {
        material += std::to_string(field.size()) + ':';
        material += field;
    };
    append("keel.ephemeral-probe-cgu.v1");
    append(orig_cgu_key);
    append(canonical_probe_spec);
    append(std::to_string(probe_abi_rev));
    append(toolchain_id);
    return blake3_hex(material);
}

class EphemeralProbeShadow {
public:
    static constexpr int opt_level = 0;

    [[nodiscard]] const ProbeSite& site() const { return site_; }
    [[nodiscard]] const std::string& key() const { return key_; }
    [[nodiscard]] std::filesystem::path object_path() const { return directory_ / "shadow.o"; }

    // Publish a completed object from the code generator. Stage beside the
    // destination so readers see a complete object even with concurrent writers.
    [[nodiscard]] bool store_object(std::string_view bytes) const {
        namespace fs = std::filesystem;
        if (directory_.empty() || bytes.empty() || !std::in_range<std::streamsize>(bytes.size())) return false;
        std::error_code error;
        const auto root = directory_.parent_path();
        for (const auto& dir : {root.parent_path(), root, directory_}) {
            fs::create_directory(dir, error);
            if (error || !fs::is_directory(fs::symlink_status(dir, error)) || error) return false;
        }
        std::random_device random;
        for (unsigned attempt = 0; attempt < 8; ++attempt) {
            const auto staging = directory_ / (".pending-" + std::to_string(random()));
            if (!fs::create_directory(staging, error)) {
                if (error && error != std::errc::file_exists) return false;
                continue;
            }
            const auto temp = staging / "shadow.o";
            std::ofstream stream(temp, std::ios::binary);
            stream.write(bytes.data(), static_cast<std::streamsize>(bytes.size()));
            stream.close();
            if (stream) fs::rename(temp, object_path(), error);
            const auto published = stream.good() && !error;
            if (!published) fs::remove(temp, error);
            fs::remove(staging, error);
            return published;
        }
        return false;
    }

private:
    friend std::optional<EphemeralProbeShadow> plan_ephemeral_probe_shadow(
        const std::filesystem::path&, const EphemeralProbeResolution&, unsigned, std::string_view);

    EphemeralProbeShadow(ProbeSite site, std::string key, std::filesystem::path directory)
        : site_(std::move(site)), key_(std::move(key)), directory_(std::move(directory)) {}

    ProbeSite site_;
    std::string key_;
    std::filesystem::path directory_;
};

[[nodiscard]] inline std::optional<EphemeralProbeShadow> plan_ephemeral_probe_shadow(
    const std::filesystem::path& project, const EphemeralProbeResolution& resolution,
    unsigned probe_abi_rev, std::string_view toolchain_id) {
    if (resolution.status() != ProbeStatus::ok || resolution.candidates().size() != 1 ||
        resolution.canonical_spec().empty()) return {};
    const auto& site = resolution.candidates().front();
    // Include the concrete binding in addition to the source DSL. Several
    // source anchors may resolve to different sites within the same CGU.
    auto canonical = resolution.canonical_spec() + '\n' + std::to_string(site.site_id) + '\n' + site.symbol;
    auto key = ephemeral_probe_cgu_key(site.cgu_key, canonical, probe_abi_rev, toolchain_id);
    auto directory = project / ".keel-cache" / "ephemeral-probes" / key;
    return EphemeralProbeShadow{site, std::move(key), std::move(directory)};
}

// A single owner records and drains the local ring. Each hit contains only
// scalar values already selected by the validated capture list.
template<std::size_t Capacity = 64>
class EphemeralProbeRecorder {
    static_assert(Capacity > 0);

public:
    struct Hit {
        std::uint64_t mono_ns = 0;
        unsigned size = 0;
        std::array<std::int64_t, ephemeral_probe_max_fields> values{};
    };

    explicit EphemeralProbeRecorder(unsigned max_hits = 16)
        : max_hits_(std::min(max_hits, ephemeral_probe_max_hits)) {}

    [[nodiscard]] bool record(std::uint64_t mono_ns, std::span<const std::int64_t> values) {
        if (hits_ >= max_hits_ || values.size() > ephemeral_probe_max_fields) return false;
        if (size_ == Capacity) {
            if (dropped_ != std::numeric_limits<std::uint64_t>::max()) ++dropped_;
            return false;
        }
        auto& hit = ring_[(head_ + size_) % Capacity];
        hit.mono_ns = mono_ns;
        hit.size = static_cast<unsigned>(values.size());
        std::ranges::copy(values, hit.values.begin());
        ++hits_;
        ++size_;
        return true;
    }

    [[nodiscard]] std::optional<Hit> pop() {
        if (size_ == 0) return {};
        auto hit = ring_[head_];
        head_ = (head_ + 1) % Capacity;
        --size_;
        return hit;
    }

    [[nodiscard]] std::uint64_t dropped() const { return dropped_; }

    [[nodiscard]] std::string json(std::string_view build_id,
                                   std::uint64_t start_mono_ns, std::uint64_t end_mono_ns) const {
        using ephemeral_probe_detail::quote;
        std::string result = "{\"schema_version\":1,\"build_id\":" + quote(build_id) +
            ",\"status\":" + quote(dropped_ == 0 ? "ok" : "partial") +
            ",\"coverage\":{\"window\":{\"start_mono_ns\":" + std::to_string(start_mono_ns) +
            ",\"end_mono_ns\":" + std::to_string(end_mono_ns) + "},\"shard_epochs\":[],\"dropped\":" +
            std::to_string(dropped_) + ",\"missing\":" + (dropped_ == 0 ? "[]" : "[\"history_gap\"]") +
            "},\"budget\":{},\"guardrails\":{},\"data\":{\"hits\":[";
        for (std::size_t i = 0; i < size_; ++i) {
            if (i != 0) result += ',';
            const auto& hit = ring_[(head_ + i) % Capacity];
            result += "{\"mono_ns\":" + std::to_string(hit.mono_ns) + ",\"values\":[";
            for (unsigned j = 0; j < hit.size; ++j) {
                if (j != 0) result += ',';
                result += std::to_string(hit.values[j]);
            }
            result += "]}";
        }
        return result + "],\"causal_edges\":[],\"correlated\":[]},\"cursor\":null}";
    }

private:
    std::array<Hit, Capacity> ring_{};
    unsigned max_hits_;
    unsigned hits_ = 0;
    std::size_t head_ = 0;
    std::size_t size_ = 0;
    std::uint64_t dropped_ = 0;
};

} // namespace keel::build
