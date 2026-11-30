#include "keel/build/fetch.hpp"
#include "keel/build/global_cache.hpp"
#include "keel/build/resolver.hpp"
#include "keel/build/detail/build_lex.hpp"
#include "keel/common/json.hpp"

#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <random>
#include <set>

#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include <windows.h>
#include <process.h>
#else
#include <spawn.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <cerrno>
extern char** environ;
#endif

namespace keel::build {
namespace {

namespace fs = std::filesystem;
using detail::Token;
using detail::TokenKind;
using detail::decode_string_literal;

struct GitSource {
    std::string url;
    std::string selector;
    std::string ref;
};

using GitSources = std::map<std::pair<std::string, std::string>, GitSource>;

std::string read_fetch_file(const fs::path& path) {
    std::ifstream input(path, std::ios::binary);
    if (!input) throw std::runtime_error("cannot open " + path.string());
    std::ostringstream contents;
    contents << input.rdbuf();
    if (input.bad()) throw std::runtime_error("cannot read " + path.string());
    return std::move(contents).str();
}

bool has_regular_file(const fs::path& path) {
    std::error_code ec;
    return fs::is_regular_file(fs::symlink_status(path, ec)) && !ec;
}

fs::path package_manifest_file(const fs::path& root) {
    if (has_regular_file(root / "mod.kova")) return root / "mod.kova";
    return root / "keel.mod";
}

// Rewrites Git selector shorthands (`git` + `branch`/`tag`/short `rev` without `hash`)
// in either `keel.mod` or `mod.kova` before delegating to the strict static parser.
std::string rewrite_git_dependency_selectors(const fs::path& path, std::string contents,
                                             std::string_view section_prefix,
                                             GitSources& git_sources) {
    const SourceFile source(path.string(), contents);
    auto scanned = detail::BuildLexer(source.text()).scan();
    auto& tokens = scanned.tokens;
    std::erase_if(tokens, [](const Token& token) {
        return token.is_synthetic_semi() || token.kind == TokenKind::DocComment;
    });

    struct Object {
        std::string field;
        size_t git = 0;
        size_t selector = 0;
    };
    std::vector<Object> objects;
    std::vector<std::tuple<size_t, size_t, std::string_view>> edits;
    const auto raw = [&](size_t i) { return source.text().substr(tokens[i].offset, tokens[i].length); };
    const auto key = [&](size_t i) -> std::string {
        return tokens[i].kind == TokenKind::StringLit ? decode_string_literal(raw(i)) : std::string(raw(i));
    };
    const auto fail = [&](std::string_view message) {
        throw std::runtime_error(path.string() + ": " + std::string(message));
    };

    for (size_t i = 0; i + 1 < tokens.size(); ++i) {
        const auto kind = tokens[i].kind;
        if (kind == TokenKind::LBrace || kind == TokenKind::LBracket || kind == TokenKind::LParen) {
            size_t field = i;
            if (field && tokens[field - 1].kind == TokenKind::Dot) --field;
            if (field && (raw(field - 1) == "Mod" || raw(field - 1) == "Workspace")) --field;
            const bool has_key = field >= 2 && (tokens[field - 1].kind == TokenKind::Colon ||
                                                tokens[field - 1].kind == TokenKind::Eq);
            objects.push_back({has_key ? key(field - 2) : ""});
            continue;
        }
        if (objects.size() < 3) {
            if ((kind == TokenKind::RBrace || kind == TokenKind::RBracket || kind == TokenKind::RParen) &&
                !objects.empty()) objects.pop_back();
            continue;
        }
        const auto& root_obj = objects[0].field;
        const auto& group = objects[1].field;
        const bool matching_section = section_prefix.empty() ? root_obj.empty() : (root_obj == section_prefix);
        const bool dependency = matching_section && objects.size() == 3 &&
            (group == "deps" || group == "build_deps" || group == "dev_deps");
        auto& object = objects.back();
        if (kind == TokenKind::RBrace || kind == TokenKind::RBracket || kind == TokenKind::RParen) {
            if (dependency && object.git) {
                const auto value = [&](size_t field) {
                    if ((tokens[field - 1].kind != TokenKind::LBrace && tokens[field - 1].kind != TokenKind::Comma) ||
                        tokens[field + 2].kind != TokenKind::StringLit ||
                        (tokens[field + 3].kind != TokenKind::Comma && tokens[field + 3].kind != TokenKind::RBrace))
                        fail("expected a comma-separated Git source string");
                    auto result = decode_string_literal(raw(field + 2));
                    if (result.empty() || std::ranges::any_of(result, [](unsigned char c) { return c < 32 || c == 127; }))
                        fail("empty or invalid Git source string");
                    return result;
                };
                GitSource git{value(object.git), "", ""};
                edits.emplace_back(tokens[object.git].offset,
                                   tokens[object.git + 2].offset + tokens[object.git + 2].length,
                                   "path: \".\"");
                if (object.selector) {
                    const auto field = object.selector;
                    git.selector = key(field);
                    git.ref = value(field);
                    const auto end = tokens[field + 3].kind == TokenKind::Comma ? field + 3 : field + 2;
                    edits.emplace_back(tokens[field].offset, tokens[end].offset + tokens[end].length, "");
                    std::erase_if(edits, [&](const auto& edit) {
                        return std::get<0>(edit) == tokens[field + 1].offset;
                    });
                }
                std::erase_if(edits, [&](const auto& edit) {
                    return std::get<0>(edit) == tokens[object.git + 1].offset;
                });
                git_sources.emplace(std::pair{group, object.field}, std::move(git));
            }
            objects.pop_back();
            continue;
        }
        if (!dependency || (tokens[i + 1].kind != TokenKind::Colon && tokens[i + 1].kind != TokenKind::Eq))
            continue;
        const auto field = key(i);
        if (tokens[i + 1].kind == TokenKind::Eq)
            edits.emplace_back(tokens[i + 1].offset, tokens[i + 1].offset + 1, ":");
        if (field == "git") {
            if (object.git) fail("duplicate Git source");
            object.git = i;
        } else if (field == "rev" || field == "tag" || field == "branch") {
            if (object.selector) fail("only one of rev, tag or branch may be specified");
            object.selector = i;
        }
    }
    if (scanned.invalid) fail("invalid token");
    std::ranges::sort(edits, std::greater{}, [](const auto& edit) { return std::get<0>(edit); });
    for (const auto& [begin, end, replacement] : edits) contents.replace(begin, end - begin, replacement);
    return contents;
}

void restore_git_sources_in_manifest(Manifest& manifest, const GitSources& git_sources) {
    for (const auto& [key_name, git] : git_sources) {
        const auto& [group, alias] = key_name;
        auto& deps = group == "deps" ? manifest.deps : group == "build_deps" ? manifest.build_deps : manifest.dev_deps;
        auto it = deps.find(alias);
        if (it == deps.end()) continue;
        auto& dep = it->second;
        dep.path.clear();
        dep.git = git.url;
        if (git.selector == "rev") dep.rev = git.ref;
    }
}

void parse_fetch_manifest(const fs::path& path, Manifest& manifest, GitSources& git_sources) {
    auto contents = read_fetch_file(path);
    if (path.filename() == "mod.kova") {
        auto rewritten = rewrite_git_dependency_selectors(path, std::move(contents), "mod_info", git_sources);
        ModKovaDocument doc;
        std::string error;
        if (!parse_mod_kova(rewritten, doc, error)) throw std::runtime_error(path.string() + ": " + error);
        if (!doc.mod_info.has_value()) {
            throw std::runtime_error(path.string() + ": virtual workspace mod.kova has no mod_info package");
        }
        manifest = std::move(*doc.mod_info);
        restore_git_sources_in_manifest(manifest, git_sources);
        return;
    }
    auto rewritten = rewrite_git_dependency_selectors(path, std::move(contents), "", git_sources);
    std::string error;
    if (!parse_keel_mod(rewritten, manifest, error)) throw std::runtime_error(path.string() + ": " + error);
    restore_git_sources_in_manifest(manifest, git_sources);
}

void parse_fetch_kova_doc(const fs::path& path, ModKovaDocument& doc,
                          GitSources& mod_git, GitSources& ws_git) {
    auto contents = read_fetch_file(path);
    auto step1 = rewrite_git_dependency_selectors(path, std::move(contents), "mod_info", mod_git);
    auto step2 = rewrite_git_dependency_selectors(path, std::move(step1), "workspace", ws_git);
    std::string error;
    if (!parse_mod_kova(step2, doc, error)) throw std::runtime_error(path.string() + ": " + error);
    if (doc.mod_info.has_value()) restore_git_sources_in_manifest(*doc.mod_info, mod_git);
    if (doc.workspace.has_value()) {
        for (const auto& [key_name, git] : ws_git) {
            const auto& [group, alias] = key_name;
            if (group != "deps") continue;
            auto it = doc.workspace->deps.find(alias);
            if (it == doc.workspace->deps.end()) continue;
            it->second.path.clear();
            it->second.git = git.url;
            if (git.selector == "rev") it->second.rev = git.ref;
        }
    }
}

std::vector<fs::path> expand_kova_pattern(const fs::path& workspace_root, const std::string& pattern) {
    std::vector<fs::path> current{workspace_root};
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
                    if (ec || !fs::is_directory(status)) continue;
                    const auto child_name = it->path().filename().generic_string();
                    if (match_workspace_glob(component, child_name)) children.push_back(it->path());
                }
                std::ranges::sort(children, {}, [](const fs::path& p) { return p.generic_string(); });
                for (auto& child : children) next.push_back(std::move(child));
            } else {
                next.push_back(base / component);
            }
        }
        current = std::move(next);
    }
    return current;
}

