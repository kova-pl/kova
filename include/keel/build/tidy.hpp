#pragma once

#include "keel/build/manifest.hpp"
#include "keel/build/registry.hpp"
#include "keel/build/resolver.hpp"
#include "keel/build/fetch.hpp"
#include "keel/common/diag.hpp"
#include "keel/frontend/lexer.hpp"

#include <algorithm>
#include <array>
#include <cctype>
#include <cstdint>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <map>
#include <optional>
#include <random>
#include <set>
#include <sstream>
#include <string>
#include <string_view>
#include <system_error>
#include <tuple>
#include <utility>
#include <vector>

namespace keel::build {

struct TidyOptions {
    bool check_only = false;
    bool json = false;
};

struct TidyReport {
    std::string root;
    std::vector<std::string> added_deps;
    std::vector<std::string> removed_deps;
    std::vector<std::string> pruned_cache;
    std::vector<std::string> unresolved_imports;
    bool manifest_changed = false;
    bool lockfile_changed = false;

    [[nodiscard]] bool changed() const {
        return manifest_changed || lockfile_changed || !added_deps.empty() ||
               !removed_deps.empty() || !pruned_cache.empty();
    }
};

// The build layer historically names this codec `parse_keel_mod`. Keep the
// concise public spelling available to tools that consume the tidy API.
[[nodiscard]] inline bool parse_manifest(const std::string& content, Manifest& out, std::string& error) {
    return parse_keel_mod(content, out, error);
}

namespace tidy_detail {

namespace fs = std::filesystem;

inline std::string json_escape(std::string_view text) {
    std::string out;
    out.reserve(text.size() + 8);
    for (const unsigned char ch : text) {
        switch (ch) {
            case '"': out += "\\\""; break;
            case '\\': out += "\\\\"; break;
            case '\b': out += "\\b"; break;
            case '\f': out += "\\f"; break;
            case '\n': out += "\\n"; break;
            case '\r': out += "\\r"; break;
            case '\t': out += "\\t"; break;
            default:
                if (ch < 0x20) {
                    constexpr char hex[] = "0123456789abcdef";
                    out += "\\u00";
                    out += hex[ch >> 4];
                    out += hex[ch & 0x0f];
                } else {
                    out += static_cast<char>(ch);
                }
        }
    }
    return out;
}

inline std::string quote(std::string_view text) {
    return "\"" + json_escape(text) + "\"";
}

inline std::string read_text(const fs::path& path, std::string& error) {
    std::ifstream input(path, std::ios::binary);
    if (!input) {
        error = "cannot open " + path.string();
        return {};
    }
    std::ostringstream contents;
    contents << input.rdbuf();
    if (input.bad()) {
        error = "cannot read " + path.string();
        return {};
    }
    return std::move(contents).str();
}

inline bool atomic_write(const fs::path& path, std::string_view contents, std::string& error) {
    std::error_code ec;
    const auto parent = path.parent_path().empty() ? fs::path(".") : path.parent_path();
    fs::create_directories(parent, ec);
    if (ec) {
        error = "cannot create " + parent.string() + ": " + ec.message();
        return false;
    }
    fs::path temp;
    do {
        temp = parent / (".keel-tidy-" + std::to_string(std::random_device{}()));
    } while (fs::exists(fs::symlink_status(temp, ec)) && !ec);
    {
        std::ofstream output(temp, std::ios::binary | std::ios::trunc);
        if (!output) {
            error = "cannot write " + temp.string();
            return false;
        }
        output.write(contents.data(), static_cast<std::streamsize>(contents.size()));
        output.close();
        if (!output) {
            error = "cannot write " + temp.string();
            fs::remove(temp, ec);
            return false;
        }
    }
    fs::rename(temp, path, ec);
    if (ec) {
        error = "cannot replace " + path.string() + ": " + ec.message();
        fs::remove(temp, ec);
        return false;
    }
    return true;
}

inline bool skipped_directory(std::string_view name) {
    return name == ".git" || name == "build" || name == "keel-out" ||
           name == ".keel-cache" || name == "node_modules" || name == "target";
}

inline std::vector<fs::path> collect_keel_files(const fs::path& root) {
    std::vector<fs::path> files;
    std::error_code ec;
    for (fs::recursive_directory_iterator it(root, fs::directory_options::skip_permission_denied, ec), end;
         it != end; it.increment(ec)) {
        if (ec) break;
        const auto status = it->symlink_status(ec);
        if (ec) break;
        if (fs::is_directory(status)) {
            if (skipped_directory(it->path().filename().generic_string())) it.disable_recursion_pending();
            continue;
        }
        if (fs::is_regular_file(status) && it->path().extension() == ".keel")
            files.push_back(it->path());
    }
    std::ranges::sort(files, {}, [](const fs::path& path) { return path.generic_string(); });
    return files;
}

inline std::string join_path(const std::vector<std::string>& parts) {
    std::string joined;
    for (const auto& part : parts) {
        if (!joined.empty()) joined += '.';
        joined += part;
    }
    return joined;
}

struct FileScan {
    std::set<std::string> imports;
    std::set<std::string> import_paths;
    std::set<std::string> local_modules;
    std::set<std::string> package_paths;
};

inline std::string module_from_relative(const fs::path& relative) {
    fs::path module = relative;
    module.replace_extension();
    std::vector<std::string> parts;
    for (const auto& part : module) {
        const auto text = part.generic_string();
        if (text.empty() || text == ".") continue;
        parts.push_back(text);
    }
    if (!parts.empty() && parts.front() == "src") parts.erase(parts.begin());
    return join_path(parts);
}

inline bool scan_keel_file(const fs::path& root, const fs::path& file, FileScan& out, std::string& error) {
    std::string contents = read_text(file, error);
    if (!error.empty()) return false;
    keel::SourceFile source(file.string(), std::move(contents));
    keel::DiagEngine diagnostics;
    const auto tokens = keel::Lexer(source, diagnostics).tokenize();
    const auto text = [&](size_t index) {
        return std::string(source.slice(tokens[index].span()));
    };
    const auto skip_trivia = [&](size_t& index) {
        while (index < tokens.size()) {
            const auto kind = tokens[index].kind;
            if (kind == keel::TokenKind::Newline || kind == keel::TokenKind::DocComment ||
                kind == keel::TokenKind::Semi) {
                ++index;
                continue;
            }
            break;
        }
    };

    for (size_t i = 0; i < tokens.size(); ++i) {
        if (tokens[i].kind == keel::TokenKind::KwImport) {
            size_t j = i + 1;
            skip_trivia(j);
            if (j >= tokens.size() || tokens[j].kind != keel::TokenKind::Ident) continue;
            std::vector<std::string> path{text(j++)};
            while (j < tokens.size() && tokens[j].kind == keel::TokenKind::Dot) {
                ++j;
                if (j >= tokens.size()) break;
                if (tokens[j].kind == keel::TokenKind::LBrace) break;
                if (tokens[j].kind != keel::TokenKind::Ident) break;
                path.push_back(text(j++));
            }
            const auto full = join_path(path);
            if (!path.empty()) {
                out.imports.insert(path.front());
                out.import_paths.insert(full);
            }
        } else if (tokens[i].kind == keel::TokenKind::KwPackage) {
            size_t j = i + 1;
            skip_trivia(j);
            std::vector<std::string> path;
            while (j < tokens.size()) {
                if (tokens[j].kind != keel::TokenKind::Ident) break;
                path.push_back(text(j++));
                if (j >= tokens.size() || tokens[j].kind != keel::TokenKind::Dot) break;
                ++j;
            }
            const auto full = join_path(path);
            if (!full.empty()) {
                out.package_paths.insert(full);
                out.local_modules.insert(full);
            }
        }
    }

    const auto relative = file.lexically_relative(root);
    if (!relative.empty()) {
        const auto module = module_from_relative(relative);
        if (!module.empty() && !module.starts_with("..")) out.local_modules.insert(module);
    }
    return true;
}

inline bool local_import(const std::string& root_name, const std::string& full_path,
                         const std::set<std::string>& local_modules,
                         const std::set<std::string>& own_packages) {
    if (own_packages.contains(root_name) || own_packages.contains(full_path)) return true;
    if (local_modules.contains(full_path) || local_modules.contains(root_name)) return true;
    for (const auto& own : own_packages) {
        if (full_path.starts_with(own + ".")) return true;
    }
    for (const auto& local : local_modules) {
        if (full_path == local || full_path.starts_with(local + ".")) return true;
    }
    return false;
}

inline std::string normalized_relative(const fs::path& target, const fs::path& root) {
    std::error_code ec;
    auto relative = fs::relative(target, root, ec);
    if (ec || relative.empty()) relative = target.lexically_relative(root);
    return relative.lexically_normal().generic_string();
}

struct LocalPackage {
    fs::path dir;
    Manifest manifest;
};

inline std::vector<fs::path> expand_workspace_member(const fs::path& workspace,
                                                     const std::string& pattern) {
    std::vector<fs::path> current{workspace};
    std::istringstream input(pattern);
    std::string component;
    while (std::getline(input, component, '/')) {
        if (component.empty() || component == ".") continue;
        std::vector<fs::path> next;
        for (const auto& base : current) {
            if (component == "*") {
                std::error_code ec;
                std::vector<fs::path> children;
                for (fs::directory_iterator it(base, ec), end; !ec && it != end; it.increment(ec)) {
                    const auto status = it->symlink_status(ec);
                    if (!ec && fs::is_directory(status)) children.push_back(it->path());
                }
                std::ranges::sort(children, {}, [](const fs::path& path) { return path.generic_string(); });
                for (auto& child : children) next.push_back(std::move(child));
            } else {
                next.push_back(base / component);
            }
        }
        current = std::move(next);
    }
    return current;
}

inline bool load_local_package(const fs::path& dir, LocalPackage& out, std::string& error) {
    std::string contents = read_text(dir / "keel.mod", error);
    if (!error.empty()) return false;
    std::string parse_error;
    if (!parse_keel_mod(contents, out.manifest, parse_error)) {
        error = (dir / "keel.mod").string() + ": " + parse_error;
        return false;
    }
    out.dir = dir;
    return true;
}

inline bool discover_workspace(const fs::path& root, WorkspaceManifest& work,
                               fs::path& workspace_root, std::string& error) {
    for (auto dir = root; !dir.empty(); dir = dir.parent_path()) {
        std::error_code ec;
        const auto candidate = dir / "keel.work";
        if (fs::is_regular_file(fs::symlink_status(candidate, ec))) {
            std::string contents = read_text(candidate, error);
            if (!error.empty()) return false;
            if (!parse_keel_work(contents, work, error)) {
                error = candidate.string() + ": " + error;
                return false;
            }
            workspace_root = dir;
            return true;
        }
        if (dir == dir.parent_path()) break;
    }
    return false;
}

struct Discovery {
    std::map<std::string, LocalPackage> workspace_packages;
    std::map<std::string, LocalPackage> cache_packages;
};

inline bool discover_local_packages(const fs::path& root, Discovery& out, std::string& error) {
    WorkspaceManifest work;
    fs::path workspace_root;
    if (discover_workspace(root, work, workspace_root, error)) {
        std::set<fs::path> visited;
        const auto consider = [&](const fs::path& dir) {
            std::error_code ec;
            if (!fs::is_regular_file(fs::symlink_status(dir / "keel.mod", ec))) return;
            const auto normalized = dir.lexically_normal();
            if (!visited.insert(normalized).second) return;
            LocalPackage package;
            std::string package_error;
            if (!load_local_package(normalized, package, package_error)) {
                if (error.empty()) error = package_error;
                return;
            }
            out.workspace_packages.try_emplace(package.manifest.name, std::move(package));
        };
        for (const auto& member : work.members) {
            for (const auto& dir : expand_workspace_member(workspace_root, member)) consider(dir);
        }
        for (const auto& [name, path] : work.overrides) {
            const auto dir = (workspace_root / path).lexically_normal();
            std::error_code ec;
            if (!fs::is_regular_file(fs::symlink_status(dir / "keel.mod", ec))) continue;
            LocalPackage package;
            std::string package_error;
            if (!load_local_package(dir, package, package_error)) {
                if (error.empty()) error = package_error;
                continue;
            }
            out.workspace_packages.insert_or_assign(name, std::move(package));
        }
        if (!error.empty()) return false;
    }

    const auto cache = root / ".keel-cache";
    std::error_code ec;
    std::vector<fs::path> cache_dirs;
    for (fs::directory_iterator it(cache, ec), end; !ec && it != end; it.increment(ec)) {
        const auto status = it->symlink_status(ec);
        if (!ec && fs::is_directory(status) &&
            fs::is_regular_file(fs::symlink_status(it->path() / "keel.mod", ec))) {
            cache_dirs.push_back(it->path());
        }
        ec.clear();
    }
    std::ranges::sort(cache_dirs, {}, [](const fs::path& path) { return path.generic_string(); });
    for (const auto& dir : cache_dirs) {
        LocalPackage package;
        std::string package_error;
        if (!load_local_package(dir, package, package_error)) {
            if (error.empty()) error = package_error;
            return false;
        }
        out.cache_packages.try_emplace(package.manifest.name, std::move(package));
    }
    return true;
}

inline std::optional<LocalPackage> find_sibling_package(const fs::path& root,
                                                        const std::string& package,
                                                        std::string& error) {
    const std::array<fs::path, 2> candidates{
        root.parent_path() / package,
        root / package,
    };
    for (const auto& dir : candidates) {
        std::error_code ec;
        if (!fs::is_regular_file(fs::symlink_status(dir / "keel.mod", ec))) continue;
        LocalPackage found;
        if (!load_local_package(dir, found, error)) return std::nullopt;
        if (found.manifest.name == package) return found;
    }
    return std::nullopt;
}

inline std::string render_option_value(const OptionValue& value) {
    if (const auto* boolean = std::get_if<bool>(&value)) return *boolean ? "true" : "false";
    if (const auto* integer = std::get_if<int64_t>(&value)) return std::to_string(*integer);
    if (const auto* text = std::get_if<std::string>(&value)) return quote(*text);
    return "." + std::get<EnumOptionValue>(value).tag;
}

inline void render_dependency(std::ostringstream& out, const std::string& indent,
                              const std::string& alias, const ManifestDependency& dep) {
    out << indent << alias << ": {\n";
    const auto field = indent + "    ";
    out << field << "package: " << quote(dep.package) << ",\n";
    if (!dep.version.empty()) out << field << "version: " << quote(dep.version) << ",\n";
    if (dep.fingerprint) out << field << "fingerprint: " << format_fingerprint_hex(dep.fingerprint) << ",\n";
    if (!dep.path.empty()) out << field << "path: " << quote(dep.path) << ",\n";
    if (!dep.url.empty()) out << field << "url: " << quote(dep.url) << ",\n";
    if (!dep.git.empty()) out << field << "git: " << quote(dep.git) << ",\n";
    if (!dep.rev.empty()) out << field << "rev: " << quote(dep.rev) << ",\n";
    if (!dep.hash.empty()) out << field << "hash: " << quote(dep.hash) << ",\n";
    if (dep.lazy) out << field << "lazy: true,\n";
    if (!dep.options.empty()) {
        out << field << "options: {\n";
        for (const auto& [name, value] : dep.options)
            out << field << "    " << name << ": " << render_option_value(value) << ",\n";
        out << field << "},\n";
    }
    out << indent << "},\n";
}

inline void render_dependency_group(std::ostringstream& out, const std::string& field,
                                    const std::map<std::string, ManifestDependency>& deps) {
    if (deps.empty()) return;
    out << "    " << field << ": {\n";
    for (const auto& [alias, dep] : deps) render_dependency(out, "        ", alias, dep);
    out << "    },\n";
}

inline std::string render_manifest(const Manifest& manifest) {
    std::ostringstream out;
    out << "{\n";
    out << "    name: " << quote(manifest.name) << ",\n";
    out << "    version: " << quote(manifest.version) << ",\n";
    if (manifest.fingerprint)
        out << "    fingerprint: " << format_fingerprint_hex(manifest.fingerprint) << ",\n";
    out << "    keel: " << quote(manifest.min_keel_version) << ",\n";
    out << "    paths: [";
    for (size_t i = 0; i < manifest.paths.size(); ++i) {
        if (i) out << ", ";
        out << quote(manifest.paths[i]);
    }
    out << "],\n";

    auto capabilities = manifest.capabilities;
    std::ranges::sort(capabilities);
    capabilities.erase(std::unique(capabilities.begin(), capabilities.end()), capabilities.end());
    out << "    capabilities: [";
    for (size_t i = 0; i < capabilities.size(); ++i) {
        if (i) out << ", ";
        out << '.' << capabilities[i];
    }
    out << "],\n";

    if (!manifest.links_native.empty())
        out << "    links_native: Some(" << quote(manifest.links_native) << "),\n";

    if (!manifest.dependencies.empty()) {
        auto legacy = manifest.dependencies;
        std::ranges::sort(legacy);
        legacy.erase(std::unique(legacy.begin(), legacy.end()), legacy.end());
        out << "    dependencies: [";
        for (size_t i = 0; i < legacy.size(); ++i) {
            if (i) out << ", ";
            out << quote(legacy[i]);
        }
        out << "],\n";
    }
    render_dependency_group(out, "deps", manifest.deps);
    render_dependency_group(out, "dev_deps", manifest.dev_deps);
    render_dependency_group(out, "build_deps", manifest.build_deps);
    out << "}\n";
    return out.str();
}

inline bool version_matches(const std::string& requested, const std::string& actual) {
    if (requested.empty()) return true;
    SemVer minimum;
    SemVer selected;
    return SemVer::parse(requested, minimum) && SemVer::parse(actual, selected) &&
           selected.compat_family() == minimum.compat_family() && !(selected < minimum);
}

inline std::string lock_family(const LockEntry& entry) {
    SemVer version;
    return SemVer::parse(entry.version, version) ? version.compat_family() : entry.version;
}

inline std::string entry_key(const LockEntry& entry) {
    return entry.name + "\x1f" + lock_family(entry);
}

inline bool same_entry(const LockEntry& lhs, const LockEntry& rhs) {
    return lhs.name == rhs.name && lhs.version == rhs.version && lhs.hash == rhs.hash &&
           lhs.url == rhs.url && lhs.lazy == rhs.lazy && lhs.fingerprint == rhs.fingerprint &&
           lhs.git_revision == rhs.git_revision && lhs.links_native == rhs.links_native &&
           lhs.options == rhs.options && lhs.dependencies == rhs.dependencies;
}

inline std::string fetch_path_digest(const fs::path& root, std::string& error) {
    std::vector<std::string> files;
    std::error_code ec;
    for (fs::recursive_directory_iterator it(root, fs::directory_options::skip_permission_denied, ec), end;
         it != end; it.increment(ec)) {
        if (ec) {
            error = "cannot scan " + root.string() + ": " + ec.message();
            return {};
        }
        const auto name = it->path().filename();
        const auto status = it->symlink_status(ec);
        if (ec) {
            error = "cannot inspect " + it->path().string() + ": " + ec.message();
            return {};
        }
        if (fs::is_directory(status)) {
            if (name == ".git" || name == ".keel-cache" || name == "keel-out")
                it.disable_recursion_pending();
            continue;
        }
        if (fs::is_symlink(status)) {
            error = "symbolic link in dependency tree: " + it->path().string();
            return {};
        }
        if (fs::is_regular_file(status) &&
            (name == "keel.mod" || it->path().extension() == ".keel")) {
            files.push_back(it->path().lexically_relative(root).generic_string());
        }
    }
    std::ranges::sort(files);
    std::string framed = "keel.fetch.path.v1";
    for (const auto& relative : files) {
        std::string read_error;
        const auto contents = read_text(root / relative, read_error);
        if (!read_error.empty()) {
            error = read_error;
            return {};
        }
        framed += std::to_string(relative.size()) + ":" + relative +
                  std::to_string(contents.size()) + ":" + contents;
    }
    return "blake3-" + blake3_hex(framed);
}

class LockSynchronizer {
public:
    LockSynchronizer(fs::path root, Lockfile prior)
        : root_(std::move(root)), prior_(std::move(prior)) {}

