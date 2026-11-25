#include "keel/build/resolver.hpp"
#include "keel/build/options.hpp"

#include <cstdlib>
#include <sstream>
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

void BuildOptions::declare_bool(std::string name, std::string desc, bool def) {
    index_[name] = defs_.size();
    defs_.push_back(BuildOptionDef{std::move(name), std::move(desc), def, def});
}

void BuildOptions::declare_i64(std::string name, std::string desc, int64_t def) {
    index_[name] = defs_.size();
    defs_.push_back(BuildOptionDef{std::move(name), std::move(desc), def, def});
}

void BuildOptions::declare_string(std::string name, std::string desc, std::string def) {
    index_[name] = defs_.size();
    defs_.push_back(BuildOptionDef{std::move(name), std::move(desc), def, def});
}

bool BuildOptions::apply_flag(const std::string& key, const std::string& raw_val, std::string& err) {
    auto it = index_.find(key);
    if (it == index_.end()) {
        err = "unknown build option `-D" + key + "`";
        return false;
    }
    auto& def = defs_[it->second];
    if (std::holds_alternative<bool>(def.default_value)) {
        if (raw_val == "true" || raw_val == "1") { def.current_value = true; return true; }
        if (raw_val == "false" || raw_val == "0") { def.current_value = false; return true; }
        err = "option `" + key + "` expects bool (`true`/`false`), got `" + raw_val + "`";
        return false;
    }
    if (std::holds_alternative<int64_t>(def.default_value)) {
        char* end = nullptr;
        long long v = std::strtoll(raw_val.c_str(), &end, 10);
        if (!end || *end != '\0') {
            err = "option `" + key + "` expects i64, got `" + raw_val + "`";
            return false;
        }
        def.current_value = static_cast<int64_t>(v);
        return true;
    }
    def.current_value = raw_val;
    return true;
}

std::string BuildOptions::render_help() const {
    std::ostringstream ss;
    ss << "Project Build Options:\n";
    for (const auto& d : defs_) {
        ss << "  -D" << d.name << "=<";
        if (std::holds_alternative<bool>(d.default_value)) ss << "bool";
        else if (std::holds_alternative<int64_t>(d.default_value)) ss << "i64";
        else ss << "String";
        ss << ">  " << d.description << "\n";
    }
    return ss.str();
}

std::string BuildOptions::emit_build_cfg_keel() const {
    std::ostringstream ss;
    ss << "package build_cfg\n\n";
    for (const auto& d : defs_) {
        if (auto* b = std::get_if<bool>(&d.current_value)) {
            ss << "pub fn " << d.name << "() bool { return " << (*b ? "true" : "false") << " }\n";
        } else if (auto* i = std::get_if<int64_t>(&d.current_value)) {
            ss << "pub fn " << d.name << "() i64 { return " << *i << " }\n";
        } else if (auto* s = std::get_if<std::string>(&d.current_value)) {
            ss << "pub fn " << d.name << "() String { return \"" << *s << "\" }\n";
        }
    }
    return ss.str();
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
