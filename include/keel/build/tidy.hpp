#pragma once

#include "keel/build/manifest.hpp"
#include "keel/build/options.hpp"
#include "keel/build/registry.hpp"
#include "keel/build/resolver.hpp"
#include "keel/build/fetch.hpp"
#include "keel/build/step_dag.hpp"
#include "keel/build/detail/build_lex.hpp"

#include <algorithm>
#include <array>
#include <chrono>
#include <cctype>
#include <cstdint>
#include <cstring>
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

#ifndef _WIN32
#include <fcntl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>
#endif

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
    return name == ".git" || name == "build" || name == "keel-out" || name == "kova-out" ||
           name == ".keel-cache" || name == ".kova-cache" || name == "node_modules" || name == "target";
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
        const auto filename = it->path().filename().generic_string();
        const auto ext = it->path().extension();
        if (fs::is_regular_file(status) && filename != "mod.kova" && (ext == ".keel" || ext == ".kova"))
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
    using detail::TokenKind;
    const auto scan = detail::BuildLexer(contents).scan();
    const auto& tokens = scan.tokens;
    const auto text = [&](size_t index) {
        return std::string(std::string_view(contents).substr(tokens[index].offset, tokens[index].length));
    };
    const auto skip_trivia = [&](size_t& index) {
        while (index < tokens.size()) {
            const auto kind = tokens[index].kind;
            if (kind == TokenKind::DocComment || kind == TokenKind::Semi) {
                ++index;
                continue;
            }
            break;
        }
    };

    for (size_t i = 0; i < tokens.size(); ++i) {
        if (tokens[i].kind == TokenKind::KwImport) {
            size_t j = i + 1;
            skip_trivia(j);
            if (j >= tokens.size() || tokens[j].kind != TokenKind::Ident) continue;
            std::vector<std::string> path{text(j++)};
            while (j < tokens.size() && tokens[j].kind == TokenKind::Dot) {
                ++j;
                if (j >= tokens.size()) break;
                if (tokens[j].kind == TokenKind::LBrace) break;
                if (tokens[j].kind != TokenKind::Ident) break;
                path.push_back(text(j++));
            }
            const auto full = join_path(path);
            if (!path.empty()) {
                out.imports.insert(path.front());
                out.import_paths.insert(full);
            }
        } else if (tokens[i].kind == TokenKind::KwPackage) {
            size_t j = i + 1;
            skip_trivia(j);
            std::vector<std::string> path;
            while (j < tokens.size()) {
                if (tokens[j].kind != TokenKind::Ident) break;
                path.push_back(text(j++));
                if (j >= tokens.size() || tokens[j].kind != TokenKind::Dot) break;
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
    bool is_kova = false;
    bool has_build_fn = false;
    std::string build_fn_source;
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
            if (component.find('*') != std::string::npos) {
                std::error_code ec;
                std::vector<fs::path> children;
                for (fs::directory_iterator it(base, ec), end; !ec && it != end; it.increment(ec)) {
                    const auto status = it->symlink_status(ec);
                    if (!ec && fs::is_directory(status) &&
                        match_workspace_glob(component, it->path().filename().generic_string())) {
                        children.push_back(it->path());
                    }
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

inline bool has_package_file(const fs::path& dir) {
    std::error_code ec;
    return fs::is_regular_file(fs::symlink_status(dir / "mod.kova", ec)) ||
           fs::is_regular_file(fs::symlink_status(dir / "keel.mod", ec));
}

inline bool load_local_package(const fs::path& dir, LocalPackage& out, std::string& error) {
    std::error_code ec;
    if (fs::is_regular_file(fs::symlink_status(dir / "mod.kova", ec))) {
        std::string contents = read_text(dir / "mod.kova", error);
        if (!error.empty()) return false;
        ModKovaDocument doc;
        std::string parse_error;
        if (!parse_mod_kova(contents, doc, parse_error)) {
            error = (dir / "mod.kova").string() + ": " + parse_error;
            return false;
        }
        if (!doc.mod_info.has_value()) {
            error = (dir / "mod.kova").string() + ": virtual workspace manifest has no mod_info";
            return false;
        }
        out.dir = dir;
        out.manifest = std::move(*doc.mod_info);
        out.is_kova = true;
        out.has_build_fn = doc.has_build_fn;
        out.build_fn_source = std::move(doc.build_fn_source);
        return true;
    }
    std::string contents = read_text(dir / "keel.mod", error);
    if (!error.empty()) return false;
    std::string parse_error;
    if (!parse_keel_mod(contents, out.manifest, parse_error)) {
        error = (dir / "keel.mod").string() + ": " + parse_error;
        return false;
    }
    out.dir = dir;
    out.is_kova = false;
    return true;
}

inline bool discover_workspace(const fs::path& root, WorkspaceManifest& work,
                               fs::path& workspace_root, std::string& error) {
    const auto norm_root = root.lexically_normal();
    for (auto dir = norm_root; !dir.empty(); dir = dir.parent_path()) {
        std::error_code ec;
        const auto kova_candidate = dir / "mod.kova";
        if (fs::is_regular_file(fs::symlink_status(kova_candidate, ec))) {
            std::string contents = read_text(kova_candidate, error);
            if (!error.empty()) return false;
            ModKovaDocument doc;
            if (!parse_mod_kova(contents, doc, error)) {
                error = kova_candidate.string() + ": " + error;
                return false;
            }
            if (doc.workspace.has_value()) {
                if (dir != norm_root) {
                    const auto rel = norm_root.lexically_relative(dir).generic_string();
                    if (is_workspace_path_excluded(*doc.workspace, rel)) return false;
                    bool matched = false;
                    for (const auto& pat : doc.workspace->members) {
                        for (const auto& cand : expand_workspace_member(dir, pat)) {
                            const auto cnorm = cand.lexically_normal();
                            if (cnorm == norm_root ||
                                norm_root.generic_string().starts_with(cnorm.generic_string() + "/")) {
                                matched = true;
                                break;
                            }
                        }
                        if (matched) break;
                    }
                    if (!matched) continue;
                }
                work = std::move(*doc.workspace);
                workspace_root = dir;
                return true;
            }
        }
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
            if (!has_package_file(dir)) return;
            const auto normalized = dir.lexically_normal();
            const auto rel = normalized.lexically_relative(workspace_root).generic_string();
            if (!rel.empty() && rel != "." && is_workspace_path_excluded(work, rel)) return;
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
            if (!has_package_file(dir)) continue;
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

    for (const auto* cache_name : {".keel-cache", ".kova-cache"}) {
        const auto cache = (workspace_root.empty() ? root : workspace_root) / cache_name;
        const auto local_cache = root / cache_name;
        for (const auto& probe_cache : {cache, local_cache}) {
            std::error_code ec;
            std::vector<fs::path> cache_dirs;
            for (fs::directory_iterator it(probe_cache, ec), end; !ec && it != end; it.increment(ec)) {
                const auto status = it->symlink_status(ec);
                if (!ec && fs::is_directory(status) && has_package_file(it->path())) {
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
        }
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
        if (!has_package_file(dir)) continue;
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
            if (name == ".git" || name == ".keel-cache" || name == "keel-out" ||
                name == ".kova-cache" || name == "kova-out")
                it.disable_recursion_pending();
            continue;
        }
        if (fs::is_symlink(status)) {
            error = "symbolic link in dependency tree: " + it->path().string();
            return {};
        }
        const auto ext = it->path().extension();
        if (fs::is_regular_file(status) &&
            (name == "keel.mod" || name == "mod.kova" || ext == ".keel" || ext == ".kova")) {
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

    bool sync(const Manifest& manifest, std::string& error, const fs::path& declaring_dir = {}) {
        const fs::path base = declaring_dir.empty() ? root_ : declaring_dir;
        for (const auto* group : {&manifest.deps, &manifest.dev_deps, &manifest.build_deps}) {
            for (const auto& [alias, dep] : *group) {
                std::string selected;
                if (!add_declared(base, alias, dep, selected, error)) return false;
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
        LocalPackage loaded;
        if (!load_local_package(source, loaded, error)) {
            visiting_.erase(source);
            return false;
        }
        const auto& package = loaded.manifest;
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
    return name == "build_cfg.keel" || name == "graph.key" || name == "graph.bin" ||
           name == "files" || name == "gen" || name == "actions" || name == "cas";
}

inline std::vector<std::string> find_orphan_cache(const fs::path& root, const Lockfile& lock,
                                                  std::string_view cache_dir_name = ".keel-cache") {
    std::vector<std::string> orphans;
    const auto cache = root / cache_dir_name;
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

        LocalPackage pkg;
        std::string load_error;
        if (has_package_file(path) && load_local_package(path, pkg, load_error)) {
            if (!active_names.contains(pkg.manifest.name)) {
                orphans.push_back(normalized_relative(path, root));
            }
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
        if (fs::is_regular_file(fs::symlink_status(dir / "mod.kova", ec)) ||
            fs::is_regular_file(fs::symlink_status(dir / "keel.mod", ec))) {
            root = dir;
            return true;
        }
        if (dir == dir.parent_path()) break;
    }
    error = "cannot find keel.mod or mod.kova from " + input.string();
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

    std::error_code ec;
    const bool is_kova = fs::is_regular_file(fs::symlink_status(root / "mod.kova", ec));
    const auto manifest_path = root / (is_kova ? "mod.kova" : "keel.mod");
    const auto original_manifest = read_text(manifest_path, error);
    if (!error.empty()) return report;
    Manifest manifest;
    ModKovaDocument kova_doc;
    if (is_kova) {
        if (!parse_mod_kova(original_manifest, kova_doc, error)) {
            error = manifest_path.string() + ": " + error;
            return report;
        }
        if (!kova_doc.mod_info.has_value()) {
            error = manifest_path.string() + ": virtual workspace root has no mod_info to tidy directly";
            return report;
        }
        manifest = *kova_doc.mod_info;
    } else if (!parse_keel_mod(original_manifest, manifest, error)) {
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

    WorkspaceManifest ws_manifest;
    fs::path ws_root;
    const bool in_ws = is_kova && discover_workspace(root, ws_manifest, ws_root, error);
    if (!error.empty()) return report;

    for (const auto& imported : external_imports) {
        if (declared.contains(imported)) continue;
        if (in_ws && ws_manifest.deps.contains(imported)) {
            ManifestDependency dep;
            dep.package = imported;
            dep.workspace = true;
            manifest.deps.emplace(imported, std::move(dep));
            report.added_deps.push_back(imported);
            declared.insert(imported);
            continue;
        }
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

    const std::string rendered_manifest = is_kova
        ? render_mod_kova(manifest, kova_doc.workspace ? &*kova_doc.workspace : nullptr, kova_doc.build_fn_source)
        : render_manifest(manifest);
    if (is_kova) {
        ModKovaDocument round_trip;
        std::string round_trip_error;
        if (!parse_mod_kova(rendered_manifest, round_trip, round_trip_error)) {
            error = "internal tidy mod.kova error: " + round_trip_error;
            return report;
        }
    } else {
        Manifest round_trip;
        std::string round_trip_error;
        if (!parse_keel_mod(rendered_manifest, round_trip, round_trip_error)) {
            error = "internal tidy manifest error: " + round_trip_error;
            return report;
        }
    }
    report.manifest_changed = rendered_manifest != original_manifest;

    const fs::path lock_owner = in_ws ? ws_root : root;
    const auto lock_path = lock_owner / (is_kova ? "kova.lock" : "keel.lock");
    Lockfile prior;
    std::string original_lock;
    const bool lock_exists = fs::is_regular_file(fs::symlink_status(lock_path, ec));
    if (lock_exists) {
        original_lock = read_text(lock_path, error);
        if (!error.empty()) return report;
        std::string lock_error;
        if (!read_fetch_lock(lock_path, prior, lock_error)) {
            error = lock_path.filename().string() + ": " + lock_error;
            return report;
        }
    }

    Manifest resolved_manifest = manifest;
    if (in_ws && !resolve_workspace_inheritance(resolved_manifest, ws_manifest,
                                                ws_root.string(), root.string(), error)) {
        return report;
    }

    LockSynchronizer sync(lock_owner, prior);
    if (!sync.sync(resolved_manifest, error, root)) return report;
    const auto rendered_lock = serialize_keel_lock(sync.lock());
    report.lockfile_changed = !lock_exists ? !sync.lock().entries.empty() : rendered_lock != original_lock;

    report.pruned_cache = find_orphan_cache(lock_owner, sync.lock(), is_kova ? ".kova-cache" : ".keel-cache");

    if (!opts.check_only) {
        if (report.manifest_changed && !atomic_write(manifest_path, rendered_manifest, error))
            return report;
        if (report.lockfile_changed && !atomic_write(lock_path, rendered_lock, error))
            return report;
        if (!remove_cache_entries(lock_owner, report.pruned_cache, error)) return report;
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

// ============================================================================
// Unified `mod.kova` Workspace Governance, `publish --dry-run`,
// `.kova-cache/graph.bin` Binary Snapshot (`mmap`), and Cross-Worktree Execution
// ============================================================================

struct KovaMemberPackage {
    std::string name;
    std::filesystem::path dir;
    std::string rel_dir;  // "." for hybrid root package, otherwise e.g. "services/gateway"
    Manifest raw_manifest;
    Manifest resolved_manifest;
    bool has_build_fn = false;
    std::string build_fn_source;
};

struct KovaWorkspaceLayout {
    bool in_workspace = false;
    bool excluded_from_parent_workspace = false;
    std::filesystem::path workspace_root;
    std::filesystem::path current_dir;
    std::filesystem::path lockfile_path;
    std::filesystem::path cache_dir;
    std::optional<WorkspaceManifest> workspace;
    std::vector<KovaMemberPackage> members;
};

struct WorkspaceScopeOptions {
    bool all_workspace = false;
    std::vector<std::string> package_specs;
};

struct PublishOptions {
    std::string package_spec;
    bool dry_run = true;
};

struct PublishPlan {
    std::string package_name;
    std::filesystem::path package_dir;
    Manifest rewritten_manifest;
    std::string rendered_mod_kova;
    std::string tree_hash;
};

struct MemberGraphTarget {
    std::string package_name;
    std::string rel_dir;
    StepId compile_lib_step = kInvalidStep;
    StepId compile_exe_step = kInvalidStep;
    StepId check_step = kInvalidStep;
    StepId test_step = kInvalidStep;
    std::vector<std::string> member_deps;
};

struct GraphSnapshotStats {
    bool cache_hit = false;
    bool used_mmap = false;
    uint64_t elapsed_us = 0;
    uint32_t evaluated_build_scripts = 0;
    uint32_t total_members = 0;
    size_t snapshot_bytes = 0;
};

struct WorkspaceGraphSnapshot {
    StepDag dag;
    std::map<std::string, MemberGraphTarget> member_targets;
    std::map<std::string, std::string> cli_flags;
    std::string target_triple;
    uint64_t input_fingerprint = 0;
};

enum class WorkspaceCommand : uint8_t {
    Fetch,
    Check,
    Build,
    Test,
};

struct WorkspaceRunOptions {
    WorkspaceCommand command = WorkspaceCommand::Build;
    WorkspaceScopeOptions scope;
    std::string target_triple = "x86_64-unknown-linux-gnu";
    std::map<std::string, std::string> cli_flags;
    std::filesystem::path global_cache_root;
    FetchOptions fetch_options{};
};

struct WorkspaceRunResult {
    std::filesystem::path workspace_root;
    std::filesystem::path lockfile_path;
    std::filesystem::path local_cache_dir;
    std::vector<std::string> selected_packages;
    std::vector<std::string> executed_packages;
    GraphSnapshotStats graph_stats;
    CacheMetrics cache_metrics;
};

[[nodiscard]] inline std::string kova_workspace_virtual_prefix(std::string_view pkg_name) {
    return "/kova-ws/" + std::string(pkg_name);
}

[[nodiscard]] inline std::string kova_package_virtual_prefix(std::string_view name,
                                                             std::string_view version,
                                                             std::string_view hash) {
    std::string_view digest = hash;
    if (digest.starts_with("blake3-")) digest.remove_prefix(7);
    if (digest.size() > 8) digest = digest.substr(0, 8);
    std::string out = "/kova-pkg/" + std::string(name);
    if (!version.empty()) out += "@" + std::string(version);
    if (!digest.empty()) out += "-" + std::string(digest);
    return out;
}

namespace kova_ws_detail {

namespace fs = std::filesystem;

inline void apply_ws_overrides(Manifest& mod, const WorkspaceManifest& work,
                               const fs::path& ws_root, const fs::path& pkg_dir) {
    for (auto* group : {&mod.deps, &mod.build_deps, &mod.dev_deps}) {
        for (auto& [alias, dep] : *group) {
            auto found = work.overrides.find(alias);
            if (found == work.overrides.end() && !dep.package.empty()) {
                found = work.overrides.find(dep.package);
            }
            if (found == work.overrides.end()) continue;
            const auto abs_target = (ws_root / fs::path(found->second)).lexically_normal();
            std::error_code ec;
            fs::path rel = fs::relative(abs_target, pkg_dir, ec);
            if (ec || rel.empty()) rel = abs_target.lexically_relative(pkg_dir);
            dep.path = rel.lexically_normal().generic_string();
            dep.url.clear();
            dep.git.clear();
            dep.rev.clear();
            dep.hash.clear();
        }
    }
}

inline bool load_kova_member(const fs::path& pkg_dir, const fs::path& ws_root,
                             const WorkspaceManifest* workspace,
                             KovaMemberPackage& out, std::string& error) {
    std::error_code ec;
    const auto kova_path = pkg_dir / "mod.kova";
    if (!fs::is_regular_file(fs::symlink_status(kova_path, ec))) {
        error = "missing mod.kova in " + pkg_dir.string();
        return false;
    }
    const auto text = tidy_detail::read_text(kova_path, error);
    if (!error.empty()) return false;
    ModKovaDocument doc;
    if (!parse_mod_kova(text, doc, error)) {
        error = kova_path.string() + ": " + error;
        return false;
    }
    if (!doc.mod_info.has_value()) {
        error = kova_path.string() + ": expected `pub const mod_info` in package manifest";
        return false;
    }
    out.dir = pkg_dir;
    out.name = doc.mod_info->name;
    if (pkg_dir == ws_root) {
        out.rel_dir = ".";
    } else {
        out.rel_dir = pkg_dir.lexically_relative(ws_root).generic_string();
    }
    out.raw_manifest = *doc.mod_info;
    out.resolved_manifest = *doc.mod_info;
    out.has_build_fn = doc.has_build_fn;
    out.build_fn_source = std::move(doc.build_fn_source);

    if (workspace != nullptr) {
        if (!resolve_workspace_inheritance(out.resolved_manifest, *workspace,
                                           ws_root.string(), pkg_dir.string(), error)) {
            return false;
        }
        apply_ws_overrides(out.resolved_manifest, *workspace, ws_root, pkg_dir);
    } else {
        for (const auto* group : {&out.resolved_manifest.deps,
                                  &out.resolved_manifest.build_deps,
                                  &out.resolved_manifest.dev_deps}) {
            for (const auto& [alias, dep] : *group) {
                if (dep.workspace) {
                    error = "package `" + out.name + "` dependency `" + alias +
                            "` uses `.workspace` inheritance without an enclosing workspace";
                    return false;
                }
            }
        }
    }
    return true;
}

inline std::array<uint8_t, 32> hex_to_bytes32(std::string_view hex) {
    std::array<uint8_t, 32> out{};
    if (hex.starts_with("blake3-")) hex.remove_prefix(7);
    if (hex.size() < 64) return out;
    for (size_t i = 0; i < 32; ++i) {
        unsigned val = 0;
        for (size_t j = 0; j < 2; ++j) {
            const char c = hex[i * 2 + j];
            const unsigned nibble = (c >= '0' && c <= '9') ? static_cast<unsigned>(c - '0')
                                  : (c >= 'a' && c <= 'f') ? static_cast<unsigned>(c - 'a' + 10)
                                  : static_cast<unsigned>(c - 'A' + 10);
            val = (val << 4) | nibble;
        }
        out[i] = static_cast<uint8_t>(val);
    }
    return out;
}

inline std::array<uint8_t, 32> hash_directory_listing(const fs::path& dir) {
    std::error_code ec;
    if (!fs::is_directory(fs::symlink_status(dir, ec)) || ec) {
        return hex_to_bytes32(blake3_hex("kova.dir.absent"));
    }
    std::vector<std::string> entries;
    for (fs::directory_iterator it(dir, ec), end; !ec && it != end; it.increment(ec)) {
        const auto st = it->symlink_status(ec);
        if (ec) continue;
        const auto fname = it->path().filename().generic_string();
        if (tidy_detail::skipped_directory(fname) || fname == "kova.lock" || fname == "keel.lock" ||
            fname.starts_with(".keel-")) {
            continue;
        }
        char tag = fs::is_directory(st) ? 'D' : (fs::is_regular_file(st) ? 'F' : 'O');
        entries.push_back(std::string(1, tag) + ":" + fname);
    }
    std::ranges::sort(entries);
    std::string framed = "kova.dir.v1";
    for (const auto& entry : entries) {
        framed += ";" + std::to_string(entry.size()) + ":" + entry;
    }
    return hex_to_bytes32(blake3_hex(framed));
}

inline bool hash_file_bytes32(const fs::path& file, uint64_t& size_out, std::array<uint8_t, 32>& digest_out) {
    std::ifstream in(file, std::ios::binary | std::ios::ate);
    if (!in) return false;
    const auto end_pos = in.tellg();
    if (end_pos < 0) return false;
    size_out = static_cast<uint64_t>(end_pos);
    in.seekg(0);
    std::string buf(static_cast<size_t>(size_out), '\0');
    if (size_out > 0 && !in.read(buf.data(), static_cast<std::streamsize>(size_out))) return false;
    digest_out = hex_to_bytes32(blake3_hex(buf));
    return true;
}

struct BinaryWriter {
    std::string buf;

    void u8(uint8_t v) { buf.push_back(static_cast<char>(v)); }
    void boolean(bool v) { u8(v ? 1 : 0); }
    void u32(uint32_t v) {
        for (int i = 0; i < 4; ++i) buf.push_back(static_cast<char>((v >> (i * 8)) & 0xFFu));
    }
    void u64(uint64_t v) {
        for (int i = 0; i < 8; ++i) buf.push_back(static_cast<char>((v >> (i * 8)) & 0xFFu));
    }
    void bytes32(const std::array<uint8_t, 32>& b) {
        buf.append(reinterpret_cast<const char*>(b.data()), 32);
    }
    void str(std::string_view s) {
        u32(static_cast<uint32_t>(s.size()));
        buf.append(s.data(), s.size());
    }
    void str_vec(const std::vector<std::string>& v) {
        u32(static_cast<uint32_t>(v.size()));
        for (const auto& s : v) str(s);
    }
    void str_map(const std::map<std::string, std::string>& m) {
        u32(static_cast<uint32_t>(m.size()));
        for (const auto& [k, v] : m) {
            str(k);
            str(v);
        }
    }
    void lazy_path(const LazyPath& lp) {
        u32(lp.producer);
        str(lp.rel_path);
        boolean(lp.is_generated);
    }
};

struct BinaryReader {
    const uint8_t* data = nullptr;
    size_t size = 0;
    size_t pos = 0;

    bool need(size_t n) const noexcept { return pos + n <= size; }
    bool u8(uint8_t& v) noexcept {
        if (!need(1)) return false;
        v = data[pos++];
        return true;
    }
    bool boolean(bool& v) noexcept {
        uint8_t raw = 0;
        if (!u8(raw) || raw > 1) return false;
        v = (raw == 1);
        return true;
    }
    bool u32(uint32_t& v) noexcept {
        if (!need(4)) return false;
        v = 0;
        for (int i = 0; i < 4; ++i) v |= static_cast<uint32_t>(data[pos++]) << (i * 8);
        return true;
    }
    bool u64(uint64_t& v) noexcept {
        if (!need(8)) return false;
        v = 0;
        for (int i = 0; i < 8; ++i) v |= static_cast<uint64_t>(data[pos++]) << (i * 8);
        return true;
    }
    bool bytes32(std::array<uint8_t, 32>& b) noexcept {
        if (!need(32)) return false;
        std::memcpy(b.data(), data + pos, 32);
        pos += 32;
        return true;
    }
    bool str(std::string& s) {
        uint32_t len = 0;
        if (!u32(len) || !need(len)) return false;
        s.assign(reinterpret_cast<const char*>(data + pos), len);
        pos += len;
        return true;
    }
    bool str_vec(std::vector<std::string>& v) {
        uint32_t count = 0;
        if (!u32(count) || count > 100000) return false;
        v.clear();
        v.reserve(count);
        for (uint32_t i = 0; i < count; ++i) {
            std::string item;
            if (!str(item)) return false;
            v.push_back(std::move(item));
        }
        return true;
    }
    bool str_map(std::map<std::string, std::string>& m) {
        uint32_t count = 0;
        if (!u32(count) || count > 100000) return false;
        m.clear();
        for (uint32_t i = 0; i < count; ++i) {
            std::string k, v;
            if (!str(k) || !str(v)) return false;
            m.emplace(std::move(k), std::move(v));
        }
        return true;
    }
    bool lazy_path(LazyPath& lp) {
        return u32(lp.producer) && str(lp.rel_path) && boolean(lp.is_generated);
    }
};

struct MappedGraphFile {
    const uint8_t* ptr = nullptr;
    size_t len = 0;
    bool is_mmap = false;
    std::string fallback_buf;
#ifndef _WIN32
    int fd = -1;
#endif

    ~MappedGraphFile() {
#ifndef _WIN32
        if (is_mmap && ptr != nullptr && len > 0) {
            ::munmap(const_cast<uint8_t*>(ptr), len);
        }
        if (fd >= 0) ::close(fd);
#endif
    }

    bool open(const fs::path& path) {
#ifndef _WIN32
        fd = ::open(path.c_str(), O_RDONLY);
        if (fd < 0) return false;
        struct stat st{};
        if (::fstat(fd, &st) != 0 || st.st_size <= 0) return false;
        len = static_cast<size_t>(st.st_size);
        void* mapped = ::mmap(nullptr, len, PROT_READ, MAP_PRIVATE, fd, 0);
        if (mapped != MAP_FAILED) {
            ptr = static_cast<const uint8_t*>(mapped);
            is_mmap = true;
            return true;
        }
#endif
        std::string err;
        fallback_buf = tidy_detail::read_text(path, err);
        if (!err.empty() || fallback_buf.empty()) return false;
        ptr = reinterpret_cast<const uint8_t*>(fallback_buf.data());
        len = fallback_buf.size();
        is_mmap = false;
        return true;
    }
};

struct FastStatStamp {
    bool exists = false;
    uint64_t ino = 0;
    uint64_t size = 0;
    int64_t mtime_sec = 0;
    int64_t mtime_nsec = 0;

    bool operator==(const FastStatStamp&) const noexcept = default;
};

inline FastStatStamp probe_stat_stamp(const fs::path& p) noexcept {
    FastStatStamp out;
#ifndef _WIN32
    struct stat st{};
    if (::lstat(p.c_str(), &st) != 0) return out;
    out.exists = true;
    out.ino = static_cast<uint64_t>(st.st_ino);
    out.size = static_cast<uint64_t>(st.st_size);
#ifdef __APPLE__
    out.mtime_sec = static_cast<int64_t>(st.st_mtimespec.tv_sec);
    out.mtime_nsec = static_cast<int64_t>(st.st_mtimespec.tv_nsec);
#else
    out.mtime_sec = static_cast<int64_t>(st.st_mtim.tv_sec);
    out.mtime_nsec = static_cast<int64_t>(st.st_mtim.tv_nsec);
#endif
#else
    std::error_code ec;
    const auto st = fs::symlink_status(p, ec);
    if (ec || !fs::exists(st)) return out;
    out.exists = true;
    if (fs::is_regular_file(st)) out.size = static_cast<uint64_t>(fs::file_size(p, ec));
    const auto wt = fs::last_write_time(p, ec);
    if (!ec) out.mtime_nsec = static_cast<int64_t>(wt.time_since_epoch().count());
#endif
    return out;
}

struct WatchedFileDigest {
    std::string rel_path;
    FastStatStamp stamp;
    std::array<uint8_t, 32> blake3{};
};

struct WatchedDirDigest {
    std::string rel_path;
    FastStatStamp stamp;
    std::array<uint8_t, 32> listing_blake3{};
};

inline constexpr std::string_view kGraphBinMagic = "KOVAGRP1";
inline constexpr uint32_t kGraphBinVersion = 2;

inline std::string serialize_graph_bin(const WorkspaceGraphSnapshot& snap,
                                       const std::vector<WatchedFileDigest>& files,
                                       const std::vector<WatchedDirDigest>& dirs) {
    BinaryWriter w;
    w.buf.append(kGraphBinMagic.data(), kGraphBinMagic.size());
    w.u32(kGraphBinVersion);
    w.u64(snap.input_fingerprint);
    w.str(snap.target_triple);
    w.str_map(snap.cli_flags);

    w.u32(static_cast<uint32_t>(files.size()));
    for (const auto& f : files) {
        w.str(f.rel_path);
        w.boolean(f.stamp.exists);
        w.u64(f.stamp.ino);
        w.u64(f.stamp.size);
        w.u64(static_cast<uint64_t>(f.stamp.mtime_sec));
        w.u64(static_cast<uint64_t>(f.stamp.mtime_nsec));
        w.bytes32(f.blake3);
    }

    w.u32(static_cast<uint32_t>(dirs.size()));
    for (const auto& d : dirs) {
        w.str(d.rel_path);
        w.boolean(d.stamp.exists);
        w.u64(d.stamp.ino);
        w.u64(d.stamp.size);
        w.u64(static_cast<uint64_t>(d.stamp.mtime_sec));
        w.u64(static_cast<uint64_t>(d.stamp.mtime_nsec));
        w.bytes32(d.listing_blake3);
    }

    const auto& steps = snap.dag.steps();
    w.u32(static_cast<uint32_t>(steps.size()));
    for (const auto& s : steps) {
        w.u32(s.id);
        w.str(s.name);
        w.u8(static_cast<uint8_t>(s.kind));
        w.boolean(s.side_effect);
        w.str(s.output_path);
        w.u32(static_cast<uint32_t>(s.deps.size()));
        for (const StepId dep : s.deps) w.u32(dep);
        w.u32(static_cast<uint32_t>(s.inputs.size()));
        for (const auto& in : s.inputs) w.lazy_path(in);
        w.str_vec(s.outputs);
        w.str(s.target);
        w.str(s.optimize);
        w.str_vec(s.args);
        w.u32(static_cast<uint32_t>(s.modules.size()));
        for (const auto& [alias, lp] : s.modules) {
            w.str(alias);
            w.lazy_path(lp);
        }
        w.str_map(s.generated_files);
        w.str_map(s.package_dependencies);
        w.u32(static_cast<uint32_t>(s.native_sources.size()));
        for (const auto& ns : s.native_sources) {
            w.lazy_path(ns.path);
            w.str_vec(ns.flags);
        }
        w.u32(static_cast<uint32_t>(s.include_paths.size()));
        for (const auto& inc : s.include_paths) w.lazy_path(inc);
        w.str_vec(s.system_libraries);
        w.boolean(s.shared_library);
    }

    w.u32(static_cast<uint32_t>(snap.member_targets.size()));
    for (const auto& [name, mt] : snap.member_targets) {
        w.str(name);
        w.str(mt.rel_dir);
        w.u32(mt.compile_lib_step);
        w.u32(mt.compile_exe_step);
        w.u32(mt.check_step);
        w.u32(mt.test_step);
        w.str_vec(mt.member_deps);
    }
    return std::move(w.buf);
}

inline bool try_load_graph_bin_mmap(const fs::path& workspace_root,
                                    const fs::path& graph_bin_path,
                                    std::string_view expected_triple,
                                    const std::map<std::string, std::string>& expected_flags,
                                    WorkspaceGraphSnapshot& out,
                                    bool& used_mmap,
                                    size_t& bytes_read) {
    MappedGraphFile mapped;
    if (!mapped.open(graph_bin_path) || mapped.len < kGraphBinMagic.size() + 4) return false;
    if (std::memcmp(mapped.ptr, kGraphBinMagic.data(), kGraphBinMagic.size()) != 0) return false;

    BinaryReader r{mapped.ptr, mapped.len, kGraphBinMagic.size()};
    uint32_t version = 0;
    if (!r.u32(version) || version != kGraphBinVersion) return false;

    WorkspaceGraphSnapshot candidate;
    if (!r.u64(candidate.input_fingerprint) ||
        !r.str(candidate.target_triple) ||
        !r.str_map(candidate.cli_flags)) {
        return false;
    }
    if (candidate.target_triple != expected_triple || candidate.cli_flags != expected_flags) {
        return false;
    }

    uint32_t file_count = 0;
    if (!r.u32(file_count) || file_count > 100000) return false;
    for (uint32_t i = 0; i < file_count; ++i) {
        std::string rel;
        FastStatStamp expected_stamp;
        uint64_t sec_u64 = 0, nsec_u64 = 0;
        std::array<uint8_t, 32> expected_digest{};
        if (!r.str(rel) || !r.boolean(expected_stamp.exists) ||
            !r.u64(expected_stamp.ino) || !r.u64(expected_stamp.size) ||
            !r.u64(sec_u64) || !r.u64(nsec_u64) || !r.bytes32(expected_digest)) {
            return false;
        }
        expected_stamp.mtime_sec = static_cast<int64_t>(sec_u64);
        expected_stamp.mtime_nsec = static_cast<int64_t>(nsec_u64);
        const fs::path abs_path = rel == "." ? workspace_root : (workspace_root / rel);
        const auto cur_stamp = probe_stat_stamp(abs_path);
        if (!cur_stamp.exists || cur_stamp.size != expected_stamp.size) return false;
        if (!(cur_stamp == expected_stamp)) {
            uint64_t actual_size = 0;
            std::array<uint8_t, 32> actual_digest{};
            if (!hash_file_bytes32(abs_path, actual_size, actual_digest) ||
                actual_size != expected_stamp.size || actual_digest != expected_digest) {
                return false;
            }
        }
    }

    uint32_t dir_count = 0;
    if (!r.u32(dir_count) || dir_count > 100000) return false;
    for (uint32_t i = 0; i < dir_count; ++i) {
        std::string rel;
        FastStatStamp expected_stamp;
        uint64_t sec_u64 = 0, nsec_u64 = 0;
        std::array<uint8_t, 32> expected_listing{};
        if (!r.str(rel) || !r.boolean(expected_stamp.exists) ||
            !r.u64(expected_stamp.ino) || !r.u64(expected_stamp.size) ||
            !r.u64(sec_u64) || !r.u64(nsec_u64) || !r.bytes32(expected_listing)) {
            return false;
        }
        expected_stamp.mtime_sec = static_cast<int64_t>(sec_u64);
        expected_stamp.mtime_nsec = static_cast<int64_t>(nsec_u64);
        const fs::path abs_dir = rel == "." ? workspace_root : (workspace_root / rel);
        const auto cur_stamp = probe_stat_stamp(abs_dir);
        if (cur_stamp.exists != expected_stamp.exists) return false;
        if (cur_stamp.exists && !(cur_stamp == expected_stamp)) {
            if (hash_directory_listing(abs_dir) != expected_listing) return false;
        }
    }

    uint32_t step_count = 0;
    if (!r.u32(step_count) || step_count > 500000) return false;
    for (uint32_t i = 0; i < step_count; ++i) {
        BuildStep s;
        uint32_t recorded_id = 0;
        uint8_t kind_raw = 0;
        if (!r.u32(recorded_id) || recorded_id != i ||
            !r.str(s.name) || !r.u8(kind_raw) || kind_raw > static_cast<uint8_t>(StepKind::SystemCommand) ||
            !r.boolean(s.side_effect) || !r.str(s.output_path)) {
            return false;
        }
        s.kind = static_cast<StepKind>(kind_raw);

        uint32_t dep_count = 0;
        if (!r.u32(dep_count) || dep_count > step_count) return false;
        s.deps.reserve(dep_count);
        for (uint32_t j = 0; j < dep_count; ++j) {
            StepId dep = 0;
            if (!r.u32(dep)) return false;
            s.deps.push_back(dep);
        }

        uint32_t in_count = 0;
        if (!r.u32(in_count) || in_count > 100000) return false;
        s.inputs.reserve(in_count);
        for (uint32_t j = 0; j < in_count; ++j) {
            LazyPath lp;
            if (!r.lazy_path(lp)) return false;
            s.inputs.push_back(std::move(lp));
        }

        if (!r.str_vec(s.outputs) || !r.str(s.target) || !r.str(s.optimize) || !r.str_vec(s.args)) {
            return false;
        }

        uint32_t mod_count = 0;
        if (!r.u32(mod_count) || mod_count > 100000) return false;
        for (uint32_t j = 0; j < mod_count; ++j) {
            std::string alias;
            LazyPath lp;
            if (!r.str(alias) || !r.lazy_path(lp)) return false;
            s.modules.emplace(std::move(alias), std::move(lp));
        }

        if (!r.str_map(s.generated_files) || !r.str_map(s.package_dependencies)) return false;

        uint32_t ns_count = 0;
        if (!r.u32(ns_count) || ns_count > 100000) return false;
        s.native_sources.reserve(ns_count);
        for (uint32_t j = 0; j < ns_count; ++j) {
            NativeSource ns;
            if (!r.lazy_path(ns.path) || !r.str_vec(ns.flags)) return false;
            s.native_sources.push_back(std::move(ns));
        }

        uint32_t inc_count = 0;
        if (!r.u32(inc_count) || inc_count > 100000) return false;
        s.include_paths.reserve(inc_count);
        for (uint32_t j = 0; j < inc_count; ++j) {
            LazyPath lp;
            if (!r.lazy_path(lp)) return false;
            s.include_paths.push_back(std::move(lp));
        }

        if (!r.str_vec(s.system_libraries) || !r.boolean(s.shared_library)) return false;
        (void)candidate.dag.add_step(std::move(s));
    }

    uint32_t mt_count = 0;
    if (!r.u32(mt_count) || mt_count > 100000) return false;
    for (uint32_t i = 0; i < mt_count; ++i) {
        MemberGraphTarget mt;
        if (!r.str(mt.package_name) || !r.str(mt.rel_dir) ||
            !r.u32(mt.compile_lib_step) || !r.u32(mt.compile_exe_step) ||
            !r.u32(mt.check_step) || !r.u32(mt.test_step) ||
            !r.str_vec(mt.member_deps)) {
            return false;
        }
        const std::string key = mt.package_name;
        candidate.member_targets.emplace(key, std::move(mt));
    }
    if (r.pos != r.size) return false;

    used_mmap = mapped.is_mmap;
    bytes_read = mapped.len;
    out = std::move(candidate);
    return true;
}

}  // namespace kova_ws_detail

[[nodiscard]] inline bool discover_kova_workspace(const std::filesystem::path& start_dir,
                                                  KovaWorkspaceLayout& out,
                                                  std::string& error) {
    namespace fs = std::filesystem;
    using namespace kova_ws_detail;
    error.clear();
    out = {};

    const auto input = start_dir.empty() ? fs::current_path() : start_dir;
    std::error_code ec;
    auto current = fs::weakly_canonical(input, ec);
    if (ec) {
        error = "cannot resolve path " + input.string() + ": " + ec.message();
        return false;
    }
    if (fs::is_regular_file(fs::symlink_status(current, ec))) current = current.parent_path();
    current = current.lexically_normal();

    fs::path nearest;
    for (auto dir = current; !dir.empty(); dir = dir.parent_path()) {
        if (fs::is_regular_file(fs::symlink_status(dir / "mod.kova", ec))) {
            nearest = dir;
            break;
        }
        if (dir == dir.parent_path()) break;
    }
    if (nearest.empty()) {
        error = "cannot find mod.kova from " + input.string();
        return false;
    }
    out.current_dir = nearest;

    // Walk upward from `nearest` looking for a `mod.kova` declaring `pub const workspace`.
    for (auto dir = nearest; !dir.empty(); dir = dir.parent_path()) {
        const auto candidate = dir / "mod.kova";
        if (fs::is_regular_file(fs::symlink_status(candidate, ec))) {
            const auto text = tidy_detail::read_text(candidate, error);
            if (!error.empty()) return false;
            ModKovaDocument doc;
            if (!parse_mod_kova(text, doc, error)) {
                error = candidate.string() + ": " + error;
                return false;
            }
            if (doc.workspace.has_value()) {
                std::vector<fs::path> expanded_dirs;
                std::set<fs::path> seen_dirs;
                for (const auto& pat : doc.workspace->members) {
                    for (const auto& mdir : tidy_detail::expand_workspace_member(dir, pat)) {
                        const auto norm = fs::weakly_canonical(mdir, ec).lexically_normal();
                        if (ec || !fs::is_directory(fs::symlink_status(norm, ec))) {
                            ec.clear();
                            continue;
                        }
                        const auto rel = norm.lexically_relative(dir).generic_string();
                        if (rel.empty() || rel.starts_with("..") ||
                            is_workspace_path_excluded(*doc.workspace, rel)) {
                            continue;
                        }
                        if (!fs::is_regular_file(fs::symlink_status(norm / "mod.kova", ec))) continue;
                        if (seen_dirs.insert(norm).second) expanded_dirs.push_back(norm);
                    }
                }

                if (dir != nearest) {
                    const auto rel = nearest.lexically_relative(dir).generic_string();
                    if (is_workspace_path_excluded(*doc.workspace, rel)) {
                        out.excluded_from_parent_workspace = true;
                        break;
                    }
                    if (!seen_dirs.contains(nearest)) {
                        if (dir == dir.parent_path()) break;
                        continue;
                    }
                }

                out.in_workspace = true;
                out.workspace_root = dir;
                out.lockfile_path = dir / "kova.lock";
                out.cache_dir = dir / ".kova-cache";
                out.workspace = std::move(*doc.workspace);

                std::set<std::string> member_names;
                if (doc.mod_info.has_value()) {
                    KovaMemberPackage root_pkg;
                    if (!load_kova_member(dir, dir, &*out.workspace, root_pkg, error)) return false;
                    member_names.insert(root_pkg.name);
                    out.members.push_back(std::move(root_pkg));
                }
                for (const auto& mdir : expanded_dirs) {
                    if (mdir == dir) continue;
                    KovaMemberPackage member;
                    if (!load_kova_member(mdir, dir, &*out.workspace, member, error)) return false;
                    if (!member_names.insert(member.name).second) {
                        error = "duplicate package name `" + member.name + "` in workspace";
                        return false;
                    }
                    out.members.push_back(std::move(member));
                }
                return true;
            }
        }
        if (dir == dir.parent_path()) break;
    }

    // Standalone package (or explicitly excluded from parent workspace).
    out.in_workspace = false;
    out.workspace_root = nearest;
    out.lockfile_path = nearest / "kova.lock";
    out.cache_dir = nearest / ".kova-cache";
    KovaMemberPackage single;
    if (!load_kova_member(nearest, nearest, nullptr, single, error)) return false;
    out.members.push_back(std::move(single));
    return true;
}

[[nodiscard]] inline bool resolve_kova_target_packages(const KovaWorkspaceLayout& layout,
                                                       const WorkspaceScopeOptions& scope,
                                                       std::vector<std::string>& selected_names,
                                                       std::string& error) {
    error.clear();
    selected_names.clear();
    if (layout.members.empty()) {
        error = "workspace contains no member packages";
        return false;
    }

    if (scope.all_workspace) {
        for (const auto& m : layout.members) selected_names.push_back(m.name);
        return true;
    }

    if (!scope.package_specs.empty()) {
        std::set<std::string> seen;
        for (const auto& spec : scope.package_specs) {
            bool matched_any = false;
            for (const auto& m : layout.members) {
                if (m.name == spec || match_workspace_glob(spec, m.name) ||
                    match_workspace_glob(spec, m.rel_dir)) {
                    matched_any = true;
                    if (seen.insert(m.name).second) selected_names.push_back(m.name);
                }
            }
            if (!matched_any) {
                error = "package specification `" + spec + "` did not match any workspace member";
                return false;
            }
        }
        return true;
    }

    if (layout.current_dir != layout.workspace_root) {
        for (const auto& m : layout.members) {
            if (m.dir == layout.current_dir) {
                selected_names.push_back(m.name);
                return true;
            }
        }
        error = "current directory is not a registered workspace member";
        return false;
    }

    if (layout.workspace.has_value() && !layout.workspace->default_members.empty()) {
        std::set<std::string> seen;
        for (const auto& pat : layout.workspace->default_members) {
            for (const auto& m : layout.members) {
                if (m.name == pat || match_workspace_glob(pat, m.rel_dir) ||
                    match_workspace_glob(pat, m.name)) {
                    if (seen.insert(m.name).second) selected_names.push_back(m.name);
                }
            }
        }
        if (selected_names.empty()) {
            error = "`workspace.default_members` matched no workspace packages";
            return false;
        }
        return true;
    }

    // Virtual workspace root defaults to all members; hybrid root package defaults to root package.
    for (const auto& m : layout.members) {
        if (m.rel_dir == ".") {
            selected_names.push_back(m.name);
            return true;
        }
    }
    for (const auto& m : layout.members) selected_names.push_back(m.name);
    return true;
}

[[nodiscard]] inline bool publish_kova_package(const std::filesystem::path& start_dir,
                                               const PublishOptions& opts,
                                               PublishPlan& out,
                                               std::string& error) {
    namespace fs = std::filesystem;
    error.clear();
    out = {};

    KovaWorkspaceLayout layout;
    if (!discover_kova_workspace(start_dir, layout, error)) return false;

    const KovaMemberPackage* target = nullptr;
    if (!opts.package_spec.empty()) {
        for (const auto& m : layout.members) {
            if (m.name == opts.package_spec) {
                target = &m;
                break;
            }
        }
        if (!target) {
            error = "publish target package `" + opts.package_spec + "` not found in workspace";
            return false;
        }
    } else if (layout.current_dir != layout.workspace_root || layout.members.size() == 1) {
        for (const auto& m : layout.members) {
            if (m.dir == layout.current_dir) {
                target = &m;
                break;
            }
        }
        if (!target && layout.members.size() == 1) target = &layout.members.front();
    } else {
        for (const auto& m : layout.members) {
            if (m.rel_dir == ".") {
                target = &m;
                break;
            }
        }
        if (!target) {
            error = "virtual workspace root requires `-p <package>` for publish";
            return false;
        }
    }

    if (!target->raw_manifest.publish || !target->raw_manifest.has_explicit_version ||
        target->raw_manifest.version == "0.0.0") {
        error = "package `" + target->name + "` does not declare a publishable version";
        return false;
    }

    std::map<fs::path, const KovaMemberPackage*> members_by_dir;
    for (const auto& m : layout.members) members_by_dir.emplace(m.dir, &m);

    Lockfile lock;
    std::string ignored_lock_err;
    if (fs::is_regular_file(layout.lockfile_path)) {
        (void)read_fetch_lock(layout.lockfile_path, lock, ignored_lock_err);
    }

    MinVerResolver resolver;
    if (layout.workspace.has_value()) {
        for (const auto& [name, override_rel] : layout.workspace->overrides) {
            resolver.add_workspace_override(name, (layout.workspace_root / override_rel).lexically_normal().generic_string());
        }
    }
    for (const auto& m : layout.members) {
        for (const auto* group : {&m.resolved_manifest.deps, &m.resolved_manifest.build_deps}) {
            for (const auto& [alias, dep] : *group) {
                if (!dep.git.empty()) continue;
                std::optional<SemVer> local_ver;
                if (!dep.path.empty()) {
                    std::error_code ec;
                    const auto dep_dir = fs::weakly_canonical(m.dir / dep.path, ec).lexically_normal();
                    if (const auto it = members_by_dir.find(dep_dir); it != members_by_dir.end()) {
                        SemVer parsed;
                        if (SemVer::parse(it->second->raw_manifest.version, parsed)) local_ver = parsed;
                    } else if (fs::is_regular_file(dep_dir / "mod.kova")) {
                        KovaMemberPackage ext_local;
                        if (kova_ws_detail::load_kova_member(dep_dir, dep_dir, nullptr, ext_local, error)) {
                            SemVer parsed;
                            if (SemVer::parse(ext_local.raw_manifest.version, parsed)) local_ver = parsed;
                        }
                    }
                }
                std::string req_err;
                if (!resolver.add_requirement(m.name, alias, dep, req_err, local_ver)) {
                    error = req_err;
                    return false;
                }
            }
        }
    }
    ResolutionGraph resolved_graph;
    if (!resolver.resolve(resolved_graph, error)) return false;

    Manifest published = target->resolved_manifest;
    if (published.fingerprint == 0) {
        published.fingerprint = generate_fingerprint(published.name);
    }

    auto rewrite_dep_table = [&](std::map<std::string, ManifestDependency>& table, bool is_dev) -> bool {
        for (auto it = table.begin(); it != table.end();) {
            auto& [alias, dep] = *it;
            dep.workspace = false;

            if (!dep.git.empty()) {
                if (is_dev) {
                    it = table.erase(it);
                    continue;
                }
                error = "cannot publish `" + published.name + "`: dependency `" + alias +
                        "` uses a Git source instead of a registry version";
                return false;
            }

            if (!dep.path.empty()) {
                std::error_code ec;
                const auto dep_dir = fs::weakly_canonical(target->dir / dep.path, ec).lexically_normal();
                Manifest target_dep_mod;
                if (const auto mem_it = members_by_dir.find(dep_dir); mem_it != members_by_dir.end()) {
                    target_dep_mod = mem_it->second->raw_manifest;
                } else {
                    KovaMemberPackage local_pkg;
                    if (!kova_ws_detail::load_kova_member(dep_dir, dep_dir, nullptr, local_pkg, error)) {
                        return false;
                    }
                    target_dep_mod = std::move(local_pkg.raw_manifest);
                }

                if (!target_dep_mod.publish || !target_dep_mod.has_explicit_version ||
                    target_dep_mod.version == "0.0.0") {
                    if (is_dev) {
                        it = table.erase(it);
                        continue;
                    }
                    error = "cannot publish `" + published.name + "`: local path dependency `" +
                            target_dep_mod.name + "` does not declare a publishable version";
                    return false;
                }

                dep.package = target_dep_mod.name;
                dep.version = target_dep_mod.version;
                dep.fingerprint = target_dep_mod.fingerprint != 0
                    ? target_dep_mod.fingerprint
                    : generate_fingerprint(target_dep_mod.name);
                dep.path.clear();
            } else {
                if (const auto alias_it = resolved_graph.alias_map.find(target->name + "::" + alias);
                    alias_it != resolved_graph.alias_map.end()) {
                    for (const auto& pkg : resolved_graph.packages) {
                        if (pkg.mangled_id == alias_it->second) {
                            dep.version = pkg.selected_version.str();
                            if (pkg.fingerprint != 0) dep.fingerprint = pkg.fingerprint;
                            break;
                        }
                    }
                }
                for (const auto& entry : lock.entries) {
                    if (entry.name == dep.package && tidy_detail::version_matches(dep.version, entry.version)) {
                        dep.version = entry.version;
                        if (entry.fingerprint != 0) dep.fingerprint = entry.fingerprint;
                        break;
                    }
                }
                if (dep.version.empty()) {
                    error = "cannot publish `" + published.name + "`: dependency `" + alias + "` has no version";
                    return false;
                }
            }
            ++it;
        }
        return true;
    };

    if (!rewrite_dep_table(published.deps, false) ||
        !rewrite_dep_table(published.build_deps, false) ||
        !rewrite_dep_table(published.dev_deps, true)) {
        return false;
    }

    const std::string rendered = render_mod_kova(
        published, nullptr, target->has_build_fn ? std::string_view(target->build_fn_source) : std::string_view{});

    ModKovaDocument standalone_check;
    if (!parse_mod_kova(rendered, standalone_check, error) || !standalone_check.mod_info.has_value()) {
        error = "internal publish rewrite validation failed: " + error;
        return false;
    }
    for (const auto* grp : {&standalone_check.mod_info->deps, &standalone_check.mod_info->build_deps}) {
        for (const auto& [alias, dep] : *grp) {
            if (dep.workspace || !dep.path.empty()) {
                error = "internal publish rewrite left unresolved workspace/path on `" + alias + "`";
                return false;
            }
        }
    }

    out.package_name = published.name;
    out.package_dir = target->dir;
    out.rewritten_manifest = std::move(published);
    out.rendered_mod_kova = rendered;
    out.tree_hash = compute_package_tree_hash(target->dir.string(), target->raw_manifest.paths);
    if (!opts.dry_run) {
        const auto archive_dir = layout.cache_dir / "publish" /
                                 (out.package_name + "-" + out.rewritten_manifest.version);
        if (!tidy_detail::atomic_write(archive_dir / "mod.kova", out.rendered_mod_kova, error)) {
            return false;
        }
    }
    return true;
}

[[nodiscard]] inline PathVirtualizer make_kova_workspace_virtualizer(
    const KovaWorkspaceLayout& layout,
    const Lockfile& lock,
    const std::filesystem::path& global_cache_root = {}) {
    namespace fs = std::filesystem;
    PathVirtualizer virt;
    for (const auto& m : layout.members) {
        virt.add_mapping(m.dir.generic_string(), kova_workspace_virtual_prefix(m.name));
    }
    for (const auto& entry : lock.entries) {
        if (entry.url.starts_with("path:")) continue;
        const auto vprefix = kova_package_virtual_prefix(entry.name, entry.version, entry.hash);
        virt.add_mapping((layout.cache_dir / (entry.name + "-" + entry.version)).generic_string(), vprefix);
        if (!entry.git_revision.empty() && entry.git_revision.size() >= 12) {
            virt.add_mapping(
                (layout.cache_dir / (entry.name + "-" + entry.git_revision.substr(0, 12))).generic_string(),
                vprefix);
        }
        if (!global_cache_root.empty()) {
            std::string_view hex = entry.hash;
            if (hex.starts_with("blake3-")) hex.remove_prefix(7);
            if (hex.size() == 64) {
                virt.add_mapping(
                    GlobalCacheLayout(global_cache_root).package_path(hex).generic_string(),
                    vprefix);
            }
        }
    }
    return virt;
}

[[nodiscard]] inline bool load_or_build_workspace_graph(
    const std::filesystem::path& start_dir,
    const std::string& target_triple,
    const std::map<std::string, std::string>& cli_flags,
    WorkspaceGraphSnapshot& out,
    GraphSnapshotStats& stats,
    std::string& error) {
    namespace fs = std::filesystem;
    using namespace kova_ws_detail;
    error.clear();
    stats = {};
    const auto t0 = std::chrono::steady_clock::now();

    std::error_code ec;
    const auto canon_start = fs::weakly_canonical(start_dir.empty() ? fs::current_path() : start_dir, ec)
                                 .lexically_normal();
    if (ec) {
        error = "cannot resolve workspace directory: " + ec.message();
        return false;
    }

    const auto direct_graph_bin = canon_start / ".kova-cache" / "graph.bin";
    if (fs::is_regular_file(fs::symlink_status(direct_graph_bin, ec)) && !ec) {
        bool used_mmap = false;
        size_t snap_bytes = 0;
        if (try_load_graph_bin_mmap(canon_start, direct_graph_bin, target_triple, cli_flags,
                                    out, used_mmap, snap_bytes)) {
            const auto t1 = std::chrono::steady_clock::now();
            stats.cache_hit = true;
            stats.used_mmap = used_mmap;
            stats.elapsed_us = static_cast<uint64_t>(
                std::chrono::duration_cast<std::chrono::microseconds>(t1 - t0).count());
            stats.evaluated_build_scripts = 0;
            stats.total_members = static_cast<uint32_t>(out.member_targets.size());
            stats.snapshot_bytes = snap_bytes;
            return true;
        }
    }

    KovaWorkspaceLayout layout;
    if (!discover_kova_workspace(canon_start, layout, error)) return false;

    const auto ws_graph_bin = layout.cache_dir / "graph.bin";
    if (layout.workspace_root != canon_start &&
        fs::is_regular_file(fs::symlink_status(ws_graph_bin, ec)) && !ec) {
        bool used_mmap = false;
        size_t snap_bytes = 0;
        if (try_load_graph_bin_mmap(layout.workspace_root, ws_graph_bin, target_triple, cli_flags,
                                    out, used_mmap, snap_bytes)) {
            const auto t1 = std::chrono::steady_clock::now();
            stats.cache_hit = true;
            stats.used_mmap = used_mmap;
            stats.elapsed_us = static_cast<uint64_t>(
                std::chrono::duration_cast<std::chrono::microseconds>(t1 - t0).count());
            stats.evaluated_build_scripts = 0;
            stats.total_members = static_cast<uint32_t>(out.member_targets.size());
            stats.snapshot_bytes = snap_bytes;
            return true;
        }
    }

    WorkspaceGraphSnapshot built;
    built.target_triple = target_triple;
    built.cli_flags = cli_flags;

    std::vector<WatchedFileDigest> watched_files;
    std::set<std::string> seen_files;
    std::vector<WatchedDirDigest> watched_dirs;
    std::set<std::string> seen_dirs;

    const auto record_file = [&](const fs::path& abs_file) -> bool {
        const std::string rel = abs_file == layout.workspace_root
            ? "." : abs_file.lexically_relative(layout.workspace_root).generic_string();
        if (!seen_files.insert(rel).second) return true;
        WatchedFileDigest d;
        d.rel_path = rel;
        d.stamp = probe_stat_stamp(abs_file);
        uint64_t actual_sz = 0;
        if (!hash_file_bytes32(abs_file, actual_sz, d.blake3)) {
            error = "cannot hash manifest file " + abs_file.string();
            return false;
        }
        d.stamp.size = actual_sz;
        watched_files.push_back(std::move(d));
        return true;
    };

    const auto record_dir = [&](const fs::path& abs_dir) {
        const std::string rel = abs_dir == layout.workspace_root
            ? "." : abs_dir.lexically_relative(layout.workspace_root).generic_string();
        if (!seen_dirs.insert(rel).second) return;
        watched_dirs.push_back({rel, probe_stat_stamp(abs_dir), hash_directory_listing(abs_dir)});
    };

    if (!record_file(layout.workspace_root / "mod.kova")) return false;
    record_dir(layout.workspace_root);
    if (layout.workspace.has_value()) {
        for (const auto& pat : layout.workspace->members) {
            const auto slash = pat.find('/');
            if (slash != std::string::npos) {
                const auto prefix = pat.substr(0, slash);
                if (prefix.find('*') == std::string::npos) record_dir(layout.workspace_root / prefix);
            }
        }
    }

    std::map<fs::path, std::string> dir_to_member;
    for (const auto& m : layout.members) dir_to_member.emplace(m.dir, m.name);

    std::set<std::string> host_cmd_allowlist;
    if (layout.workspace.has_value()) {
        host_cmd_allowlist.insert(layout.workspace->only_host_build_deps.begin(),
                                  layout.workspace->only_host_build_deps.end());
    }

    uint32_t evaluated_scripts = 0;
    for (const auto& member : layout.members) {
        if (!record_file(member.dir / "mod.kova")) return false;
        record_dir(member.dir / "src");
        record_dir(member.dir / "tests");
        record_dir(member.dir / "benches");

        StepDag local_dag;
        BuildEvalResult eval_res;
        if (member.has_build_fn) {
            ++evaluated_scripts;
            BuildEvalDomain domain;
            domain.target_triple = target_triple;
            domain.host_triple = target_triple;
            domain.flags = cli_flags;
            BuildOptions opts;
            if (!domain.evaluate(member.build_fn_source, member.resolved_manifest,
                                 local_dag, opts, eval_res, error)) {
                error = member.name + ": " + error;
                return false;
            }
            if (layout.workspace.has_value()) {
                for (const auto& s : local_dag.steps()) {
                    if (s.kind == StepKind::SystemCommand &&
                        !layout.workspace->only_host_build_deps.empty() &&
                        !host_cmd_allowlist.contains(member.name)) {
                        error = "package `" + member.name +
                                "` invokes host system command, which is not permitted by `workspace.only_host_build_deps`";
                        return false;
                    }
                }
            }
        } else {
            const auto def_layout = synthesize_default_dag(member.dir.string(), member.resolved_manifest);
            if (!synthesize_default_step_dag(def_layout, member.resolved_manifest, target_triple,
                                             local_dag, eval_res, error)) {
                error = member.name + ": " + error;
                return false;
            }
        }

        const StepId base_offset = static_cast<StepId>(built.dag.steps().size());
        const std::string vprefix = "kova-ws/" + member.name;
        MemberGraphTarget mt;
        mt.package_name = member.name;
        mt.rel_dir = member.rel_dir;

        for (auto step : local_dag.steps()) {
            step.name = member.name + ":" + step.name;
            if (!step.output_path.empty()) {
                step.output_path = member.name + "/" + step.output_path;
            }
            for (auto& d : step.deps) d += base_offset;
            for (auto& in : step.inputs) {
                if (in.is_generated) {
                    in.producer += base_offset;
                    in.rel_path = member.name + "/" + in.rel_path;
                } else {
                    in.rel_path = vprefix + "/" + in.rel_path;
                }
            }
            for (auto& out_p : step.outputs) out_p = member.name + "/" + out_p;
            {
                std::map<std::string, std::string> prefixed_gen;
                for (auto& [gen_path, gen_bytes] : step.generated_files) {
                    prefixed_gen.emplace(member.name + "/" + gen_path, std::move(gen_bytes));
                }
                step.generated_files = std::move(prefixed_gen);
            }
            for (auto& [mod_alias, lp] : step.modules) {
                if (lp.is_generated) {
                    lp.producer += base_offset;
                    lp.rel_path = member.name + "/" + lp.rel_path;
                } else {
                    lp.rel_path = vprefix + "/" + lp.rel_path;
                }
            }
            for (auto& ns : step.native_sources) {
                if (ns.path.is_generated) {
                    ns.path.producer += base_offset;
                    ns.path.rel_path = member.name + "/" + ns.path.rel_path;
                } else {
                    ns.path.rel_path = vprefix + "/" + ns.path.rel_path;
                }
            }
            for (auto& inc : step.include_paths) {
                if (inc.is_generated) {
                    inc.producer += base_offset;
                    inc.rel_path = member.name + "/" + inc.rel_path;
                } else {
                    inc.rel_path = vprefix + "/" + inc.rel_path;
                }
            }
            const StepId global_id = built.dag.add_step(std::move(step));
            const auto& added = built.dag.steps()[global_id];
            if (added.kind == StepKind::CompileLib && mt.compile_lib_step == kInvalidStep) {
                mt.compile_lib_step = global_id;
            } else if (added.kind == StepKind::CompileExe && mt.compile_exe_step == kInvalidStep) {
                mt.compile_exe_step = global_id;
            } else if (added.kind == StepKind::CompileTest && mt.test_step == kInvalidStep) {
                mt.test_step = global_id;
            }
        }

        if (mt.compile_lib_step == kInvalidStep && mt.compile_exe_step == kInvalidStep) {
            BuildStep lib_step;
            lib_step.name = member.name + ":compile:lib:" + member.name;
            lib_step.kind = StepKind::CompileLib;
            lib_step.target = target_triple;
            lib_step.output_path = member.name + "/kova-out/lib/lib" + member.name + ".a";
            lib_step.inputs.push_back({kInvalidStep, vprefix + "/src/lib.kova", false});
            mt.compile_lib_step = built.dag.add_step(std::move(lib_step));
        }

        BuildStep check_step;
        check_step.name = member.name + ":check";
        check_step.kind = StepKind::Aggregate;
        if (mt.compile_lib_step != kInvalidStep) check_step.deps.push_back(mt.compile_lib_step);
        if (mt.compile_exe_step != kInvalidStep) check_step.deps.push_back(mt.compile_exe_step);
        mt.check_step = built.dag.add_step(std::move(check_step));

        if (mt.test_step == kInvalidStep) {
            BuildStep test_agg;
            test_agg.name = member.name + ":test";
            test_agg.kind = StepKind::CompileTest;
            test_agg.target = target_triple;
            test_agg.output_path = member.name + "/kova-out/test/" + member.name + "_test";
            if (mt.compile_lib_step != kInvalidStep) test_agg.deps.push_back(mt.compile_lib_step);
            if (mt.compile_exe_step != kInvalidStep) test_agg.deps.push_back(mt.compile_exe_step);
            mt.test_step = built.dag.add_step(std::move(test_agg));
        }

        std::set<std::string> mdeps;
        for (const auto* grp : {&member.resolved_manifest.deps, &member.resolved_manifest.build_deps}) {
            for (const auto& [alias, dep] : *grp) {
                if (dep.path.empty()) continue;
                const auto dep_dir = fs::weakly_canonical(member.dir / dep.path, ec).lexically_normal();
                if (const auto found = dir_to_member.find(dep_dir); found != dir_to_member.end() &&
                    found->second != member.name) {
                    mdeps.insert(found->second);
                }
            }
        }
        mt.member_deps.assign(mdeps.begin(), mdeps.end());
        built.member_targets.emplace(member.name, std::move(mt));
    }

    for (const auto& [pkg_name, mt] : built.member_targets) {
        for (const auto& dep_pkg : mt.member_deps) {
            const auto prod_it = built.member_targets.find(dep_pkg);
            if (prod_it == built.member_targets.end()) continue;
            const StepId prod_step = prod_it->second.compile_lib_step != kInvalidStep
                ? prod_it->second.compile_lib_step
                : prod_it->second.check_step;
            if (mt.compile_lib_step != kInvalidStep) built.dag.depend_on(mt.compile_lib_step, prod_step);
            if (mt.compile_exe_step != kInvalidStep) built.dag.depend_on(mt.compile_exe_step, prod_step);
            if (mt.check_step != kInvalidStep) built.dag.depend_on(mt.check_step, prod_step);
            if (mt.test_step != kInvalidStep) built.dag.depend_on(mt.test_step, prod_step);
        }
    }

    if (!built.dag.validate(error)) return false;

    std::string fp_material = "kova.graph.fp.v1|" + target_triple;
    for (const auto& [k, v] : cli_flags) fp_material += "|" + k + "=" + v;
    for (const auto& f : watched_files) {
        fp_material += "|F:" + f.rel_path + ":" + std::to_string(f.stamp.size) + ":";
        fp_material.append(reinterpret_cast<const char*>(f.blake3.data()), 32);
    }
    for (const auto& d : watched_dirs) {
        fp_material += "|D:" + d.rel_path + ":";
        fp_material.append(reinterpret_cast<const char*>(d.listing_blake3.data()), 32);
    }
    built.input_fingerprint = semantic_id_64(blake3_hex(fp_material), "graph.bin");

    fs::create_directories(layout.cache_dir, ec);
    for (auto& d : watched_dirs) {
        const fs::path abs_dir = d.rel_path == "." ? layout.workspace_root : (layout.workspace_root / d.rel_path);
        d.stamp = probe_stat_stamp(abs_dir);
    }
    const std::string raw_bin = serialize_graph_bin(built, watched_files, watched_dirs);
    if (!tidy_detail::atomic_write(ws_graph_bin, raw_bin, error)) return false;

    const auto t1 = std::chrono::steady_clock::now();
    stats.cache_hit = false;
    stats.used_mmap = false;
    stats.elapsed_us = static_cast<uint64_t>(
        std::chrono::duration_cast<std::chrono::microseconds>(t1 - t0).count());
    stats.evaluated_build_scripts = evaluated_scripts;
    stats.total_members = static_cast<uint32_t>(layout.members.size());
    stats.snapshot_bytes = raw_bin.size();
    out = std::move(built);
    return true;
}

[[nodiscard]] inline bool run_kova_workspace_command(const std::filesystem::path& start_dir,
                                                     const WorkspaceRunOptions& opts,
                                                     WorkspaceRunResult& out,
                                                     std::string& error) {
    namespace fs = std::filesystem;
    error.clear();
    out = {};

    KovaWorkspaceLayout layout;
    if (!discover_kova_workspace(start_dir, layout, error)) return false;
    out.workspace_root = layout.workspace_root;
    out.lockfile_path = layout.lockfile_path;
    out.local_cache_dir = layout.cache_dir;

    if (opts.command == WorkspaceCommand::Fetch || !fs::is_regular_file(layout.lockfile_path)) {
        if (!fetch_dependencies(start_dir, opts.fetch_options, error)) return false;
        if (opts.command == WorkspaceCommand::Fetch) {
            (void)resolve_kova_target_packages(layout, opts.scope, out.selected_packages, error);
            return error.empty();
        }
    }

    Lockfile lock;
    if (fs::is_regular_file(layout.lockfile_path)) {
        if (!read_fetch_lock(layout.lockfile_path, lock, error)) return false;
    }

    WorkspaceGraphSnapshot graph;
    if (!load_or_build_workspace_graph(layout.workspace_root, opts.target_triple, opts.cli_flags,
                                       graph, out.graph_stats, error)) {
        return false;
    }

    if (!resolve_kova_target_packages(layout, opts.scope, out.selected_packages, error)) {
        return false;
    }

    BuildStep root_goal;
    root_goal.name = "workspace:goal";
    root_goal.kind = StepKind::Aggregate;
    for (const auto& pkg_name : out.selected_packages) {
        const auto mt_it = graph.member_targets.find(pkg_name);
        if (mt_it == graph.member_targets.end()) {
            error = "missing graph target for package `" + pkg_name + "`";
            return false;
        }
        const auto& mt = mt_it->second;
        if (opts.command == WorkspaceCommand::Check) {
            root_goal.deps.push_back(mt.check_step);
        } else if (opts.command == WorkspaceCommand::Test) {
            root_goal.deps.push_back(mt.test_step);
        } else {
            if (mt.compile_exe_step != kInvalidStep) root_goal.deps.push_back(mt.compile_exe_step);
            if (mt.compile_lib_step != kInvalidStep) root_goal.deps.push_back(mt.compile_lib_step);
        }
    }
    const StepId goal_id = graph.dag.add_step(std::move(root_goal));
    const auto scheduled = graph.dag.prune_and_schedule(goal_id);

    std::map<std::string, const KovaMemberPackage*> member_by_name;
    for (const auto& m : layout.members) member_by_name.emplace(m.name, &m);

    const fs::path global_root = opts.global_cache_root.empty()
        ? resolve_global_cache_root() : opts.global_cache_root;
    ActionCache action_cache(global_root, layout.cache_dir);
    const auto virtualizer = make_kova_workspace_virtualizer(layout, lock, global_root);
    action_cache.set_path_virtualizer(virtualizer);

    std::map<std::string, std::string> member_bmeta_digests;
    std::set<std::string> seen_executed;

    std::string flags_key;
    for (const auto& [k, v] : opts.cli_flags) flags_key += k + "=" + v + ";";
    const std::string options_key = blake3_hex(flags_key + "|cmd=" +
                                               std::to_string(static_cast<unsigned>(opts.command)));

    for (const StepId sid : scheduled) {
        if (sid == goal_id) continue;
        const auto& step = graph.dag.steps()[sid];
        if (step.kind == StepKind::Aggregate) continue;

        const auto colon = step.name.find(':');
        if (colon == std::string::npos) continue;
        const std::string pkg_name = step.name.substr(0, colon);
        const auto mem_it = member_by_name.find(pkg_name);
        if (mem_it == member_by_name.end()) continue;
        const KovaMemberPackage& member = *mem_it->second;

        const std::string action_unit_key = pkg_name + ":" +
            (step.kind == StepKind::CompileTest ? "test" :
             step.kind == StepKind::CompileExe  ? "exe"  : "lib");
        if (!seen_executed.insert(action_unit_key).second) continue;

        if (std::ranges::find(out.executed_packages, pkg_name) == out.executed_packages.end()) {
            out.executed_packages.push_back(pkg_name);
        }

        ActionSpec spec;
        spec.toolchain = "kovac-0.4";
        spec.target = opts.target_triple;
        spec.options_key = options_key;

        BuildStep cache_step = step;
        cache_step.side_effect = false;
        const std::string dag_prefix = "kova-ws/" + pkg_name + "/";
        for (auto& in : cache_step.inputs) {
            if (!in.is_generated && in.rel_path.starts_with(dag_prefix)) {
                in.rel_path = (member.dir / in.rel_path.substr(dag_prefix.size())).generic_string();
            }
        }

        for (const auto& src_file : tidy_detail::collect_keel_files(member.dir)) {
            const std::string content = tidy_detail::read_text(src_file, error);
            if (!error.empty()) return false;
            spec.inputs.emplace(src_file.generic_string(), blake3_hex(content));
        }
        for (const auto& in : cache_step.inputs) {
            if (!spec.inputs.contains(in.rel_path)) {
                spec.inputs.emplace(in.rel_path, blake3_hex("kova.input|" + virtualizer.virtualize(in.rel_path)));
            }
        }

        if (const auto mt_it = graph.member_targets.find(pkg_name); mt_it != graph.member_targets.end()) {
            for (const auto& dep_pkg : mt_it->second.member_deps) {
                if (const auto bm = member_bmeta_digests.find(dep_pkg); bm != member_bmeta_digests.end()) {
                    spec.inputs.emplace(kova_workspace_virtual_prefix(dep_pkg) + "/out/" + dep_pkg + ".bmeta",
                                        bm->second);
                }
            }
        }

        for (const auto* grp : {&member.resolved_manifest.deps, &member.resolved_manifest.build_deps}) {
            for (const auto& [alias, dep] : *grp) {
                if (!dep.path.empty()) continue;
                for (const auto& entry : lock.entries) {
                    if (entry.name == dep.package) {
                        const auto vpkg = kova_package_virtual_prefix(entry.name, entry.version, entry.hash);
                        spec.inputs.emplace(vpkg + "/package.digest",
                                            blake3_hex(entry.hash + "|" + entry.version));
                        break;
                    }
                }
            }
        }

        CachedActionResult cached_out;
        const bool ok = action_cache.run(
            cache_step,
            spec,
            [&](ActionOutputs& outputs, std::string& exec_err) -> bool {
                (void)exec_err;
                std::map<std::string, std::string> v_inputs;
                for (const auto& [in_path, in_digest] : spec.inputs) {
                    v_inputs.emplace(virtualizer.virtualize(in_path), in_digest);
                }
                std::string summary = "kova.cgu.v1|" + pkg_name + "|" + opts.target_triple;
                for (const auto& [vin_path, in_digest] : v_inputs) {
                    summary += "|" + vin_path + "=" + in_digest;
                }
                const std::string cgu_bytes = "CGU:" + blake3_hex(summary);
                const std::string bmeta_bytes = "BMETA:" + pkg_name + ":" + blake3_hex("pub|" + summary);
                std::set<std::string> out_paths;
                if (!cache_step.output_path.empty()) out_paths.insert(cache_step.output_path);
                for (const auto& op : cache_step.outputs) {
                    if (!op.empty()) out_paths.insert(op);
                }
                if (out_paths.empty()) {
                    out_paths.insert("kova-ws/" + pkg_name + "/out/" + pkg_name + ".o");
                }
                for (const auto& op : out_paths) {
                    outputs.artifacts.emplace(op, cgu_bytes);
                }
                outputs.public_bmeta = bmeta_bytes;
                return true;
            },
            cached_out,
            error);
        if (!ok) return false;

        if (cached_out.public_bmeta.has_value()) {
            member_bmeta_digests[pkg_name] = *cached_out.public_bmeta;
        }
    }

    out.cache_metrics = action_cache.metrics();
    return true;
}

}  // namespace keel::build