    bool sync(const Manifest& manifest, std::string& error) {
        for (const auto* group : {&manifest.deps, &manifest.dev_deps, &manifest.build_deps}) {
            for (const auto& [alias, dep] : *group) {
                std::string selected;
                if (!add_declared(root_, alias, dep, selected, error)) return false;
            }
        }
        keep_transitive();
        return true;
    }

    [[nodiscard]] const Lockfile& lock() const { return result_; }

private:
    bool add_entry(LockEntry entry, std::string& error) {
        const auto key = entry_key(entry);
        const auto found = keys_.find(key);
        if (found != keys_.end()) {
            if (!same_entry(result_.entries[found->second], entry)) {
                error = "conflicting dependency selections for `" + entry.name + "`";
                return false;
            }
            return true;
        }
        const auto index = result_.entries.size();
        keys_.emplace(key, index);
        result_.entries.push_back(std::move(entry));
        return true;
    }

    const LockEntry* find_prior(const ManifestDependency& dep) const {
        const LockEntry* found = nullptr;
        for (const auto& entry : prior_.entries) {
            if (entry.name != dep.package || !version_matches(dep.version, entry.version) ||
                (dep.fingerprint && entry.fingerprint != dep.fingerprint)) continue;
            if (!dep.path.empty()) {
                const auto url = "path:" + fs::path(dep.path).lexically_normal().generic_string();
                if (entry.url != url) continue;
            } else if (!dep.git.empty()) {
                std::string git = dep.git;
                if (git.starts_with("git+")) git.erase(0, 4);
                if (entry.url != "git+" + git) continue;
            } else if (!dep.url.empty()) {
                if (entry.url != dep.url) continue;
            }
            if (found && !same_entry(*found, entry)) return nullptr;
            found = &entry;
        }
        return found;
    }