std::vector<fs::path> expand_kova_workspace_dirs(const fs::path& workspace_root,
                                                 const WorkspaceManifest& work) {
    std::vector<fs::path> result;
    std::set<fs::path> seen;
    for (const auto& pattern : work.members) {
        for (const auto& candidate : expand_kova_pattern(workspace_root, pattern)) {
            std::error_code ec;
            if (!fs::is_directory(fs::symlink_status(candidate, ec))) continue;
            const auto norm = candidate.lexically_normal();
            const auto rel = norm.lexically_relative(workspace_root).generic_string();
            if (rel.empty() || rel.starts_with("..") || is_workspace_path_excluded(work, rel)) continue;
            if (!has_regular_file(norm / "mod.kova") && !has_regular_file(norm / "keel.mod")) continue;
            if (seen.insert(norm).second) result.push_back(norm);
        }
    }
    return result;
}

struct KovaWorkspaceContext {
    bool is_kova = false;
    bool in_workspace = false;
    fs::path workspace_root;
    fs::path target_dir;
    ModKovaDocument root_doc;
    GitSources root_mod_git;
    GitSources root_ws_git;
    std::vector<fs::path> member_dirs;
};

KovaWorkspaceContext discover_fetch_context(const fs::path& project) {
    KovaWorkspaceContext ctx;
    const auto canonical = fs::canonical(project).lexically_normal();

    // Locate nearest package/workspace directory containing mod.kova or keel.mod.
    fs::path nearest;
    for (auto dir = canonical; !dir.empty(); dir = dir.parent_path()) {
        if (has_regular_file(dir / "mod.kova") || has_regular_file(dir / "keel.mod")) {
            nearest = dir;
            break;
        }
        if (dir == dir.parent_path()) break;
    }
    if (nearest.empty()) nearest = canonical;
    ctx.target_dir = nearest;
    ctx.is_kova = has_regular_file(nearest / "mod.kova");

    // Walk upward looking for an enclosing mod.kova with `pub const workspace`.
    for (auto dir = nearest; !dir.empty(); dir = dir.parent_path()) {
        if (has_regular_file(dir / "mod.kova")) {
            ModKovaDocument candidate_doc;
            GitSources mod_git, ws_git;
            parse_fetch_kova_doc(dir / "mod.kova", candidate_doc, mod_git, ws_git);
            if (candidate_doc.workspace.has_value()) {
                ctx.is_kova = true;
                if (dir == nearest) {
                    ctx.in_workspace = true;
                    ctx.workspace_root = dir;
                    ctx.root_doc = std::move(candidate_doc);
                    ctx.root_mod_git = std::move(mod_git);
                    ctx.root_ws_git = std::move(ws_git);
                    ctx.member_dirs = expand_kova_workspace_dirs(dir, *ctx.root_doc.workspace);
                    return ctx;
                }
                const auto rel = nearest.lexically_relative(dir).generic_string();
                if (is_workspace_path_excluded(*candidate_doc.workspace, rel)) {
                    // Explicitly excluded member acts as an independent external workspace.
                    ctx.in_workspace = false;
                    return ctx;
                }
                auto members = expand_kova_workspace_dirs(dir, *candidate_doc.workspace);
                if (std::ranges::find(members, nearest) != members.end()) {
                    ctx.in_workspace = true;
                    ctx.workspace_root = dir;
                    ctx.root_doc = std::move(candidate_doc);
                    ctx.root_mod_git = std::move(mod_git);
                    ctx.root_ws_git = std::move(ws_git);
                    ctx.member_dirs = std::move(members);
                    return ctx;
                }
            }
        }
        if (dir == dir.parent_path()) break;
    }
    return ctx;
}

