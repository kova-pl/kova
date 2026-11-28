#include "keel/build/resolver.hpp"
#include "keel/build/options.hpp"

#include <algorithm>
#include <charconv>
#include <limits>
#include <sstream>
#include <stdexcept>
#include <tuple>
#include <unordered_set>
#include <unordered_map>

namespace keel::build {

std::optional<int> parse_opt_flag(std::string_view flag) {
    if (flag.starts_with("--opt=")) flag.remove_prefix(6);
    else if (flag.starts_with("-O")) flag.remove_prefix(2);
    else return std::nullopt;
    if (flag == "0" || flag == "2" || flag == "3") return flag.front() - '0';
    if (flag == "s") return opt_size;
    if (flag == "z") return opt_min_size;
    return std::nullopt;
}

std::optional<uint64_t> parse_cli_uint(std::string_view value) {
    if (value.empty()) return {};
    uint64_t result;
    const auto end = value.data() + value.size();
    const auto parsed = std::from_chars(value.data(), end, result);
    if (parsed.ec != std::errc{} || parsed.ptr != end) return {};
    return result;
}

std::optional<LinkageMode> parse_linkage_mode(std::string_view value) {
    if (value == "auto") return LinkageMode::Auto;
    if (value == "dynamic") return LinkageMode::Dynamic;
    if (value == "static") return LinkageMode::Static;
    return {};
}

std::optional<NativeLinker> parse_native_linker(std::string_view value) {
    if (value == "lld") return NativeLinker::Lld;
    if (value == "mold") return NativeLinker::Mold;
    return {};
}

std::optional<ReleaseSymbols> parse_release_symbols(std::string_view value) {
    if (value == "none") return ReleaseSymbols::None;
    if (value == "line-tables") return ReleaseSymbols::LineTables;
    return {};
}

bool TargetTriple::parse(const std::string& triple, TargetTriple& out) {
    size_t p1 = triple.find('-');
    if (p1 == std::string::npos) return false;
    size_t p2 = triple.find('-', p1 + 1);
    out.arch = triple.substr(0, p1);
    out.os = triple.substr(p1 + 1, p2 == std::string::npos ? p2 : p2 - p1 - 1);
    out.abi = "gnu";
    if (p2 != std::string::npos) {
        if (out.os == "unknown" || out.os == "pc" || out.os == "apple") {
            const auto p3 = triple.find('-', p2 + 1);
            out.os = triple.substr(p2 + 1, p3 == std::string::npos ? p3 : p3 - p2 - 1);
            if (p3 != std::string::npos) out.abi = triple.substr(p3 + 1);
        } else {
            out.abi = triple.substr(p2 + 1);
        }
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
    err.clear();
    std::unordered_map<std::string, const Manifest*> owner;
    for (const auto& m : closure) {
        if (m.links_native.empty()) continue;
        const auto [it, inserted] = owner.try_emplace(m.links_native, &m);
        if (inserted) continue;
        const auto& prev = *it->second;
        if (std::tie(prev.name, prev.version, prev.fingerprint) != std::tie(m.name, m.version, m.fingerprint)) {
            err = "duplicate links_native `" + m.links_native + "` claimed by both `" +
                  prev.name + "@" + prev.version + "` and `" + m.name + "@" + m.version + "`";
            return false;
        }
    }
    return true;
}


bool SemVer::parse(const std::string& raw, SemVer& out) {
    SemVer version;
    uint32_t* components[] = {&version.major, &version.minor, &version.patch};
    std::string_view text(raw);
    for (size_t i = 0; i < std::size(components); ++i) {
        const auto dot = text.find('.');
        const auto part = text.substr(0, dot);
        if (part.empty() || (part.size() > 1 && part.front() == '0')) return false;
        const auto [end, ec] = std::from_chars(part.data(), part.data() + part.size(), *components[i]);
        if (ec != std::errc{} || end != part.data() + part.size() ||
            (dot == std::string_view::npos) != (i == 2)) return false;
        if (dot != std::string_view::npos) text.remove_prefix(dot + 1);
    }
    out = version;
    return true;
}

std::string SemVer::str() const {
    return std::to_string(major) + "." + std::to_string(minor) + "." + std::to_string(patch);
}

std::string package_instance_id(const std::string& name, uint64_t fingerprint, const SemVer& version) {
    auto family = version.compat_family();
    std::ranges::replace(family, '.', '_');
    return name + "_v" + family + "_" + format_fingerprint_hex(fingerprint).substr(2);
}

bool apply_package_options(const ResolvedPackage& package, BuildOptions& options, std::string& err) {
    auto configured = options;
    for (const auto& [key, value] : package.typed_options) {
        if (!configured.apply_value(key, value, err)) return false;
    }
    options = std::move(configured);
    return true;
}

bool MinVerResolver::add_requirement(std::string requester, std::string alias,
                                     const ManifestDependency& dep, std::string& err,
                                     std::optional<SemVer> local_version) {
    DepRequirement req{std::move(requester), std::move(alias), dep.package, dep.fingerprint, {}, {}, dep.path};
    err.clear();
    if (dep.version.empty() && !dep.path.empty() && local_version) {
        req.min_version = *local_version;
    } else if (!SemVer::parse(dep.version, req.min_version)) {
        err = "missing or invalid version for dependency `" + req.local_alias + "`";
        return false;
    }
    if (local_version && (local_version->compat_family() != req.min_version.compat_family() ||
                          *local_version < req.min_version)) {
        err = "local version " + local_version->str() + " does not satisfy `" + req.local_alias +
              "` requirement " + req.min_version.str();
        return false;
    }
    for (const auto& [key, value] : dep.options) {
        req.options.push_back({key, {}, false, value});
    }
    add_requirement(std::move(req));
    return true;
}

void MinVerResolver::set_option_schema(const std::string& name, const SemVer& version, BuildOptions schema) {
    schemas_.insert_or_assign({name, version.compat_family()}, std::move(schema));
}

namespace {

struct OptionRequest {
    OptionValue value;
    std::string requester;
    bool additive = false;
};

bool check_acyclic(const ResolutionGraph& graph, std::string& err) {
    std::unordered_map<std::string, std::vector<size_t>> consumers;
    std::vector<size_t> remaining;
    std::vector<size_t> ready;
    for (size_t i = 0; i < graph.packages.size(); ++i) {
        const auto& pkg = graph.packages[i];
        remaining.push_back(pkg.dependencies.size());
        if (pkg.dependencies.empty()) ready.push_back(i);
        for (const auto& [alias, dependency] : pkg.dependencies) consumers[dependency].push_back(i);
    }
    for (size_t i = 0; i < ready.size(); ++i) {
        auto found = consumers.find(graph.packages[ready[i]].mangled_id);
        if (found == consumers.end()) continue;
        for (const auto consumer : found->second) {
            if (--remaining[consumer] == 0) ready.push_back(consumer);
        }
    }
    if (ready.size() == graph.packages.size()) return true;
    const auto blocked = std::ranges::find_if(remaining, [](auto count) { return count != 0; });
    const auto& pkg = graph.packages[static_cast<size_t>(blocked - remaining.begin())];
    err = "dependency cycle blocks `" + pkg.name + "@" + pkg.selected_version.str() + "`";
    return false;
}

}  // namespace

bool MinVerResolver::resolve(ResolutionGraph& out, std::string& err) const {
    err.clear();
    ResolutionGraph graph;
    std::vector<const DepRequirement*> ordered;
    std::map<std::string, uint64_t> identities;
    for (const auto& req : reqs_) {
        ordered.push_back(&req);
        const auto& alias = req.local_alias.empty() ? req.name : req.local_alias;
        if (!valid_package_name(req.name) || !valid_package_name(alias) || req.requester.empty()) {
            err = "invalid dependency identity for `" + req.name + "` requested by `" + req.requester + "`";
            return false;
        }
        if (!req.fingerprint) continue;
        if (!verify_fingerprint(req.name, req.fingerprint)) {
            err = "invalid fingerprint for `" + req.name + "` requested by `" + req.requester + "`";
            return false;
        }
        const auto [it, inserted] = identities.try_emplace(req.name, req.fingerprint);
        if (!inserted && it->second != req.fingerprint) {
            err = "conflicting package fingerprints for `" + req.name + "`: " +
                  format_fingerprint_hex(it->second) + " vs " + format_fingerprint_hex(req.fingerprint);
            return false;
        }
    }
    std::ranges::stable_sort(ordered, [](const auto* a, const auto* b) {
        return std::tie(a->name, a->min_version, a->requester, a->local_alias) <
               std::tie(b->name, b->min_version, b->requester, b->local_alias);
    });

    std::unordered_map<std::string, size_t> indices;
    std::map<std::pair<std::string, std::string>, OptionRequest> selections;
    for (const auto* req : ordered) {
        const auto family = req->min_version.compat_family();
        const auto fp = identities.contains(req->name) ? identities.at(req->name) : 0;
        const auto id = package_instance_id(req->name, fp, req->min_version);
        const auto schema = schemas_.find({req->name, family});
        const auto [node, inserted] = indices.try_emplace(id, graph.packages.size());
        if (inserted) {
            ResolvedPackage pkg;
            pkg.name = req->name;
            pkg.fingerprint = fp;
            pkg.compat_family = family;
            pkg.mangled_id = id;
            if (schema != schemas_.end()) {
                for (const auto& def : schema->second.definitions()) pkg.typed_options.emplace(def.name, def.default_value);
            }
            graph.packages.push_back(std::move(pkg));
        }
        auto& pkg = graph.packages[node->second];
        pkg.selected_version = std::max(pkg.selected_version, req->min_version);
        if (const auto override = overrides_.find(req->name); override != overrides_.end()) {
            pkg.local_override_path = override->second;
        } else if (!req->local_path.empty()) {
            if (!pkg.local_override_path.empty() && pkg.local_override_path != req->local_path) {
                err = "conflicting local paths for `" + id + "`: `" + pkg.local_override_path +
                      "` vs `" + req->local_path + "`";
                return false;
            }
            pkg.local_override_path = req->local_path;
        }

        for (const auto& option : req->options) {
            if (!valid_package_name(option.key)) {
                err = "invalid dependency option name `" + option.key + "`";
                return false;
            }
            OptionValue value;
            bool additive = option.is_additive;
            if (schema != schemas_.end()) {
                auto options = schema->second;
                const bool valid = option.typed_value ? options.apply_value(option.key, *option.typed_value, err)
                                                     : options.apply_flag(option.key, option.value, err);
                if (!valid) {
                    err = req->requester + " -> " + req->name + "@" + family + ": " + err;
                    return false;
                }
                const auto* definition = options.find(option.key);
                value = definition->current_value;
                additive = definition->additive;
            } else if (option.typed_value) {
                value = *option.typed_value;
            } else if (additive && (option.value == "true" || option.value == "false")) {
                value = option.value == "true";
            } else {
                value = option.value;
            }
            if (additive && !std::holds_alternative<bool>(value)) {
                err = "additive dependency option `" + option.key + "` must be bool";
                return false;
            }

            const auto [previous, is_new] = selections.try_emplace(
                std::pair{id, option.key}, OptionRequest{value, req->requester, additive});
            auto& selected = previous->second;
            if (!is_new && (selected.additive != additive || selected.value != value)) {
                if (selected.additive && additive) {
                    selected.value = std::get<bool>(selected.value) || std::get<bool>(value);
                } else {
                    err = "option conflict on `" + req->name + "@" + family + "." + option.key +
                          "`: `" + selected.requester + "` requested " + render_option(selected.value) +
                          " vs `" + req->requester + "` requested " + render_option(value);
                    return false;
                }
            }
            pkg.typed_options.insert_or_assign(option.key, selected.value);
        }

        const auto& alias = req->local_alias.empty() ? req->name : req->local_alias;
        const auto key = req->requester + "::" + alias;
        const auto [binding, new_alias] = graph.alias_map.try_emplace(key, id);
        if (!new_alias && binding->second != id) {
            err = "dependency alias conflict on `" + key + "`: `" + binding->second + "` vs `" + id + "`";
            return false;
        }
    }

    for (auto& pkg : graph.packages) {
        for (const auto& [key, value] : pkg.typed_options) {
            if (const auto* str = std::get_if<std::string>(&value)) pkg.resolved_options.emplace(key, *str);
            else pkg.resolved_options.emplace(key, render_option(value));
        }
    }
    for (const auto& [binding, dependency] : graph.alias_map) {
        const auto split = binding.rfind("::");
        if (const auto node = indices.find(binding.substr(0, split)); node != indices.end()) {
            graph.packages[node->second].dependencies.emplace(binding.substr(split + 2), dependency);
        }
    }
    if (!check_acyclic(graph, err)) return false;
    out = std::move(graph);
    return true;
}

}  // namespace keel::build

#include "fetch.inc"
