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

}  // namespace keel::build
