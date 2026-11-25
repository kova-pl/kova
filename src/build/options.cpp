#include "keel/build/resolver.hpp"
#include "keel/build/options.hpp"

#include <algorithm>
#include <charconv>
#include <limits>
#include <sstream>
#include <stdexcept>
#include <unordered_set>
#include <unordered_map>

namespace keel::build {

bool TargetTriple::parse(const std::string& triple, TargetTriple& out) {
    size_t p1 = triple.find('-');
    if (p1 == std::string::npos) return false;
    size_t p2 = triple.find('-', p1 + 1);
    out.arch = triple.substr(0, p1);
    if (p2 == std::string::npos) {
        out.os = triple.substr(p1 + 1);
        out.abi = "gnu";
    } else {
        out.os = triple.substr(p1 + 1, p2 - p1 - 1);
        out.abi = triple.substr(p2 + 1);
    }
    return !out.arch.empty() && !out.os.empty();
}

namespace {

std::string_view type_name(const OptionValue& value) {
    constexpr std::string_view types[] = {"bool", "i64", "String", "enum"};
    return types[value.index()];
}

std::string quote_option_string(std::string_view value) {
    std::string out = "\"";
    for (char c : value) {
        switch (c) {
            case '"': out += "\\\""; break;
            case '\\': out += "\\\\"; break;
            case '\n': out += "\\n"; break;
            case '\r': out += "\\r"; break;
            case '\t': out += "\\t"; break;
            default: out += c; break;
        }
    }
    return out + '"';
}

std::string render_option(const OptionValue& value) {
    if (const auto* b = std::get_if<bool>(&value)) return *b ? "true" : "false";
    if (const auto* i = std::get_if<int64_t>(&value)) return std::to_string(*i);
    if (const auto* s = std::get_if<std::string>(&value)) return quote_option_string(*s);
    return "." + std::get<EnumOptionValue>(value).tag;
}

std::vector<const BuildOptionDef*> sorted_options(const std::vector<BuildOptionDef>& definitions) {
    std::vector<const BuildOptionDef*> ordered;
    ordered.reserve(definitions.size());
    for (const auto& definition : definitions) ordered.push_back(&definition);
    std::ranges::sort(ordered, {}, [](const auto* option) -> const auto& { return option->name; });
    return ordered;
}

}  // namespace

void BuildOptions::declare_scalar(std::string name, std::string desc, OptionValue def) {
    std::string err;
    if (!declare({std::move(name), std::move(desc), def, def, {}, false}, err)) {
        throw std::invalid_argument(err);
    }
}

void BuildOptions::declare_bool(std::string name, std::string desc, bool def) {
    declare_scalar(std::move(name), std::move(desc), def);
}

void BuildOptions::declare_i64(std::string name, std::string desc, int64_t def) {
    declare_scalar(std::move(name), std::move(desc), def);
}

void BuildOptions::declare_string(std::string name, std::string desc, std::string def) {
    declare_scalar(std::move(name), std::move(desc), std::move(def));
}

bool BuildOptions::declare(BuildOptionDef definition, std::string& err) {
    err.clear();
    if (!valid_package_name(definition.name)) {
        err = "invalid build option name `" + definition.name + "`";
        return false;
    }
    if (find(definition.name)) {
        err = "duplicate build option `" + definition.name + "`";
        return false;
    }
    if (const auto* choice = std::get_if<EnumOptionValue>(&definition.default_value)) {
        std::unordered_set<std::string> seen;
        for (const auto& tag : definition.enum_tags) {
            if (!valid_package_name(tag) || !seen.insert(tag).second) {
                err = "invalid or duplicate enum tag `" + tag + "` for `" + definition.name + "`";
                return false;
            }
        }
        if (!seen.contains(choice->tag)) {
            err = "unknown default enum tag `" + choice->tag + "` for `" + definition.name + "`";
            return false;
        }
    } else if (!definition.enum_tags.empty()) {
        err = "enum tags require an enum option";
        return false;
    }
    if (definition.additive && !std::holds_alternative<bool>(definition.default_value)) {
        err = "additive build options must be bool";
        return false;
    }
    if (const auto* value = std::get_if<std::string>(&definition.default_value);
        value && value->find('\0') != std::string::npos) {
        err = "String build options cannot contain NUL";
        return false;
    }
    definition.current_value = definition.default_value;
    if (std::ranges::any_of(defs_, [&](const auto& other) {
        return (!other.enum_tags.empty() && definition.name == "Option_" + other.name) ||
               (!definition.enum_tags.empty() && other.name == "Option_" + definition.name);
    })) {
        err = "build option collides with a generated enum name";
        return false;
    }
    index_.emplace(definition.name, defs_.size());
    defs_.push_back(std::move(definition));
    return true;
}

bool BuildOptions::declare_enum(std::string name, std::string desc, std::vector<std::string> tags,
                                std::string def, std::string& err) {
    EnumOptionValue choice{std::move(def)};
    return declare({std::move(name), std::move(desc), choice, choice, std::move(tags), false}, err);
}

const BuildOptionDef* BuildOptions::find(const std::string& key) const {
    auto it = index_.find(key);
    return it == index_.end() ? nullptr : &defs_[it->second];
}

bool BuildOptions::apply_value(const std::string& key, const OptionValue& value, std::string& err) {
    err.clear();
    auto it = index_.find(key);
    if (it == index_.end()) {
        err = "unknown build option `-D" + key + "`";
        return false;
    }
    auto& definition = defs_[it->second];
    if (value.index() != definition.default_value.index()) {
        err = "option `" + key + "` expects " + std::string(type_name(definition.default_value)) +
              ", got " + std::string(type_name(value));
        return false;
    }
    if (const auto* choice = std::get_if<EnumOptionValue>(&value);
        choice && std::ranges::find(definition.enum_tags, choice->tag) == definition.enum_tags.end()) {
        err = "unknown enum tag `" + choice->tag + "` for option `" + key + "`";
        return false;
    }
    if (const auto* str = std::get_if<std::string>(&value); str && str->find('\0') != std::string::npos) {
        err = "String build options cannot contain NUL";
        return false;
    }
    definition.current_value = value;
    return true;
}

bool BuildOptions::apply_flag(const std::string& key, const std::string& raw_val, std::string& err) {
    const auto* def = find(key);
    if (!def) {
        err = "unknown build option `-D" + key + "`";
        return false;
    }
    if (std::holds_alternative<bool>(def->default_value)) {
        if (raw_val == "true" || raw_val == "1") return apply_value(key, true, err);
        if (raw_val == "false" || raw_val == "0") return apply_value(key, false, err);
    } else if (std::holds_alternative<int64_t>(def->default_value)) {
        int64_t i = 0;
        const auto [end, ec] = std::from_chars(raw_val.data(), raw_val.data() + raw_val.size(), i);
        if (ec == std::errc{} && end == raw_val.data() + raw_val.size()) return apply_value(key, i, err);
    } else if (std::holds_alternative<EnumOptionValue>(def->default_value)) {
        return apply_value(key, EnumOptionValue{raw_val.starts_with('.') ? raw_val.substr(1) : raw_val}, err);
    } else {
        return apply_value(key, raw_val, err);
    }
    err = "option `" + key + "` expects " + std::string(type_name(def->default_value)) + ", got `" + raw_val + "`";
    return false;
}

std::string BuildOptions::render_help() const {
    std::ostringstream ss;
    ss << "Project Build Options:\n";
    for (const auto* d : sorted_options(defs_)) {
        ss << "  -D" << d->name << "=<";
        if (d->enum_tags.empty()) ss << type_name(d->default_value);
        for (size_t i = 0; i < d->enum_tags.size(); ++i) {
            if (i) ss << '|';
            ss << d->enum_tags[i];
        }
        ss << ">  " << d->description << " (default: " << render_option(d->default_value) << ")\n";
    }
    return ss.str();
}

std::string BuildOptions::emit_build_cfg_keel() const {
    std::ostringstream ss;
    ss << "package build_cfg\n\n";
    for (const auto* d : sorted_options(defs_)) {
        const auto& value = d->current_value;
        std::string type(type_name(value));
        auto literal = render_option(value);
        if (auto* choice = std::get_if<EnumOptionValue>(&value)) {
            type = "Option_" + d->name;
            ss << "pub enum " << type << " {\n";
            for (const auto& tag : d->enum_tags) ss << "    " << tag << ",\n";
            ss << "}\n";
            literal = type + "." + choice->tag;
        } else if (auto* i = std::get_if<int64_t>(&value); i && *i == std::numeric_limits<int64_t>::min()) {
            literal = "(-9223372036854775807 - 1)";
        }
        ss << "pub fn " << d->name << "() -> " << type << " { return " << literal << " }\n";
    }
    return ss.str();
}

uint64_t BuildOptions::option_hash() const {
    // The emitted module encodes option type, enum ABI, name and selected value.
    uint64_t hash = 14695981039346656037ull;
    for (unsigned char byte : emit_build_cfg_keel()) {
        hash ^= byte;
        hash *= 1099511628211ull;
    }
    return hash;
}

bool validate_links_native_unique(const std::vector<Manifest>& closure, std::string& err) {
    std::unordered_map<std::string, std::string> owner;
    for (const auto& m : closure) {
        if (m.links_native.empty()) continue;
        if (auto it = owner.find(m.links_native); it != owner.end() && it->second != m.name) {
            err = "duplicate `links_native: \"" + m.links_native + "\"` claimed by both `" +
                  it->second + "` and `" + m.name + "`";
            return false;
        }
        owner[m.links_native] = m.name;
    }
    return true;
}


bool SemVer::parse(const std::string& raw, SemVer& out) {
    size_t p1 = raw.find('.');
    if (p1 == std::string::npos) return false;
    size_t p2 = raw.find('.', p1 + 1);
    if (p2 == std::string::npos) return false;
    try {
        out.major = static_cast<uint32_t>(std::stoul(raw.substr(0, p1)));
        out.minor = static_cast<uint32_t>(std::stoul(raw.substr(p1 + 1, p2 - p1 - 1)));
        out.patch = static_cast<uint32_t>(std::stoul(raw.substr(p2 + 1)));
    } catch (...) {
        return false;
    }
    return true;
}

std::string SemVer::str() const {
    return std::to_string(major) + "." + std::to_string(minor) + "." + std::to_string(patch);
}

bool MinVerResolver::resolve(ResolutionGraph& out, std::string& err) const {
    out = ResolutionGraph{};
    std::unordered_map<std::string, size_t> node_idx;
    std::unordered_map<std::string, std::string> opt_source;

    for (const auto& req : reqs_) {
        std::string fam = req.min_version.compat_family();
        std::ostringstream key_ss;
        key_ss << req.name << "@" << fam << "#" << std::hex << req.fingerprint;
        std::string node_key = key_ss.str();

        size_t idx = 0;
        if (auto it = node_idx.find(node_key); it == node_idx.end()) {
            idx = out.packages.size();
            node_idx[node_key] = idx;
            ResolvedPackage rp;
            rp.name = req.name;
            rp.fingerprint = req.fingerprint;
            rp.compat_family = fam;
            rp.selected_version = req.min_version;
            rp.mangled_id = req.name + "_v" + fam;
            if (auto ov = overrides_.find(req.name); ov != overrides_.end()) {
                rp.local_override_path = ov->second;
            }
            out.packages.push_back(std::move(rp));
        } else {
            idx = it->second;
            // MinVer: select maximum of declared lower bounds within same compat family
            if (out.packages[idx].selected_version < req.min_version) {
                out.packages[idx].selected_version = req.min_version;
            }
        }

        // Typed package options arbitration (@additive union vs non-additive conflict error)
        auto& pkg = out.packages[idx];
        for (const auto& opt : req.options) {
            std::string opt_key = node_key + "::" + opt.key;
            auto cur = pkg.resolved_options.find(opt.key);
            if (cur == pkg.resolved_options.end()) {
                pkg.resolved_options[opt.key] = opt.value;
                opt_source[opt_key] = req.requester;
            } else if (cur->second != opt.value) {
                if (opt.is_additive && (opt.value == "true" || cur->second == "true")) {
                    cur->second = "true";  // Idempotent union for @additive bool options
                } else {
                    err = "non-additive option conflict on `" + req.name + "@" + fam + "." + opt.key +
                          "`: `" + opt_source[opt_key] + "` requested `" + cur->second +
                          "` vs `" + req.requester + "` requested `" + opt.value + "`";
                    return false;
                }
            }
        }

        std::string alias = req.local_alias.empty() ? req.name : req.local_alias;
        out.alias_map[req.requester + "::" + alias] = pkg.mangled_id;
    }
    return true;
}

}  // namespace keel::build