    bool add_path(const fs::path& declaring, const std::string& alias,
                  const ManifestDependency& dep, std::string& selected, std::string& error) {
        const auto source = (declaring / dep.path).lexically_normal();
        if (!visiting_.insert(source).second) {
            error = "cyclic tidy dependency at " + source.string();
            return false;
        }
        Manifest package;
        std::string contents = read_text(source / "keel.mod", error);
        if (!error.empty()) {
            visiting_.erase(source);
            return false;
        }
        std::string parse_error;
        if (!parse_keel_mod(contents, package, parse_error)) {
            error = (source / "keel.mod").string() + ": " + parse_error;
            visiting_.erase(source);
            return false;
        }
        if ((!dep.package.empty() && dep.package != package.name) ||
            (dep.fingerprint && package.fingerprint && dep.fingerprint != package.fingerprint) ||
            !version_matches(dep.version, package.version)) {
            error = "package identity or version mismatch for `" + alias + "`";
            visiting_.erase(source);
            return false;
        }
        alias_names_[alias] = package.name;

        LockEntry entry;
        entry.name = package.name;
        entry.version = package.version;
        entry.fingerprint = package.fingerprint;
        auto relative = source.lexically_relative(root_);
        if (relative.empty()) relative = fs::path(dep.path).lexically_normal();
        entry.url = "path:" + relative.generic_string();
        entry.hash = fetch_path_digest(source, error);
        if (!error.empty()) {
            visiting_.erase(source);
            return false;
        }
        entry.capabilities = package.capabilities;
        entry.links_native = package.links_native;
        entry.options = dep.options;
        entry.lazy = dep.lazy;
        if (!visit_dependencies(source, package, entry.dependencies, error)) {
            visiting_.erase(source);
            return false;
        }
        visiting_.erase(source);
        selected = package.version;
        return add_entry(std::move(entry), error);
    }

