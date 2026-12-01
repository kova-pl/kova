#include "keel/build/fetch.hpp"
#include "keel/build/global_cache.hpp"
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

void parse_fetch_manifest(const fs::path& path, Manifest& manifest, GitSources& git_sources) {
    auto contents = read_fetch_file(path);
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

    // Record only fields at the dependency-object depth. The existing parser
    // still validates the rest of the document, including duplicate keys.
    for (size_t i = 0; i + 1 < tokens.size(); ++i) {
        const auto kind = tokens[i].kind;
        if (kind == TokenKind::LBrace || kind == TokenKind::LBracket || kind == TokenKind::LParen) {
            size_t field = i;
            if (field && tokens[field - 1].kind == TokenKind::Dot) --field;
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
        const auto& group = objects[1].field;
        const bool dependency = objects.size() == 3 &&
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
                    // Leave a preceding trailing comma, which Keel data literals accept.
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
    std::string error;
    if (!parse_keel_mod(contents, manifest, error)) fail(error);
    for (const auto& [key_name, git] : git_sources) {
        const auto& [group, alias] = key_name;
        auto& deps = group == "deps" ? manifest.deps : group == "build_deps" ? manifest.build_deps : manifest.dev_deps;
        auto& dep = deps.at(alias);
        dep.path.clear();
        dep.git = git.url;
        if (git.selector == "rev") dep.rev = git.ref;
    }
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

fs::path real_package(const fs::path& root) {
    const auto normalized = root.lexically_normal();
    if (!fs::is_directory(normalized) || normalized != fs::canonical(normalized) ||
        !fs::is_regular_file(fs::symlink_status(normalized / "keel.mod"))) {
        throw std::runtime_error("expected a package directory with a regular keel.mod: " + root.string());
    }
    return normalized;
}

std::vector<fs::path> package_files(const fs::path& root) {
    std::vector<fs::path> files;
    for (auto it = fs::recursive_directory_iterator(root); it != fs::recursive_directory_iterator(); ++it) {
        const auto name = it->path().filename();
        if (name == ".git" || name == ".keel-cache" || name == "keel-out") {
            it.disable_recursion_pending();
            continue;
        }
        const auto status = it->symlink_status();
        if (fs::is_symlink(status))
            throw std::runtime_error("symbolic link in dependency tree: " + it->path().string());
        if (fs::is_regular_file(status) && (name == "keel.mod" || it->path().extension() == ".keel"))
            files.push_back(it->path().lexically_relative(root));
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
    // The fully qualified ref cannot be parsed as an option or a different kind of ref.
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

class DependencyFetcher {
public:
    DependencyFetcher(fs::path root, FetchOptions options, Lockfile prior)
        : root_(std::move(root)), options_(options), prior_(std::move(prior)) {
        const char* cache = std::getenv("KEEL_CACHE_DIR");
        cache_ = (root_ / (cache && *cache ? fs::path(cache) : fs::path(".keel-cache"))).lexically_normal();
        while (cache_ != cache_.root_path() && (!cache_.has_filename() || cache_.filename() == ".")) {
            const auto parent = cache_.parent_path();
            if (parent == cache_) break;
            cache_ = parent;
        }
        std::error_code cache_parent_error;
        const auto canonical_cache_parent = fs::weakly_canonical(cache_.parent_path(), cache_parent_error);
        if (!cache_parent_error) cache_ = canonical_cache_parent / cache_.filename();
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

    void resolve(Manifest& root_manifest, const GitSources& root_git) {
        (void)visit(root_, root_manifest, root_git, {});
        std::string error;
        if (!validate_links_native_unique(manifests_, error)) throw std::runtime_error(error);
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
            if (entry.name != dep.package || entry.url != url || !version_matches(dep, entry.version) ||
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
            if (hex.size() != 64 || hex.find_first_not_of("0123456789abcdef") != std::string::npos) {
                throw std::runtime_error("invalid global package hash for " + dep.package);
            }
            return GlobalCacheLayout(package_root_).package_path(hex);
        };
        if (pin) {
            revision = pin->git_revision;
            if (!commit_id(revision)) throw std::runtime_error("invalid Git commit pin for " + dep.package);
            const auto cached = cached_path(pin->hash, revision);
            if (fs::exists(fs::symlink_status(cached))) {
                (void)real_package(cached);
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
        (void)real_package(checkout);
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
            (void)real_package(cached);
            if (git_tree_digest(cached) != hash) throw std::runtime_error("Git cache collision for " + dep.package);
        } else if (global_packages_) {
            seal_package_files(cached);
        }
        return cached;
    }

    std::map<std::string, std::string> visit(const fs::path& root, const Manifest& manifest,
                                            const GitSources& git_sources, const fs::path& git_root) {
        if (!visiting_.insert(root).second) throw std::runtime_error("cyclic dependency at " + root.string());
        manifests_.push_back(manifest);
        std::map<std::string, std::string> dependencies;
        for (const auto& [group, items] : {std::pair{"deps", &manifest.deps},
                                          std::pair{"build_deps", &manifest.build_deps},
                                          std::pair{"dev_deps", &manifest.dev_deps}}) {
            for (const auto& [alias, dep] : *items) {
                if (dep.path.empty() && dep.git.empty()) {
                    throw std::runtime_error("fetch supports path and Git dependencies: " + alias);
                }
                const auto version = resolve_one(root, git_root, alias, dep, git_sources, group);
                if (const auto [it, added] = dependencies.emplace(alias, version); !added && it->second != version)
                    throw std::runtime_error("conflicting dependency alias " + alias);
            }
        }
        visiting_.erase(root);
        return dependencies;
    }

    std::string resolve_one(const fs::path& declaring, const fs::path& git_root, const std::string& alias,
                            const ManifestDependency& dep, const GitSources& selections, const char* group) {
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
            source = real_package(source);
            entry.url = "path:" + fs::path(dep.path).lexically_normal().generic_string();
            pin = pin_for(dep, entry.url);
            entry.hash = path_digest(source);
            if (options_.offline && (!pin || pin->hash != entry.hash))
                throw std::runtime_error("offline path dependency does not match keel.lock: " + alias);
        } else {
            const auto& selection = selections.at({group, alias});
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
        parse_fetch_manifest(source / "keel.mod", package, nested_git);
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

    fs::path root_, cache_;
    fs::path package_root_;
    bool global_packages_ = false;
    FetchOptions options_;
    Lockfile prior_;
    std::set<fs::path> visiting_;
    std::map<Identity, std::pair<fs::path, LockEntry>> resolved_;
    std::vector<Manifest> manifests_;
};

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
        const auto root = real_package(fs::canonical(project));
        const auto path = root / "keel.lock";
        Lockfile lock;
        std::string previous;
        if (fs::exists(fs::symlink_status(path))) {
            if (!fs::is_regular_file(fs::symlink_status(path)))
                throw std::runtime_error("keel.lock must be a regular file");
            previous = read_fetch_file(path);
            lock = decode_fetch_lock(previous);
        }
        DependencyFetcher fetcher(root, options, std::move(lock));
        Manifest manifest;
        GitSources selections;
        parse_fetch_manifest(root / "keel.mod", manifest, selections);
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
        const auto root = real_package(fs::canonical(project));
        Lockfile lock;
        GitSources selections;
        parse_fetch_manifest(root / "keel.mod", manifest, selections);
        const auto has_sources = [](const auto& deps) {
            return std::ranges::any_of(deps, [](const auto& entry) {
                return !entry.second.path.empty() || !entry.second.git.empty();
            });
        };
        if (!has_sources(manifest.deps) && !has_sources(manifest.build_deps) && !has_sources(manifest.dev_deps)) {
            sources.clear();
            return true;
        }
        if (!read_fetch_lock(root / "keel.lock", lock, error)) throw std::runtime_error(error + "; run keelc fetch");
        DependencyFetcher fetcher(root, {.offline = true}, std::move(lock));
        fetcher.resolve(manifest, selections);
        sources = std::move(fetcher.sources);
        return true;
    } catch (const std::exception& e) {
        error = e.what();
        return false;
    }
}

}  // namespace keel::build