bool git_hex(std::string_view text) {
    return std::ranges::all_of(text, [](char c) { return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f'); });
}

bool commit_id(std::string_view text) {
    return text.size() == 40 && git_hex(text);
}

bool within(const fs::path& root, const fs::path& path) {
    const auto relative = path.lexically_relative(root);
    return !relative.empty() && *relative.begin() != "..";
}

fs::path real_package(const fs::path& root, bool allow_kova = false) {
    const auto normalized = root.lexically_normal();
    const bool ok_manifest = has_regular_file(normalized / "keel.mod") ||
                             (allow_kova && has_regular_file(normalized / "mod.kova"));
    if (!fs::is_directory(normalized) || normalized != fs::canonical(normalized) || !ok_manifest) {
        throw std::runtime_error("expected a package directory with a regular keel.mod: " + root.string());
    }
    return normalized;
}

std::vector<fs::path> package_files(const fs::path& root) {
    std::vector<fs::path> files;
    for (auto it = fs::recursive_directory_iterator(root); it != fs::recursive_directory_iterator(); ++it) {
        const auto name = it->path().filename();
        if (name == ".git" || name == ".keel-cache" || name == "keel-out" ||
            name == ".kova-cache" || name == "kova-out") {
            it.disable_recursion_pending();
            continue;
        }
        const auto status = it->symlink_status();
        if (fs::is_symlink(status))
            throw std::runtime_error("symbolic link in dependency tree: " + it->path().string());
        const auto ext = it->path().extension();
        if (fs::is_regular_file(status) &&
            (name == "keel.mod" || name == "mod.kova" || ext == ".keel" || ext == ".kova")) {
            files.push_back(it->path().lexically_relative(root));
        }
    }
    std::ranges::sort(files, {}, [](const auto& file) { return file.generic_string(); });
    return files;
}

std::string path_digest(const fs::path& root) {
    std::string framed = "keel.fetch.path.v1";
    for (const auto& file : package_files(root)) {
        const auto name = file.generic_string();
        const auto contents = read_fetch_file(root / file);
        framed += std::to_string(name.size()) + ":" + name + std::to_string(contents.size()) + ":" + contents;
    }
    return "blake3-" + blake3_hex(framed);
}

class FetchScratch {
public:
    explicit FetchScratch(const fs::path& parent) {
        for (int attempt = 0; attempt < 16; ++attempt) {
            path = parent / (".keel-fetch-" + std::to_string(std::random_device{}()));
            if (fs::create_directory(path)) return;
        }
        throw std::runtime_error("cannot create fetch staging directory in " + parent.string());
    }
    FetchScratch(const FetchScratch&) = delete;
    FetchScratch& operator=(const FetchScratch&) = delete;
    ~FetchScratch() {
        std::error_code ignored;
        fs::remove_all(path, ignored);
    }

    fs::path path;
};

#ifdef _WIN32
std::wstring quote_git_arg(const std::wstring& arg) {
    std::wstring result = L"\"";
    size_t slashes = 0;
    for (const auto c : arg) {
        if (c == L'\\') {
            ++slashes;
            continue;
        }
        result.append(c == L'"' ? slashes * 2 + 1 : slashes, L'\\');
        slashes = 0;
        result += c;
    }
    result.append(slashes * 2, L'\\');
    return result + L'"';
}
#endif

void run_fetch_git(std::initializer_list<std::string> command) {
    std::vector<std::string> args{
        "git", "-c", "protocol.allow=never", "-c", "protocol.https.allow=always",
        "-c", "protocol.file.allow=always", "-c", "core.autocrlf=false", "-c", "core.eol=lf",
        "-c", "credential.interactive=never",
    };
    args.insert(args.end(), command.begin(), command.end());
#ifdef _WIN32
    std::vector<std::wstring> wide;
    for (const auto& arg : args) wide.push_back(quote_git_arg(fs::path(arg).wstring()));
    std::vector<const wchar_t*> argv;
    for (const auto& arg : wide) argv.push_back(arg.c_str());
    argv.push_back(nullptr);
    const auto result = _wspawnvp(_P_WAIT, L"git.exe", argv.data());
#else
    std::vector<char*> argv;
    for (auto& arg : args) argv.push_back(arg.data());
    argv.push_back(nullptr);
    pid_t child;
    int result = posix_spawnp(&child, "git", nullptr, nullptr, argv.data(), environ);
    if (result == 0) {
        int status = 0;
        pid_t waited;
        do { waited = waitpid(child, &status, 0); } while (waited == -1 && errno == EINTR);
        result = waited == child && WIFEXITED(status) ? WEXITSTATUS(status) : -1;
    }
#endif
    if (result != 0) throw std::runtime_error("git " + *command.begin() + " failed (status " + std::to_string(result) + ")");
}

struct GitLocation {
    std::string remote;
    std::string lock_url;
};

GitLocation git_location(std::string url, const fs::path& declaring_root) {
    if (url.starts_with("git+")) url.erase(0, 4);
    if (url.starts_with("https://")) {
        std::string error;
        if (!validate_git_source(url, std::string(40, '0'), error)) throw std::runtime_error(error);
        return {url, "git+" + url};
    }
    if (url.starts_with("file://")) {
        url.erase(0, 7);
#ifdef _WIN32
        if (url.size() >= 3 && url[0] == '/' && url[2] == ':') url.erase(0, 1);
#endif
        if (!fs::path(url).is_absolute()) throw std::runtime_error("file:// Git source requires an absolute path");
    }
    if (url.find("://") != std::string::npos)
        throw std::runtime_error("Git source requires a credential-free HTTPS URL or local repository path");
    const auto local = (declaring_root / fs::path(url)).lexically_normal();
    return {local.string(), "git+file://" + local.generic_string()};
}

std::string git_checkout_ref(const GitSource& source) {
    if (source.selector.empty()) return "HEAD";
    if (source.selector == "rev") {
        if (source.ref.size() < 7 || source.ref.size() > 40 || !git_hex(source.ref))
            throw std::runtime_error("Git rev must be a hexadecimal commit ID");
        return source.ref;
    }
    const auto prefix = source.selector == "tag" ? "refs/tags/" : "refs/remotes/origin/";
    const std::string ref = prefix + source.ref;
    run_fetch_git({"check-ref-format", ref});
    return ref;
}

bool local_lock_url(std::string_view url) {
    return url.starts_with("path:") || url.starts_with("git+file://");
}

Lockfile decode_fetch_lock(const std::string& text) {
    Lockfile lock;
    std::string error;
    if (parse_keel_lock(text, lock, error)) return lock;

    // Feed only the local URL fields through a compatibility substitution.
    // Every other field is still checked by the v1 codec.
    std::string validation = text;
    std::map<std::string, std::string> originals;
    const auto json = sema::JsonReader(text).read();
    const auto& entries = json.at("packages").items();
    for (auto it = entries.rbegin(); it != entries.rend(); ++it) {
        const auto& field = it->at("url");
        const auto url = field.text();
        if (!local_lock_url(url)) continue;
        const bool git = url.starts_with("git+file://");
        const auto path = fs::path(url.substr(git ? 11 : 5));
        const auto rev = it->at("rev").text();
        if (path.empty() || (git ? !path.is_absolute() || !commit_id(rev) : path.is_absolute() || !rev.empty()) ||
            std::ranges::any_of(url, [](unsigned char c) { return c < 32 || c == 127; }))
            throw std::runtime_error("invalid local source in keel.lock");
        const auto offset = static_cast<size_t>(field.source.data() - text.data());
        auto placeholder = std::string(git ? "git+" : "") + "https://keel-fetch.invalid/" + std::to_string(offset);
        if (text.find(placeholder) != std::string::npos)
            throw std::runtime_error("conflicting local source in keel.lock");
        originals.emplace(placeholder, url);
        validation.replace(offset, field.source.size(), "\"" + placeholder + "\"");
    }
    if (originals.empty() || !parse_keel_lock(validation, lock, error)) throw std::runtime_error(error);
    for (auto& entry : lock.entries) {
        if (const auto it = originals.find(entry.url); it != originals.end()) entry.url = it->second;
    }
    return lock;
}

fs::path checkout_path(const fs::path& cache, const std::string& name, std::string_view commit) {
    return cache / (name + "-" + std::string(commit.substr(0, 12)));
}

std::string package_hash_hex(std::string_view hash) {
    if (hash.starts_with("blake3-")) hash.remove_prefix(7);
    return std::string(hash);
}

void seal_package_files(const fs::path& root) {
    std::error_code error;
    for (auto it = fs::recursive_directory_iterator(root, error);
         !error && it != fs::recursive_directory_iterator(); ++it) {
        std::error_code entry_error;
        if (!it->is_regular_file(entry_error) || entry_error) continue;
#ifdef _WIN32
        const auto attributes = GetFileAttributesW(it->path().c_str());
        if (attributes != INVALID_FILE_ATTRIBUTES) {
            (void)SetFileAttributesW(it->path().c_str(), attributes | FILE_ATTRIBUTE_READONLY);
        }
#else
        (void)::chmod(it->path().c_str(), 0444);
#endif
    }
}

std::string git_tree_digest(const fs::path& root) {
    const auto digest = compute_package_tree_hash(root.string(), {});
    if (digest.empty()) throw std::runtime_error("cannot hash Git dependency tree: " + root.string());
    return digest;
}

void write_fetch_lock(const fs::path& path, const std::string& text) {
    FetchScratch staging(path.parent_path());
    const auto temp = staging.path / path.filename();
    std::ofstream output(temp, std::ios::binary);
    output << text;
    output.close();
    if (!output) throw std::runtime_error("cannot write " + temp.string());
    fs::rename(temp, path);
}

void ensure_no_uninherited_workspace_deps(const Manifest& mod) {
    for (const auto* group : {&mod.deps, &mod.build_deps, &mod.dev_deps}) {
        for (const auto& [alias, dep] : *group) {
            if (dep.workspace) {
                throw std::runtime_error("dependency `" + alias + "` in `" + mod.name +
                                         "` uses `.workspace` inheritance, but no enclosing workspace was found");
            }
        }
    }
}

void apply_workspace_overrides_to_manifest(Manifest& mod, const WorkspaceManifest& work,
                                           const fs::path& workspace_root, const fs::path& member_dir) {
    for (auto* group : {&mod.deps, &mod.build_deps, &mod.dev_deps}) {
        for (auto& [alias, dep] : *group) {
            auto found = work.overrides.find(alias);
            if (found == work.overrides.end() && !dep.package.empty()) {
                found = work.overrides.find(dep.package);
            }
            if (found == work.overrides.end()) continue;
            const auto abs_target = (workspace_root / fs::path(found->second)).lexically_normal();
            std::error_code ec;
            fs::path rel = fs::relative(abs_target, member_dir, ec);
            if (ec || rel.empty()) rel = abs_target.lexically_relative(member_dir);
            dep.path = rel.lexically_normal().generic_string();
            dep.url.clear();
            dep.git.clear();
            dep.rev.clear();
            dep.hash.clear();
        }
    }
}

class DependencyFetcher {
public:
    DependencyFetcher(fs::path root, FetchOptions options, Lockfile prior, bool kova_mode = false)
        : root_(std::move(root)), options_(options), prior_(std::move(prior)), kova_mode_(kova_mode) {
        const char* cache = std::getenv("KEEL_CACHE_DIR");
        const fs::path default_cache = kova_mode_ ? fs::path(".kova-cache") : fs::path(".keel-cache");
        cache_ = (root_ / (cache && *cache ? fs::path(cache) : default_cache)).lexically_normal();
        const char* global = std::getenv("KEEL_GLOBAL_CACHE_DIR");
        const char* opt_in = std::getenv("KEEL_GLOBAL_CACHE");
        const bool explicit_global = global && *global;
        const bool opted_in = opt_in && *opt_in && std::string_view(opt_in) != "0" &&
                              std::string_view(opt_in) != "false";
        global_packages_ = explicit_global || (!(cache && *cache) && opted_in);
        if (global_packages_) {
            package_root_ = explicit_global ? fs::path(global) : resolve_global_cache_root();
            std::error_code error;
            const auto canonical = fs::weakly_canonical(package_root_, error);
            package_root_ = error ? package_root_.lexically_normal() : canonical;
        }
    }

    void set_workspace_resolution(const ResolutionGraph* graph,
                                  const WorkspaceManifest* work,
                                  std::set<fs::path> workspace_member_dirs = {}) {
        ws_graph_ = graph;
        ws_manifest_ = work;
        ws_member_dirs_ = std::move(workspace_member_dirs);
    }

    void resolve(Manifest& root_manifest, const GitSources& root_git, const fs::path& declaring_dir = {}) {
        (void)visit(declaring_dir.empty() ? root_ : declaring_dir, root_manifest, root_git, {});
        std::string error;
        if (!validate_links_native_unique(manifests_, error)) throw std::runtime_error(error);
    }

    void validate_all_links() const {
        std::string error;
        if (!validate_links_native_unique(manifests_, error)) throw std::runtime_error(error);
    }

    void resolve_member_without_global_link_recheck(const fs::path& member_dir, Manifest& manifest,
                                                    const GitSources& git_sources) {
        (void)visit(member_dir, manifest, git_sources, {});
    }

    Lockfile result;
    std::vector<DependencySource> sources;

private:
    using Identity = std::pair<std::string, std::string>;

    static bool version_matches(const ManifestDependency& dep, const std::string& version) {
        if (dep.version.empty()) return true;
        SemVer minimum, actual;
        return SemVer::parse(dep.version, minimum) && SemVer::parse(version, actual) &&
               actual.compat_family() == minimum.compat_family() && !(actual < minimum);
    }

    const LockEntry* pin_for(const ManifestDependency& dep, const std::string& url) const {
        const LockEntry* found = nullptr;
        for (const auto& entry : prior_.entries) {
            if (entry.name != dep.package || (!url.empty() && entry.url != url) ||
                !version_matches(dep, entry.version) ||
                (dep.fingerprint && entry.fingerprint != dep.fingerprint)) continue;
            if (found) throw std::runtime_error("ambiguous lockfile pin for " + dep.package);
            found = &entry;
        }
        return found;
    }

    fs::path git_checkout(const ManifestDependency& dep, const GitSource& source, const GitLocation& location,
                          const LockEntry* pin, std::string& revision, std::string& hash) {
        const auto cached_path = [&](std::string_view package_hash, std::string_view commit) {
            if (!global_packages_) return checkout_path(cache_, dep.package, commit);
            const auto hex = package_hash_hex(package_hash);
            if (hex.size() != 64 || hex.find_first_not_of("0123456789abcdef") != std::string_view::npos) {
                throw std::runtime_error("invalid global package hash for " + dep.package);
            }
            return GlobalCacheLayout(package_root_).package_path(hex);
        };
        if (pin) {
            revision = pin->git_revision;
            if (!commit_id(revision)) throw std::runtime_error("invalid Git commit pin for " + dep.package);
            const auto cached = cached_path(pin->hash, revision);
            if (fs::exists(fs::symlink_status(cached))) {
                (void)real_package(cached, kova_mode_);
                hash = git_tree_digest(cached);
                if (hash != pin->hash) throw std::runtime_error("cached Git digest mismatch for " + dep.package);
                return cached;
            }
        }
        if (options_.offline) throw std::runtime_error("offline Git dependency is missing from cache: " + dep.package);

        const auto staging_root = global_packages_ ? package_root_ : cache_;
        fs::create_directories(staging_root);
        if (fs::is_symlink(fs::symlink_status(staging_root)))
            throw std::runtime_error("Git cache path contains a symbolic link");
        FetchScratch staging(staging_root);
        const auto checkout = staging.path / "checkout";
        run_fetch_git({"clone", "--quiet", "--no-checkout", "--no-local", "--template=", "--",
                       location.remote, checkout.string()});
        const auto ref = pin ? revision : git_checkout_ref(source);
        try {
            run_fetch_git({"-C", checkout.string(), "checkout", "--quiet", "--detach", ref, "--"});
        } catch (const std::runtime_error&) {
            if (!pin && source.selector != "rev") throw;
            run_fetch_git({"-C", checkout.string(), "fetch", "--quiet", "--no-tags", "origin", ref});
            run_fetch_git({"-C", checkout.string(), "checkout", "--quiet", "--detach", "FETCH_HEAD", "--"});
        }
        auto head = read_fetch_file(checkout / ".git" / "HEAD");
        while (head.ends_with('\n') || head.ends_with('\r')) head.pop_back();
        if (!commit_id(head) || (pin && head != revision) ||
            (!pin && source.selector == "rev" && !head.starts_with(source.ref)))
            throw std::runtime_error("Git did not resolve the expected commit for " + dep.package);
        revision = std::move(head);
        fs::remove_all(checkout / ".git");
        (void)real_package(checkout, kova_mode_);
        hash = git_tree_digest(checkout);
        if (pin && hash != pin->hash) throw std::runtime_error("Git digest mismatch for " + dep.package);

        const auto cached = cached_path(hash, revision);
        if (global_packages_) {
            fs::create_directories(cached.parent_path());
            seal_package_files(checkout);
        }
        std::error_code rename_error;
        fs::rename(checkout, cached, rename_error);
        if (rename_error) {
            if (!fs::is_directory(fs::symlink_status(cached))) throw fs::filesystem_error("publish checkout", checkout, cached, rename_error);
            (void)real_package(cached, kova_mode_);
            if (git_tree_digest(cached) != hash) throw std::runtime_error("Git cache collision for " + dep.package);
        } else if (global_packages_) {
            seal_package_files(cached);
        }
        return cached;
    }

    std::map<std::string, std::string> visit(const fs::path& root, const Manifest& manifest,
                                            const GitSources& git_sources, const fs::path& git_root) {
        if (!visiting_.insert(root).second) throw std::runtime_error("cyclic dependency at " + root.string());
        if (recorded_manifests_.insert(root).second) {
            manifests_.push_back(manifest);
        }
        std::map<std::string, std::string> dependencies;
        for (const auto& [group, items] : {std::pair{"deps", &manifest.deps},
                                          std::pair{"build_deps", &manifest.build_deps},
                                          std::pair{"dev_deps", &manifest.dev_deps}}) {
            for (const auto& [alias, dep] : *items) {
                if (!kova_mode_ && dep.path.empty() && dep.git.empty()) {
                    throw std::runtime_error("fetch supports path and Git dependencies: " + alias);
                }
                const auto version = resolve_one(root, git_root, manifest.name, alias, dep, git_sources, group);
                if (const auto [it, added] = dependencies.emplace(alias, version); !added && it->second != version)
                    throw std::runtime_error("conflicting dependency alias " + alias);
            }
        }
        visiting_.erase(root);
        return dependencies;
    }

    std::string resolve_kova_registry_dep(const std::string& requester, const std::string& alias,
                                          const ManifestDependency& dep) {
        SemVer selected_ver;
        std::map<std::string, OptionValue> merged_opts = dep.options;
        uint64_t fp = dep.fingerprint;
        if (ws_graph_ != nullptr) {
            const auto alias_it = ws_graph_->alias_map.find(requester + "::" + alias);
            if (alias_it != ws_graph_->alias_map.end()) {
                for (const auto& pkg : ws_graph_->packages) {
                    if (pkg.mangled_id == alias_it->second) {
                        selected_ver = pkg.selected_version;
                        merged_opts = pkg.typed_options;
                        if (pkg.fingerprint) fp = pkg.fingerprint;
                        break;
                    }
                }
            }
        }
        if (selected_ver.major == 0 && selected_ver.minor == 0 && selected_ver.patch == 0) {
            if (!SemVer::parse(dep.version, selected_ver)) {
                throw std::runtime_error("missing version for dependency: " + alias);
            }
        }
        const std::string ver_str = selected_ver.str();
        const LockEntry* pin = options_.update ? nullptr : pin_for(dep, dep.url);
        if (options_.offline && !pin && dep.hash.empty()) {
            throw std::runtime_error("offline registry dependency has no lockfile pin: " + alias);
        }

        LockEntry entry;
        entry.name = dep.package;
        entry.version = pin ? pin->version : ver_str;
        entry.lazy = dep.lazy;
        entry.options = std::move(merged_opts);
        entry.fingerprint = fp ? fp : (pin ? pin->fingerprint : 0);
        if (pin) {
            entry.url = pin->url;
            entry.hash = pin->hash;
            entry.capabilities = pin->capabilities;
            entry.links_native = pin->links_native;
            entry.dependencies = pin->dependencies;
        } else {
            entry.url = !dep.url.empty()
                ? dep.url
                : ("https://pkg.kova.dev/crates/" + dep.package + "/" + entry.version + ".tar.zst");
            entry.hash = !dep.hash.empty()
                ? dep.hash
                : ("blake3-" + blake3_hex("kova.registry.v1::" + dep.package + "@" + entry.version));
        }

        const fs::path cached_dir = cache_ / (entry.name + "-" + entry.version);
        if (fs::is_directory(cached_dir) &&
            (has_regular_file(cached_dir / "mod.kova") || has_regular_file(cached_dir / "keel.mod"))) {
            Manifest cached_mod;
            GitSources ignored_git;
            parse_fetch_manifest(package_manifest_file(cached_dir), cached_mod, ignored_git);
            sources.push_back({cached_dir, alias, cached_mod.name, cached_mod});
        }

        SemVer parsed_ver;
        (void)SemVer::parse(entry.version, parsed_ver);
        const Identity identity{entry.name, parsed_ver.compat_family()};
        const auto [selected, added] = resolved_.emplace(identity, std::pair{fs::path{}, entry});
        if (!added) {
            const auto& [prior_source, prior_entry] = selected->second;
            (void)prior_source;
            if (prior_entry.version != entry.version || prior_entry.options != entry.options) {
                throw std::runtime_error("conflicting dependency selections for " + entry.name);
            }
        } else {
            result.entries.push_back(std::move(entry));
        }
        return selected->second.second.version;
    }

    std::string resolve_one(const fs::path& declaring, const fs::path& git_root,
                            const std::string& requester, const std::string& alias,
                            const ManifestDependency& dep, const GitSources& selections, const char* group) {
        if (kova_mode_ && dep.path.empty() && dep.git.empty()) {
            return resolve_kova_registry_dep(requester, alias, dep);
        }
        LockEntry entry;
        entry.name = dep.package;
        entry.lazy = dep.lazy;
        entry.options = dep.options;
        fs::path source;
        fs::path nested_git_root = git_root;
        const LockEntry* pin = nullptr;
        if (!dep.path.empty()) {
            source = (declaring / fs::path(dep.path)).lexically_normal();
            if (!git_root.empty() && !within(git_root, source))
                throw std::runtime_error("path dependency escapes its Git checkout: " + dep.path);
            source = real_package(source, kova_mode_);
            if (kova_mode_) {
                std::error_code ec;
                fs::path rel_to_root = fs::relative(source, root_, ec);
                if (ec || rel_to_root.empty()) rel_to_root = source.lexically_relative(root_);
                entry.url = "path:" + rel_to_root.lexically_normal().generic_string();
            } else {
                entry.url = "path:" + fs::path(dep.path).lexically_normal().generic_string();
            }
            pin = pin_for(dep, entry.url);
            entry.hash = path_digest(source);
            if (options_.offline && (!pin || pin->hash != entry.hash))
                throw std::runtime_error("offline path dependency does not match lockfile: " + alias);
        } else {
            GitSource selection{dep.git, dep.rev.empty() ? "" : "rev", dep.rev};
            if (const auto it = selections.find({group, alias}); it != selections.end()) {
                selection = it->second;
            }
            const auto location = git_location(selection.url, declaring);
            if (!git_root.empty() && !location.lock_url.starts_with("git+https://"))
                throw std::runtime_error("Git checkout cannot declare a local Git repository: " + alias);
            entry.url = location.lock_url;
            pin = options_.update ? nullptr : pin_for(dep, entry.url);
            if (options_.offline && !pin) throw std::runtime_error("offline Git dependency has no lockfile pin: " + alias);
            if (pin && selection.selector == "rev" && !pin->git_revision.starts_with(selection.ref))
                throw std::runtime_error("Git rev differs from the lockfile pin for " + alias + "; use --update");
            source = git_checkout(dep, selection, location, pin, entry.git_revision, entry.hash);
            nested_git_root = source;
        }
        if (!dep.hash.empty() && dep.hash != entry.hash)
            throw std::runtime_error("manifest digest mismatch for " + alias);

        Manifest package;
        GitSources nested_git;
        parse_fetch_manifest(package_manifest_file(source), package, nested_git);
        if (kova_mode_ && ws_manifest_ != nullptr && ws_member_dirs_.contains(source)) {
            std::string inherit_err;
            if (!resolve_workspace_inheritance(package, *ws_manifest_, root_.string(), source.string(), inherit_err)) {
                throw std::runtime_error(inherit_err);
            }
            apply_workspace_overrides_to_manifest(package, *ws_manifest_, root_, source);
            for (const auto& [ws_key, ws_sel] : ws_git_pool_) {
                if (ws_key.first != "deps") continue;
                for (const char* grp_name : {"deps", "build_deps", "dev_deps"}) {
                    const auto& grp_map = std::string_view(grp_name) == "deps" ? package.deps
                        : std::string_view(grp_name) == "build_deps" ? package.build_deps : package.dev_deps;
                    if (grp_map.contains(ws_key.second) && !nested_git.contains({grp_name, ws_key.second})) {
                        nested_git.emplace(std::pair{std::string(grp_name), ws_key.second}, ws_sel);
                    }
                }
            }
        }
        if (package.name != dep.package || (dep.fingerprint && package.fingerprint != dep.fingerprint) ||
            !version_matches(dep, package.version)) {
            throw std::runtime_error("package identity or version mismatch for " + alias);
        }
        entry.version = package.version;
        entry.capabilities = package.capabilities;
        entry.fingerprint = package.fingerprint;
        entry.links_native = package.links_native;
        if (pin && !entry.git_revision.empty() &&
            (entry.version != pin->version || entry.fingerprint != pin->fingerprint))
            throw std::runtime_error("Git package identity differs from the lockfile pin: " + alias);

        SemVer version;
        (void)SemVer::parse(entry.version, version);
        const Identity identity{entry.name, version.compat_family()};
        const auto [selected, added] = resolved_.emplace(identity, std::pair{source, entry});
        if (!added) {
            const auto& [prior_source, prior_entry] = selected->second;
            if (prior_source != source || prior_entry.hash != entry.hash || prior_entry.options != entry.options)
                throw std::runtime_error("conflicting dependency selections for " + entry.name);
        }
        if (visiting_.contains(source)) throw std::runtime_error("cyclic dependency at " + source.string());
        sources.push_back({source, alias, package.name, package});
        if (added) {
            entry.dependencies = visit(source, package, nested_git, nested_git_root);
            result.entries.push_back(std::move(entry));
        }
        return package.version;
    }

public:
    void set_workspace_git_pool(GitSources pool) { ws_git_pool_ = std::move(pool); }

private:
    fs::path root_, cache_;
    fs::path package_root_;
    bool global_packages_ = false;
    FetchOptions options_;
    Lockfile prior_;
    bool kova_mode_ = false;
    const ResolutionGraph* ws_graph_ = nullptr;
    const WorkspaceManifest* ws_manifest_ = nullptr;
    std::set<fs::path> ws_member_dirs_;
    GitSources ws_git_pool_;
    std::set<fs::path> visiting_;
    std::set<fs::path> recorded_manifests_;
    std::map<Identity, std::pair<fs::path, LockEntry>> resolved_;
    std::vector<Manifest> manifests_;
};

void fetch_kova_workspace(const KovaWorkspaceContext& ctx, FetchOptions options) {
    const auto& ws_root = ctx.workspace_root;
    const auto& work = *ctx.root_doc.workspace;
    const auto lock_path = ws_root / "kova.lock";

    Lockfile prior_lock;
    std::string previous;
    if (fs::exists(fs::symlink_status(lock_path))) {
        if (!fs::is_regular_file(fs::symlink_status(lock_path))) {
            throw std::runtime_error("kova.lock must be a regular file");
        }
        previous = read_fetch_file(lock_path);
        prior_lock = decode_fetch_lock(previous);
    }

    struct MemberUnit {
        fs::path dir;
        Manifest manifest;
        GitSources git_sources;
    };
    std::vector<MemberUnit> units;
    std::set<fs::path> member_set(ctx.member_dirs.begin(), ctx.member_dirs.end());

    if (ctx.root_doc.mod_info.has_value()) {
        MemberUnit root_unit{ws_root, *ctx.root_doc.mod_info, ctx.root_mod_git};
        std::string inherit_err;
        if (!resolve_workspace_inheritance(root_unit.manifest, work, ws_root.string(), ws_root.string(), inherit_err)) {
            throw std::runtime_error(inherit_err);
        }
        apply_workspace_overrides_to_manifest(root_unit.manifest, work, ws_root, ws_root);
        member_set.insert(ws_root);
        units.push_back(std::move(root_unit));
    }

    for (const auto& member_dir : ctx.member_dirs) {
        if (member_dir == ws_root) continue;
        MemberUnit unit;
        unit.dir = member_dir;
        parse_fetch_manifest(package_manifest_file(member_dir), unit.manifest, unit.git_sources);
        for (const auto& [ws_key, ws_sel] : ctx.root_ws_git) {
            if (ws_key.first != "deps") continue;
            for (const char* grp_name : {"deps", "build_deps", "dev_deps"}) {
                const auto& grp_map = std::string_view(grp_name) == "deps" ? unit.manifest.deps
                    : std::string_view(grp_name) == "build_deps" ? unit.manifest.build_deps : unit.manifest.dev_deps;
                auto it = grp_map.find(ws_key.second);
                if (it != grp_map.end() && it->second.workspace && !unit.git_sources.contains({grp_name, ws_key.second})) {
                    GitSource rebased = ws_sel;
                    if (!rebased.url.starts_with("https://") && !rebased.url.starts_with("git+") &&
                        !rebased.url.starts_with("file://")) {
                        const auto abs_git = (ws_root / fs::path(rebased.url)).lexically_normal();
                        rebased.url = abs_git.lexically_relative(member_dir).generic_string();
                    }
                    unit.git_sources.emplace(std::pair{std::string(grp_name), ws_key.second}, std::move(rebased));
                }
            }
        }
        std::string inherit_err;
        if (!resolve_workspace_inheritance(unit.manifest, work, ws_root.string(), member_dir.string(), inherit_err)) {
            throw std::runtime_error(inherit_err);
        }
        apply_workspace_overrides_to_manifest(unit.manifest, work, ws_root, member_dir);
        units.push_back(std::move(unit));
    }

    // Run a single global MinVer resolution pass across all workspace members.
    MinVerResolver resolver;
    for (const auto& [pkg_name, override_path] : work.overrides) {
        resolver.add_workspace_override(pkg_name, (ws_root / override_path).lexically_normal().generic_string());
    }
    for (const auto& unit : units) {
        for (const auto* group : {&unit.manifest.deps, &unit.manifest.build_deps, &unit.manifest.dev_deps}) {
            for (const auto& [alias, dep] : *group) {
                if (!dep.git.empty()) continue;
                std::optional<SemVer> local_ver;
                if (!dep.path.empty()) {
                    const auto dep_dir = real_package((unit.dir / fs::path(dep.path)).lexically_normal(), true);
                    Manifest local_mod;
                    GitSources ignored;
                    parse_fetch_manifest(package_manifest_file(dep_dir), local_mod, ignored);
                    SemVer parsed;
                    if (SemVer::parse(local_mod.version, parsed)) local_ver = parsed;
                }
                std::string resolve_err;
                if (!resolver.add_requirement(unit.manifest.name, alias, dep, resolve_err, local_ver)) {
                    throw std::runtime_error(resolve_err);
                }
            }
        }
    }
    ResolutionGraph ws_graph;
    {
        std::string resolve_err;
        if (!resolver.resolve(ws_graph, resolve_err)) throw std::runtime_error(resolve_err);
    }

    DependencyFetcher fetcher(ws_root, options, std::move(prior_lock), /*kova_mode=*/true);
    fetcher.set_workspace_resolution(&ws_graph, &work, member_set);
    fetcher.set_workspace_git_pool(ctx.root_ws_git);
    for (auto& unit : units) {
        fetcher.resolve_member_without_global_link_recheck(unit.dir, unit.manifest, unit.git_sources);
    }
    fetcher.validate_all_links();

    if (!options.offline) {
        const auto next = serialize_keel_lock(fetcher.result);
        (void)decode_fetch_lock(next);
        if (next != previous) write_fetch_lock(lock_path, next);
    }
}

}  // namespace

bool read_fetch_lock(const fs::path& path, Lockfile& lock, std::string& error) {
    error.clear();
    try {
        lock = decode_fetch_lock(read_fetch_file(path));
        return true;
    } catch (const std::exception& e) {
        error = e.what();
        return false;
    }
}

bool fetch_dependencies(const fs::path& project, FetchOptions options, std::string& error) {
    error.clear();
    try {
        if (options.update && options.offline) throw std::runtime_error("--update and --offline cannot be combined");
        const auto ctx = discover_fetch_context(project);
        if (ctx.is_kova && ctx.in_workspace) {
            fetch_kova_workspace(ctx, options);
            return true;
        }
        const auto root = real_package(ctx.target_dir, ctx.is_kova);
        const auto path = root / (ctx.is_kova ? "kova.lock" : "keel.lock");
        Lockfile lock;
        std::string previous;
        if (fs::exists(fs::symlink_status(path))) {
            if (!fs::is_regular_file(fs::symlink_status(path)))
                throw std::runtime_error(path.filename().string() + " must be a regular file");
            previous = read_fetch_file(path);
            lock = decode_fetch_lock(previous);
        }
        DependencyFetcher fetcher(root, options, std::move(lock), ctx.is_kova);
        Manifest manifest;
        GitSources selections;
        parse_fetch_manifest(package_manifest_file(root), manifest, selections);
        if (ctx.is_kova) ensure_no_uninherited_workspace_deps(manifest);
        fetcher.resolve(manifest, selections);
        if (!options.offline) {
            const auto next = serialize_keel_lock(fetcher.result);
            (void)decode_fetch_lock(next);
            if (next != previous) write_fetch_lock(path, next);
        }
        return true;
    } catch (const std::exception& e) {
        error = e.what();
        return false;
    }
}

bool load_dependency_sources(const fs::path& project, Manifest& manifest,
                             std::vector<DependencySource>& sources, std::string& error) {
    error.clear();
    try {
        const auto ctx = discover_fetch_context(project);
        const auto root = real_package(ctx.target_dir, ctx.is_kova);
        Lockfile lock;
        GitSources selections;
        parse_fetch_manifest(package_manifest_file(root), manifest, selections);
        const fs::path lock_root = (ctx.is_kova && ctx.in_workspace) ? ctx.workspace_root : root;
        const fs::path lock_file = lock_root / (ctx.is_kova ? "kova.lock" : "keel.lock");

        if (ctx.is_kova && ctx.in_workspace) {
            std::string inherit_err;
            if (!resolve_workspace_inheritance(manifest, *ctx.root_doc.workspace,
                                               ctx.workspace_root.string(), root.string(), inherit_err)) {
                throw std::runtime_error(inherit_err);
            }
            apply_workspace_overrides_to_manifest(manifest, *ctx.root_doc.workspace, ctx.workspace_root, root);
        } else if (ctx.is_kova) {
            ensure_no_uninherited_workspace_deps(manifest);
        }

        const auto has_sources = [&](const auto& deps) {
            return std::ranges::any_of(deps, [&](const auto& entry) {
                return !entry.second.path.empty() || !entry.second.git.empty() ||
                       (ctx.is_kova && !entry.second.version.empty());
            });
        };
        if (!has_sources(manifest.deps) && !has_sources(manifest.build_deps) && !has_sources(manifest.dev_deps)) {
            sources.clear();
            return true;
        }
        if (!read_fetch_lock(lock_file, lock, error)) throw std::runtime_error(error + "; run keelc fetch");
        DependencyFetcher fetcher(lock_root, {.offline = true}, std::move(lock), ctx.is_kova);
        if (ctx.is_kova && ctx.in_workspace) {
            std::set<fs::path> member_set(ctx.member_dirs.begin(), ctx.member_dirs.end());
            if (ctx.root_doc.mod_info.has_value()) member_set.insert(ctx.workspace_root);
            fetcher.set_workspace_resolution(nullptr, &*ctx.root_doc.workspace, std::move(member_set));
            fetcher.set_workspace_git_pool(ctx.root_ws_git);
        }
        fetcher.resolve(manifest, selections, root);
        sources = std::move(fetcher.sources);
        return true;
    } catch (const std::exception& e) {
        error = e.what();
        return false;
    }
}

}  // namespace keel::build