    bool visit_dependencies(const fs::path& dir, const Manifest& package,
                            std::map<std::string, std::string>& dependencies, std::string& error) {
        for (const auto* group : {&package.deps, &package.build_deps}) {
            for (const auto& [alias, dep] : *group) {
                std::string version;
                if (!add_declared(dir, alias, dep, version, error)) return false;
                const auto [it, added] = dependencies.emplace(alias, version);
                if (!added && it->second != version) {
                    error = "conflicting dependency alias `" + alias + "`";
                    return false;
                }
            }
        }
        return true;
    }

    bool add_declared(const fs::path& declaring, const std::string& alias,
                      const ManifestDependency& dep, std::string& selected, std::string& error) {
        alias_names_[alias] = dep.package.empty() ? alias : dep.package;
        if (!dep.path.empty()) return add_path(declaring, alias, dep, selected, error);
        if (const auto* prior = find_prior(dep)) {
            selected = prior->version;
            return add_entry(*prior, error);
        }
        if (dep.version.empty()) {
            error = "cannot synchronize keel.lock: dependency `" + alias +
                    "` has no version or local source";
            return false;
        }
        if (dep.url.empty() && dep.git.empty() && dep.hash.empty()) {
            error = "cannot synchronize keel.lock: dependency `" + alias +
                    "` has no locked source";
            return false;
        }
        LockEntry entry;
        entry.name = dep.package;
        entry.version = dep.version;
        entry.hash = dep.hash;
        if (!dep.url.empty()) {
            entry.url = dep.url;
        } else if (!dep.git.empty()) {
            entry.url = dep.git.starts_with("git+") ? dep.git : "git+" + dep.git;
        }
        entry.git_revision = dep.rev;
        entry.fingerprint = dep.fingerprint;
        entry.lazy = dep.lazy;
        entry.options = dep.options;
        selected = dep.version;
        return add_entry(std::move(entry), error);
    }

    void keep_transitive() {
        std::set<std::string> kept;
        std::vector<std::pair<std::string, std::string>> pending;
        for (const auto& entry : result_.entries) {
            kept.insert(entry_key(entry));
            for (const auto& [alias, version] : entry.dependencies) pending.emplace_back(alias, version);
        }
        while (!pending.empty()) {
            const auto [alias, version] = std::move(pending.back());
            pending.pop_back();
            std::string name = alias;
            if (const auto found = alias_names_.find(alias); found != alias_names_.end())
                name = found->second;
            for (const auto& candidate : prior_.entries) {
                if (candidate.name != name || candidate.version != version) continue;
                if (!kept.insert(entry_key(candidate)).second) continue;
                if (keys_.contains(entry_key(candidate))) continue;
                const auto index = result_.entries.size();
                keys_.emplace(entry_key(candidate), index);
                result_.entries.push_back(candidate);
                for (const auto& [nested_alias, nested_version] : candidate.dependencies)
                    pending.emplace_back(nested_alias, nested_version);
            }
        }
    }

    fs::path root_;
    Lockfile prior_;
    Lockfile result_;
    std::map<std::string, size_t> keys_;
    std::map<std::string, std::string> alias_names_;
    std::set<fs::path> visiting_;
};

inline std::set<std::string> active_lock_names(const Lockfile& lock) {
    std::set<std::string> names;
    for (const auto& entry : lock.entries) names.insert(entry.name);
    return names;
}

inline std::set<std::string> active_cache_entries(const Lockfile& lock) {
    std::set<std::string> names;
    for (const auto& entry : lock.entries) {
        names.insert(entry.name);
        if (!entry.git_revision.empty() && entry.git_revision.size() >= 12)
            names.insert(entry.name + "-" + entry.git_revision.substr(0, 12));
        if (entry.url.starts_with("path:")) {
            const auto relative = fs::path(entry.url.substr(5)).lexically_normal();
            names.insert(relative.filename().generic_string());
        }
    }
    return names;
}

inline bool is_build_cache_entry(const fs::path& path) {
    const auto name = path.filename().generic_string();
    return name == "build_cfg.keel" || name == "graph.key" || name == "files" ||
           name == "gen" || name == "actions" || name == "cas";
}

inline std::vector<std::string> find_orphan_cache(const fs::path& root, const Lockfile& lock) {
    std::vector<std::string> orphans;
    const auto cache = root / ".keel-cache";
    std::error_code ec;
    if (!fs::is_directory(fs::symlink_status(cache, ec))) return orphans;
    const auto active = active_cache_entries(lock);
    const auto active_names = active_lock_names(lock);
    std::vector<fs::path> entries;
    for (fs::directory_iterator it(cache, ec), end; !ec && it != end; it.increment(ec))
        entries.push_back(it->path());
    std::ranges::sort(entries, {}, [](const fs::path& path) { return path.generic_string(); });

    for (const auto& path : entries) {
        const auto status = fs::symlink_status(path, ec);
        if (ec || !fs::is_directory(status) || is_build_cache_entry(path)) continue;
        const auto name = path.filename().generic_string();
        if (active.contains(name)) continue;

        const auto manifest_path = path / "keel.mod";
        if (fs::is_regular_file(fs::symlink_status(manifest_path, ec))) {
            Manifest package;
            std::string contents;
            std::string read_error;
            contents = read_text(manifest_path, read_error);
            if (!read_error.empty()) continue;
            std::string parse_error;
            if (!parse_keel_mod(contents, package, parse_error)) continue;
            if (!active_names.contains(package.name)) orphans.push_back(normalized_relative(path, root));
        }
    }
    std::ranges::sort(orphans);
    return orphans;
}

inline bool remove_cache_entries(const fs::path& root, const std::vector<std::string>& relative,
                                 std::string& error) {
    for (const auto& name : relative) {
        std::error_code ec;
        fs::remove_all(root / name, ec);
        if (ec) {
            error = "cannot prune " + (root / name).string() + ": " + ec.message();
            return false;
        }
    }
    return true;
}

inline std::string root_string(const fs::path& path) {
    std::error_code ec;
    const auto canonical = fs::weakly_canonical(path, ec);
    return (ec ? path.lexically_normal() : canonical).generic_string();
}

inline bool locate_project(const fs::path& start, fs::path& root, std::string& error) {
    const auto input = start.empty() ? fs::current_path() : start;
    std::error_code ec;
    auto current = fs::absolute(input, ec);
    if (ec) {
        error = "cannot resolve tidy path: " + ec.message();
        return false;
    }
    if (fs::is_regular_file(fs::symlink_status(current, ec))) current = current.parent_path();
    current = current.lexically_normal();
    for (auto dir = current; !dir.empty(); dir = dir.parent_path()) {
        if (fs::is_regular_file(fs::symlink_status(dir / "keel.mod", ec))) {
            root = dir;
            return true;
        }
        if (dir == dir.parent_path()) break;
    }
    error = "cannot find keel.mod from " + input.string();
    return false;
}

inline void sort_unique(std::vector<std::string>& values) {
    std::ranges::sort(values);
    values.erase(std::unique(values.begin(), values.end()), values.end());
}

inline void print_report(const TidyReport& report, bool check_only, bool json) {
    if (json) {
        auto added = report.added_deps;
        auto removed = report.removed_deps;
        auto pruned = report.pruned_cache;
        auto unresolved = report.unresolved_imports;
        sort_unique(added);
        sort_unique(removed);
        sort_unique(pruned);
        sort_unique(unresolved);
        const auto array = [](const std::vector<std::string>& values) {
            std::string out = "[";
            for (size_t i = 0; i < values.size(); ++i) {
                if (i) out += ',';
                out += quote(values[i]);
            }
            return out + "]";
        };
        std::cout << "{\"root\":" << quote(report.root)
                  << ",\"changed\":" << (report.changed() ? "true" : "false")
                  << ",\"manifest_changed\":" << (report.manifest_changed ? "true" : "false")
                  << ",\"lockfile_changed\":" << (report.lockfile_changed ? "true" : "false")
                  << ",\"added_deps\":" << array(added)
                  << ",\"removed_deps\":" << array(removed)
                  << ",\"pruned_cache\":" << array(pruned)
                  << ",\"unresolved_imports\":" << array(unresolved)
                  << "}\n";
        return;
    }

    const auto verb = check_only ? "would " : "";
    for (const auto& dep : report.added_deps) std::cout << "tidy: " << verb << "add dependency " << dep << '\n';
    for (const auto& dep : report.removed_deps) std::cout << "tidy: " << verb << "remove dependency " << dep << '\n';
    for (const auto& entry : report.pruned_cache) std::cout << "tidy: " << verb << "prune " << entry << '\n';
    if (!report.unresolved_imports.empty()) {
        for (const auto& import : report.unresolved_imports)
            std::cerr << "tidy: unresolved import " << import << '\n';
    } else if (!report.changed()) {
        std::cout << "tidy: " << report.root << " is already tidy\n";
    }
}

}  // namespace tidy_detail

[[nodiscard]] inline TidyReport tidy_project(const std::filesystem::path& start_dir,
                                             const TidyOptions& opts, std::string& error) {
    namespace fs = std::filesystem;
    using namespace tidy_detail;

    error.clear();
    TidyReport report;
    fs::path root;
    if (!locate_project(start_dir, root, error)) return report;
    report.root = root_string(root);

    const auto manifest_path = root / "keel.mod";
    const auto original_manifest = read_text(manifest_path, error);
    if (!error.empty()) return report;
    Manifest manifest;
    if (!parse_keel_mod(original_manifest, manifest, error)) {
        error = manifest_path.string() + ": " + error;
        return report;
    }

    FileScan scan;
    for (const auto& file : collect_keel_files(root)) {
        if (!scan_keel_file(root, file, scan, error)) return report;
    }

    std::set<std::string> own_packages{manifest.name};
    own_packages.insert(scan.package_paths.begin(), scan.package_paths.end());
    std::set<std::string> external_imports;
    for (const auto& imported : scan.imports) {
        if (imported == "std" || imported.empty()) continue;
        if (imported == "x") {
            if (manifest.has_dependency_alias(imported)) external_imports.insert(imported);
            continue;
        }
        std::string full = imported;
        for (const auto& path : scan.import_paths) {
            if (path == imported || path.starts_with(imported + ".")) {
                full = path;
                break;
            }
        }
        if (local_import(imported, full, scan.local_modules, own_packages)) continue;
        external_imports.insert(imported);
    }

    const auto tidy_group = [&](std::map<std::string, ManifestDependency>& group) {
        for (auto it = group.begin(); it != group.end();) {
            const bool used = external_imports.contains(it->first) ||
                              external_imports.contains(it->second.package);
            if (used) {
                ++it;
                continue;
            }
            report.removed_deps.push_back(it->first);
            it = group.erase(it);
        }
    };
    tidy_group(manifest.deps);
    tidy_group(manifest.dev_deps);
    tidy_group(manifest.build_deps);
    for (auto it = manifest.dependencies.begin(); it != manifest.dependencies.end();) {
        if (external_imports.contains(*it)) {
            ++it;
            continue;
        }
        report.removed_deps.push_back(*it);
        it = manifest.dependencies.erase(it);
    }
    sort_unique(report.removed_deps);

    std::set<std::string> declared;
    for (const auto* group : {&manifest.deps, &manifest.dev_deps, &manifest.build_deps}) {
        for (const auto& [alias, dep] : *group) {
            declared.insert(alias);
            declared.insert(dep.package);
        }
    }
    declared.insert(manifest.dependencies.begin(), manifest.dependencies.end());

    Discovery discovery;
    if (!discover_local_packages(root, discovery, error)) return report;

    for (const auto& imported : external_imports) {
        if (declared.contains(imported)) continue;
        std::optional<LocalPackage> found;
        if (const auto it = discovery.workspace_packages.find(imported);
            it != discovery.workspace_packages.end()) {
            found = it->second;
        } else if (const auto sibling = find_sibling_package(root, imported, error)) {
            found = *sibling;
        } else if (const auto it = discovery.cache_packages.find(imported);
                   it != discovery.cache_packages.end()) {
            found = it->second;
        }
        if (!error.empty()) return report;
        if (!found) {
            report.unresolved_imports.push_back(imported);
            continue;
        }

        ManifestDependency dep;
        dep.package = imported;
        const auto relative = normalized_relative(found->dir, root);
        if (relative.empty()) {
            error = "cannot express local dependency `" + imported + "` as a relative path";
            return report;
        }
        dep.path = relative;
        dep.version = found->manifest.version;
        dep.fingerprint = found->manifest.fingerprint;
        manifest.deps.emplace(imported, std::move(dep));
        report.added_deps.push_back(imported);
        declared.insert(imported);
    }
    sort_unique(report.added_deps);
    sort_unique(report.unresolved_imports);

    const auto rendered_manifest = render_manifest(manifest);
    Manifest round_trip;
    std::string round_trip_error;
    if (!parse_keel_mod(rendered_manifest, round_trip, round_trip_error)) {
        error = "internal tidy manifest error: " + round_trip_error;
        return report;
    }
    report.manifest_changed = rendered_manifest != original_manifest;

    Lockfile prior;
    const auto lock_path = root / "keel.lock";
    std::string original_lock;
    std::error_code ec;
    const bool lock_exists = fs::is_regular_file(fs::symlink_status(lock_path, ec));
    if (lock_exists) {
        original_lock = read_text(lock_path, error);
        if (!error.empty()) return report;
        std::string lock_error;
        if (!read_fetch_lock(lock_path, prior, lock_error)) {
            error = "keel.lock: " + lock_error;
            return report;
        }
    }
    LockSynchronizer sync(root, prior);
    if (!sync.sync(manifest, error)) return report;
    const auto rendered_lock = serialize_keel_lock(sync.lock());
    report.lockfile_changed = !lock_exists ? !sync.lock().entries.empty() : rendered_lock != original_lock;

    report.pruned_cache = find_orphan_cache(root, sync.lock());

    if (!opts.check_only) {
        if (report.manifest_changed && !atomic_write(manifest_path, rendered_manifest, error))
            return report;
        if (report.lockfile_changed && !atomic_write(lock_path, rendered_lock, error))
            return report;
        if (!remove_cache_entries(root, report.pruned_cache, error)) return report;
    }
    return report;
}

inline int run_tidy_cli(int argc, char** argv) {
    using namespace tidy_detail;
    fs::path project;
    TidyOptions options;
    int index = 1;
    if (index < argc && std::string_view(argv[index]) == "tidy") ++index;
    for (; index < argc; ++index) {
        const std::string_view arg = argv[index];
        if (arg == "--check") {
            options.check_only = true;
        } else if (arg == "--json" || arg == "--format=json") {
            options.json = true;
        } else if (arg == "--help" || arg == "-h") {
            std::cout << "Usage: keelc tidy [project_dir] [--check] [--format=json|--json]\n";
            return 0;
        } else if (!arg.empty() && !arg.starts_with('-') && project.empty()) {
            project = arg;
        } else {
            std::cerr << "tidy: invalid argument: " << arg << '\n';
            return 2;
        }
    }

    std::string error;
    const auto report = tidy_project(project.empty() ? fs::path(".") : project, options, error);
    if (!error.empty()) {
        std::cerr << "tidy: " << error << '\n';
        return 2;
    }
    print_report(report, options.check_only, options.json);
    if (!report.unresolved_imports.empty()) return 1;
    if (options.check_only && report.changed()) return 1;
    return 0;
}

}  // namespace keel::build
