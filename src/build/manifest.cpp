#include "keel/build/manifest.hpp"
#include "keel/build/registry.hpp"
#include "keel/build/resolver.hpp"
#include "keel/build/wasm_chunks.hpp"

#include "keel/common/source.hpp"
#include "keel/build/detail/build_lex.hpp"

#include <algorithm>
#include <array>
#include <bit>
#include <charconv>
#include <set>
#include <tuple>
#include <unordered_map>
#include <limits>
#include <locale>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <random>
#include <sstream>
#include <unordered_set>

namespace keel::build {
namespace {

using detail::BuildLexer;
using detail::Token;
using detail::TokenKind;
using detail::decode_string_literal;
using detail::lookup_keyword;
using detail::parse_integer_magnitude;

uint32_t fnv1a_32(std::string_view sv) noexcept {
    uint32_t h = 2166136261u;
    for (unsigned char c : sv) {
        h ^= c;
        h *= 16777619u;
    }
    return h;
}

bool normalize_hash(std::string& hash);
bool http_url(std::string_view url, bool https_only);

bool ascii_letter(char c) {
    return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z');
}

bool ascii_digit(char c) {
    return c >= '0' && c <= '9';
}

bool valid_relative_path(std::string_view text, bool allow_parent = false, bool allow_glob = false) {
    if (text.empty() || text.front() == '/' || text.back() == '/' ||
        text.find_first_of("\\:") != std::string_view::npos) return false;
    if (std::ranges::any_of(text, [](unsigned char c) { return c < 32 || c == 127; })) return false;
    for (const auto& part : std::filesystem::path(text)) {
        const auto component = part.generic_string();
        if ((!allow_parent && part == "..") ||
            (component.find('*') != std::string::npos && (!allow_glob || component != "*"))) return false;
    }
    return true;
}

bool valid_wasm_package_path(std::string_view text) {
    // URL resolution strips leading spaces before recognizing a network-path reference.
    return valid_relative_path(text) && text.front() != ' ';
}

bool json_string(std::string_view raw, std::string& value) {
    value.clear();
    const auto hex_code = [&](size_t start, uint32_t& code) {
        if (start + 4 >= raw.size()) return false;
        const char* begin = raw.data() + start;
        const auto [end, ec] = std::from_chars(begin, begin + 4, code, 16);
        return ec == std::errc{} && end == begin + 4;
    };
    for (size_t i = 1; i + 1 < raw.size(); ++i) {
        const auto byte = static_cast<unsigned char>(raw[i]);
        if (byte < 32) return false;
        if (byte != '\\') {
            value += raw[i];
            continue;
        }
        switch (raw[++i]) {
            case '"': case '\\': case '/': value += raw[i]; break;
            case 'b': value += '\b'; break;
            case 'f': value += '\f'; break;
            case 'n': value += '\n'; break;
            case 'r': value += '\r'; break;
            case 't': value += '\t'; break;
            case 'u': {
                uint32_t code = 0;
                if (!hex_code(i + 1, code)) return false;
                i += 4;
                if (code >= 0xd800 && code <= 0xdbff) {
                    uint32_t low = 0;
                    if (raw.substr(i + 1, 2) != "\\u" || !hex_code(i + 3, low) ||
                        low < 0xdc00 || low > 0xdfff) return false;
                    i += 6;
                    code = 0x10000 + ((code - 0xd800) << 10) + low - 0xdc00;
                } else if (code >= 0xdc00 && code <= 0xdfff) {
                    return false;
                }
                if (code <= 0x7f) {
                    value += static_cast<char>(code);
                } else {
                    if (code >= 0x10000) value += static_cast<char>(0xf0 | (code >> 18));
                    if (code >= 0x800) {
                        value += static_cast<char>((code < 0x10000 ? 0xe0 : 0x80) | ((code >> 12) & 63));
                    }
                    value += static_cast<char>((code < 0x800 ? 0xc0 : 0x80) | ((code >> 6) & 63));
                    value += static_cast<char>(0x80 | (code & 63));
                }
                break;
            }
            default: return false;
        }
    }
    return true;
}

enum class DataSyntax { Keel, Json, Lock, ModKova };

// Keep this parser confined to data literals. No AST lowering or evaluation is involved.
class DataReader {
public:
    DataReader(std::string filename, const std::string& content, std::string& error,
               DataSyntax syntax = DataSyntax::Keel)
        : src_(std::move(filename), content), err_(error), json_(syntax == DataSyntax::Json) {
        err_.clear();
        auto scanned = BuildLexer(src_.text()).scan();
        toks_ = std::move(scanned.tokens);
        if (scanned.invalid) {
            if (syntax == DataSyntax::ModKova) {
                const auto invalid = std::ranges::find(toks_, TokenKind::Invalid, &Token::kind);
                pos_ = invalid == toks_.end() ? toks_.size() - 1 : invalid - toks_.begin();
            }
            fail("invalid token");
        }
        if (syntax == DataSyntax::Lock) {
            // Writers historically used JSON. Accept Keel literals with or
            // without a leading dot, including their normal comment syntax.
            skip_trivia();
            if (take(TokenKind::LBrace)) json_ = kind() == TokenKind::StringLit || kind() == TokenKind::RBrace;
            pos_ = 0;
        }
        if (json_) {
            size_t end = 0;
            for (const auto& token : toks_) {
                if (token.is_synthetic_semi()) continue;
                if (std::string_view(content).substr(end, token.offset - end).find_first_not_of(" \t\r\n") !=
                    std::string_view::npos) {
                    fail("unexpected text between JSON tokens");
                    break;
                }
                end = token.span().end();
            }
        }
    }

    TokenKind kind() const { return toks_[pos_].kind; }
    std::string_view text() const { return src_.slice(toks_[pos_].span()); }

    bool take(TokenKind kind) {
        if (this->kind() != kind) return false;
        ++pos_;
        skip_trivia();
        return true;
    }

    bool word(std::string_view value) {
        if (text() != value) return false;
        ++pos_;
        skip_trivia();
        return true;
    }

    bool take_tag(std::string_view tag) {
        const auto start = pos_;
        if (take(TokenKind::Dot) && word(tag)) return true;
        pos_ = start;
        return false;
    }

    bool expect(TokenKind kind) {
        return take(kind) || fail("expected " + std::string(token_kind_name(kind)));
    }

    bool fail(std::string message) {
        if (err_.empty()) {
            const auto lc = src_.line_col(toks_[pos_].offset);
            err_ = src_.path() + ":" + std::to_string(lc.line) + ":" + std::to_string(lc.col) +
                   ": " + message;
        }
        return false;
    }

    bool string(std::string& value) {
        const auto raw = text();
        if (!take(TokenKind::StringLit)) return fail("expected string literal");
        if (json_) return json_string(raw, value) || fail("invalid JSON string");
        value = decode_string_literal(raw);
        return true;
    }

    bool boolean(bool& value) {
        if (take(TokenKind::KwTrue)) { value = true; return true; }
        if (take(TokenKind::KwFalse)) { value = false; return true; }
        return fail("expected boolean literal");
    }

    bool integer(uint64_t& value) {
        const auto raw = text();
        if (!take(TokenKind::IntLit)) return fail("expected integer literal");
        if (json_ && (raw.find_first_not_of("0123456789") != std::string_view::npos ||
                      (raw.size() > 1 && raw.front() == '0'))) return fail("invalid JSON integer");
        const auto parsed = parse_integer_magnitude(raw);
        if (parsed.error != std::errc{}) return fail("invalid or overflowing integer literal");
        value = parsed.magnitude;
        return true;
    }

    bool is_json() const { return json_; }

    bool tag(std::string& value) {
        if (!expect(TokenKind::Dot)) return false;
        if (kind() != TokenKind::Ident && kind() != TokenKind::KwUnsafe) return fail("expected enum tag");
        value = text();
        return word(value);
    }

    template <typename ReadField>
    bool object(ReadField read) {
        if (!json_) take(TokenKind::Dot);
        std::unordered_set<std::string> fields;
        return sequence(TokenKind::LBrace, TokenKind::RBrace, [&] {
            std::string field;
            if (json_) {
                if (!string(field)) return false;
            } else {
                if (text().empty() || (!ascii_letter(text().front()) && text().front() != '_')) {
                    return fail("expected a field name");
                }
                field = text();
                word(field);
            }
            if (!fields.insert(field).second) return fail("duplicate field `" + field + "`");
            return expect(TokenKind::Colon) && read(field);
        });
    }

    template <typename ReadElement>
    bool array(ReadElement read) {
        return sequence(TokenKind::LBracket, TokenKind::RBracket, read);
    }

    template <typename Read>
    bool document(Read read) {
        skip_trivia();
        return err_.empty() && read() && (kind() == TokenKind::Eof || fail("unexpected trailing data"));
    }

private:
    void skip_trivia() {
        while (kind() == TokenKind::DocComment ||
               (kind() == TokenKind::Semi && toks_[pos_].is_synthetic_semi())) ++pos_;
    }

    template <typename Read>
    bool sequence(TokenKind open, TokenKind close, Read read) {
        if (!expect(open)) return false;
        if (take(close)) return true;
        do {
            if (!read()) return false;
            if (take(close)) return true;
            if (!expect(TokenKind::Comma)) return false;
        } while (json_ || !take(close));
        return true;
    }

    SourceFile src_;
    std::string& err_;
    std::vector<Token> toks_;
    size_t pos_ = 0;
    bool json_;
};

bool read_string_list(DataReader& reader, std::vector<std::string>& output,
                      bool paths = false, bool glob = false) {
    std::unordered_set<std::string> seen;
    return reader.array([&] {
        std::string value;
        if (!reader.string(value)) return false;
        if (value.empty() || (paths && !valid_relative_path(value, false, glob))) {
            return reader.fail("invalid list entry `" + value + "`");
        }
        const auto key = paths ? std::filesystem::path(value).lexically_normal().generic_string() : value;
        if (!seen.insert(key).second) return reader.fail("duplicate list entry `" + value + "`");
        output.push_back(std::move(value));
        return true;
    });
}

bool read_version(DataReader& reader, std::string& output) {
    SemVer version;
    return reader.string(output) && (SemVer::parse(output, version) || reader.fail("expected version MAJOR.MINOR.PATCH"));
}

bool read_option_value(DataReader& reader, OptionValue& value) {
    switch (reader.kind()) {
        case TokenKind::KwTrue:
        case TokenKind::KwFalse:
            return reader.boolean(value.emplace<bool>());
        case TokenKind::StringLit:
            return reader.string(value.emplace<std::string>());
        case TokenKind::Dot:
            return !reader.is_json() && reader.tag(value.emplace<EnumOptionValue>().tag);
        case TokenKind::LBrace: {
            if (!reader.is_json()) return reader.fail("expected scalar option value");
            auto& tag = value.emplace<EnumOptionValue>().tag;
            return reader.object([&](const std::string& key) {
                return key == "enum" && reader.string(tag);
            }) && (valid_package_name(tag) || reader.fail("invalid enum option value"));
        }
        default: {
            const bool negative = reader.take(TokenKind::Minus);
            uint64_t magnitude = 0;
            if (!reader.integer(magnitude)) return false;
            constexpr auto limit = static_cast<uint64_t>(std::numeric_limits<int64_t>::max());
            if (magnitude > limit + negative) return reader.fail("option integer exceeds i64 range");
            value = negative && magnitude != 0
                ? -static_cast<int64_t>(magnitude - 1) - 1 : static_cast<int64_t>(magnitude);
            return true;
        }
    }
}

enum class WorkspaceRefs { Legacy, Member, Pool };

bool read_dependencies(DataReader& reader, std::map<std::string, ManifestDependency>& deps,
                       WorkspaceRefs refs) {
    return reader.object([&](const std::string& alias) {
        ManifestDependency dep;
        dep.package = alias;
        bool has_concrete_fields = false;
        if (refs != WorkspaceRefs::Legacy && reader.take_tag("workspace")) {
            dep.workspace_alias = alias;
            if (reader.take(TokenKind::LParen) &&
                (!reader.string(*dep.workspace_alias) || !reader.expect(TokenKind::RParen))) return false;
        } else if (!reader.object([&](const std::string& key) {
            if (key == "workspace" && refs != WorkspaceRefs::Legacy) {
                return reader.string(dep.workspace_alias.emplace());
            }
            if (key == "options") return reader.object([&](const std::string& option) {
                return read_option_value(reader, dep.options[option]);
            });
            has_concrete_fields = true;
            if (key == "package") return reader.string(dep.package);
            if (key == "version") return read_version(reader, dep.version);
            if (key == "fingerprint") {
                return reader.integer(dep.fingerprint) &&
                       (dep.fingerprint != 0 || reader.fail("empty dependency fingerprint"));
            }
            if (key == "path") return reader.string(dep.path) &&
                (valid_relative_path(dep.path, true) || reader.fail("invalid dependency path"));
            if (key == "url") return reader.string(dep.url) && (!dep.url.empty() || reader.fail("empty URL"));
            if (key == "git") return reader.string(dep.git) && (!dep.git.empty() || reader.fail("empty Git URL"));
            if (key == "rev") return reader.string(dep.rev) && (!dep.rev.empty() || reader.fail("empty Git revision"));
            if (key == "hash") return reader.string(dep.hash) && (!dep.hash.empty() || reader.fail("empty hash"));
            if (key == "lazy") return reader.boolean(dep.lazy);
            return reader.fail("unknown dependency field `" + key + "`");
        })) return false;
        if (dep.workspace_alias) {
            if (refs == WorkspaceRefs::Pool) return reader.fail("workspace pool entries must be concrete");
            if (!valid_package_name(alias) || !valid_package_name(*dep.workspace_alias)) {
                return reader.fail("invalid workspace dependency alias for `" + alias + "`");
            }
            if (has_concrete_fields) {
                return reader.fail("workspace reference `" + alias + "` may only specify options");
            }
            dep.package.clear();
            deps.emplace(alias, std::move(dep));
            return true;
        }
        if (!valid_package_name(alias) || !valid_package_name(dep.package) ||
            (dep.fingerprint && !verify_fingerprint(dep.package, dep.fingerprint))) {
            return reader.fail("invalid dependency identity for `" + alias + "`");
        }
        const int sources = !dep.path.empty() + !dep.url.empty() + !dep.git.empty();
        if (sources > 1 || dep.git.empty() != dep.rev.empty() ||
            (sources == 0 && dep.version.empty()) ||
            ((!dep.url.empty() || !dep.git.empty()) && dep.hash.empty())) {
            return reader.fail("invalid source for dependency `" + alias + "`");
        }
        std::string source_error;
        if ((!dep.git.empty() && !validate_git_source(dep.git, dep.rev, source_error)) ||
            (!dep.url.empty() && !http_url(dep.url, false)) ||
            (!dep.hash.empty() && !normalize_hash(dep.hash))) {
            return reader.fail("invalid URL, revision or BLAKE3 hash for dependency `" + alias + "`" +
                               (source_error.empty() ? "" : ": " + source_error));
        }
        deps.emplace(alias, std::move(dep));
        return true;
    });
}

}  // namespace

bool valid_package_name(std::string_view name) noexcept {
    return !name.empty() && name.size() <= 128 &&
           (ascii_letter(name.front()) || name.front() == '_') &&
           std::ranges::all_of(name, [](char c) { return ascii_letter(c) || ascii_digit(c) || c == '_'; }) &&
           name != "_" && lookup_keyword(name) == TokenKind::Ident;
}

bool valid_capability(std::string_view cap) noexcept {
    return cap == "net" || cap == "fs" || cap == "env" || cap == "proc" ||
           cap == "ffi" || cap == "unsafe";
}

uint64_t generate_fingerprint(const std::string& pkg_name) {
    return generate_fingerprint(pkg_name, fnv1a_32("keel.package:" + pkg_name));
}

uint64_t generate_fingerprint(const std::string& pkg_name, uint32_t identity) {
    if (identity == 0) identity = 0x9E3779B9u;
    return (static_cast<uint64_t>(identity) << 32) | fnv1a_32(pkg_name);
}

bool verify_fingerprint(const std::string& pkg_name, uint64_t fp) noexcept {
    return (fp >> 32) != 0 && static_cast<uint32_t>(fp) == fnv1a_32(pkg_name);
}

std::string format_fingerprint_hex(uint64_t fp) {
    std::ostringstream ss;
    ss.imbue(std::locale::classic());
    ss << "0x" << std::hex << std::setw(16) << std::setfill('0') << fp;
    return ss.str();
}

namespace {

bool read_mod(DataReader& reader, Manifest& mod, WorkspaceRefs refs) {
    return reader.object([&](const std::string& key) {
        if (key == "name") return reader.string(mod.name);
        if (key == "version") return read_version(reader, mod.version);
        if (key == "keel") return read_version(reader, mod.min_keel_version);
        if (key == "links_native") {
            if (reader.word("None")) return true;
            if (reader.word("Some")) return reader.expect(TokenKind::LParen) &&
                reader.string(mod.links_native) && reader.expect(TokenKind::RParen);
            return reader.string(mod.links_native);
        }
        if (key == "fingerprint") {
            return reader.integer(mod.fingerprint) &&
                   (mod.fingerprint != 0 || reader.fail("empty package fingerprint"));
        }
        if (key == "paths") return read_string_list(reader, mod.paths, true);
        if (key == "dependencies") return read_string_list(reader, mod.dependencies);
        if (key == "deps") return read_dependencies(reader, mod.deps, refs);
        if (key == "build_deps") return read_dependencies(reader, mod.build_deps, refs);
        if (key == "dev_deps") return read_dependencies(reader, mod.dev_deps, refs);
        if (key == "capabilities") {
            std::unordered_set<std::string> seen;
            return reader.array([&] {
                std::string cap;
                if (!reader.tag(cap)) return false;
                if (!valid_capability(cap) || !seen.insert(cap).second) {
                    return reader.fail("invalid or duplicate capability `." + cap + "`");
                }
                mod.capabilities.push_back(std::move(cap));
                return true;
            });
        }
        return reader.fail("unknown field `" + key + "`");
    });
}

bool validate_mod(DataReader& reader, const Manifest& mod) {
    if (!valid_package_name(mod.name)) return reader.fail("missing or invalid package name");
    if (mod.fingerprint && !verify_fingerprint(mod.name, mod.fingerprint)) {
        return reader.fail("fingerprint checksum mismatch for package `" + mod.name + "`");
    }
    return true;
}

bool read_workspace(DataReader& reader, WorkspaceManifest& work, bool& has_members, bool allow_pool) {
    return reader.object([&](const std::string& key) {
        if (key == "keel") return read_version(reader, work.min_keel_version);
        if (key == "members") {
            has_members = true;
            return read_string_list(reader, work.members, true, true);
        }
        if (key == "overrides" || key == "registries") {
            auto& target = key == "overrides" ? work.overrides : work.registries;
            return reader.object([&](const std::string& alias) {
                auto& value = target[alias];
                std::string registry_error;
                return reader.string(value) &&
                    ((key == "overrides" ? valid_relative_path(value, true) :
                      validate_sparse_index_url(value, registry_error)) ||
                     reader.fail("invalid workspace " + key + " entry `" + alias + "`"));
            });
        }
        if (key == "deps" && allow_pool) return read_dependencies(reader, work.deps, WorkspaceRefs::Pool);
        if (key == "remote_cache") {
            if (!reader.object([&](const std::string& property) {
                if (property == "url") return reader.string(work.remote_cache_url);
                if (property == "mode") return reader.tag(work.remote_cache_mode);
                return reader.fail("unknown remote cache field `" + property + "`");
            })) return false;
            return (work.remote_cache_url.starts_with("grpcs://") &&
                    work.remote_cache_url.size() > 8 && !work.remote_cache_mode.empty()) ||
                   reader.fail("remote cache requires a grpcs:// URL and a mode");
        }
        return reader.fail("unknown field `" + key + "`");
    });
}

}  // namespace

bool parse_keel_mod(const std::string& content, Manifest& out, std::string& err) {
    DataReader reader("keel.mod", content, err);
    Manifest mod;
    if (!reader.document([&] { return read_mod(reader, mod, WorkspaceRefs::Legacy); }) ||
        !validate_mod(reader, mod)) return false;
    out = std::move(mod);
    return true;
}

bool parse_keel_work(const std::string& content, WorkspaceManifest& out, std::string& err) {
    DataReader reader("keel.work", content, err);
    WorkspaceManifest work;
    bool has_members = false;
    if (!reader.document([&] { return read_workspace(reader, work, has_members, false); })) return false;
    if (!has_members) return reader.fail("missing members array");
    out = std::move(work);
    return true;
}

bool parse_mod_kova(const std::string& content, ModKovaManifest& out, std::string& err) {
    DataReader reader("mod.kova", content, err, DataSyntax::ModKova);
    ModKovaManifest manifest;
    if (!reader.document([&] {
        while (reader.kind() != TokenKind::Eof) {
            const bool exported = reader.take(TokenKind::KwPub);
            if (exported && reader.kind() != TokenKind::KwConst) return reader.fail("expected const declaration");
            bool typed = false;
            std::string_view binding;
            if (reader.take(TokenKind::KwConst)) {
                binding = reader.text();
                if (binding != "mod" && binding != "workspace") {
                    return reader.fail("expected mod or workspace declaration");
                }
                (void)reader.word(binding);
                typed = reader.take(TokenKind::Colon);
                if (!typed && !reader.expect(TokenKind::Eq)) return false;
            }

            const auto type = reader.text();
            if (type != "Mod" && type != "Workspace") return reader.fail("expected Mod or Workspace literal");
            const bool is_mod = type == "Mod";
            if (!binding.empty() && binding != (is_mod ? "mod" : "workspace")) {
                return reader.fail("manifest type does not match its declaration");
            }
            (void)reader.word(type);
            if (typed) {
                if (!reader.expect(TokenKind::Eq)) return false;
                (void)reader.word(type);
            }

            if (is_mod) {
                if (manifest.package) return reader.fail("duplicate Mod declaration");
                auto& mod = manifest.package.emplace();
                if (!read_mod(reader, mod, WorkspaceRefs::Member) || !validate_mod(reader, mod)) return false;
            } else {
                if (manifest.workspace) return reader.fail("duplicate Workspace declaration");
                bool has_members = false;
                if (!read_workspace(reader, manifest.workspace.emplace(), has_members, true)) return false;
                if (!has_members) return reader.fail("missing members array");
            }
            (void)reader.take(TokenKind::Semi);
        }
        return manifest.package || manifest.workspace || reader.fail("expected at least one manifest declaration");
    })) return false;
    out = std::move(manifest);
    return true;
}

bool inherit_workspace_dependency(const ManifestDependency& dependency, const WorkspaceManifest& workspace,
                                  ManifestDependency& out, std::string& err) {
    if (!dependency.workspace_alias || !valid_package_name(*dependency.workspace_alias)) {
        err = "invalid or missing workspace dependency alias";
        return false;
    }
    const auto& alias = *dependency.workspace_alias;
    if (!dependency.package.empty() || !dependency.version.empty() || dependency.fingerprint != 0 ||
        !dependency.path.empty() || !dependency.url.empty() || !dependency.git.empty() ||
        !dependency.rev.empty() || !dependency.hash.empty() || dependency.lazy) {
        err = "workspace reference `" + alias + "` may only specify options";
        return false;
    }
    const auto entry = workspace.deps.find(alias);
    if (entry == workspace.deps.end()) {
        err = "missing workspace dependency `" + alias + "`";
        return false;
    }
    if (entry->second.workspace_alias) {
        err = "workspace pool entry `" + alias + "` must be concrete";
        return false;
    }
    auto resolved = entry->second;
    for (const auto& [key, value] : dependency.options) {
        resolved.options.insert_or_assign(key, value);
    }
    out = std::move(resolved);
    err.clear();
    return true;
}

bool discover_workspace_members(const ManifestLocation&, std::vector<WorkspaceMember>&,
                                std::string& err) {
    err = "workspace member discovery: UNIMPLEMENTED";
    return false;
}

bool locate_project_context(const std::filesystem::path&, ProjectContext&, std::string& err) {
    err = "project context discovery: UNIMPLEMENTED";
    return false;
}

bool init_package(const std::string& dir, const std::string& name,
                  const std::string& mode, std::string& err) {
    namespace fs = std::filesystem;
    std::error_code ec;
    if (mode != "work" && (!valid_package_name(name) ||
        (!mode.empty() && mode != "bin" && mode != "lib"))) {
        err = "invalid package name or initialization mode";
        return false;
    }
    const fs::path root(dir);
    const auto occupied = [&](const fs::path& relative) {
        const auto status = fs::symlink_status(root / relative, ec);
        return fs::exists(status) || (ec && ec != std::errc::no_such_file_or_directory);
    };
    if (mode == "work" ? occupied("keel.work") :
        occupied("keel.mod") || occupied(mode == "lib" ? "src/lib.keel" : "src/main.keel")) {
        err = "package initialization would overwrite an existing file";
        return false;
    }
    ec.clear();
    fs::create_directories(root / (mode == "work" ? "" : "src"), ec);
    if (ec) { err = ec.message(); return false; }

    if (mode == "work") {
        std::ofstream wf(fs::path(dir) / "keel.work");
        wf << "{\n    members: [\n        \"packages/app\",\n    ],\n}\n";
        if (!wf) { err = "cannot write keel.work"; return false; }
        return true;
    }

    const uint64_t fp = generate_fingerprint(name, std::random_device{}());
    {
        std::ofstream mf(fs::path(dir) / "keel.mod");
        mf << "{\n"
           << "    name: \"" << name << "\",\n"
           << "    version: \"0.1.0\",\n"
           << "    fingerprint: " << format_fingerprint_hex(fp) << ",\n"
           << "    keel: \"0.2.0\",\n"
           << "    paths: [\"src\", \"keel.mod\"],\n"
           << "    capabilities: [],\n"
           << "}\n";
        if (!mf) { err = "cannot write keel.mod"; return false; }
    }
    if (mode == "lib") {
        std::ofstream lf(fs::path(dir) / "src" / "lib.keel");
        lf << "package " << name << "\n\npub fn add(a: i64, b: i64) i64 {\n    return a + b\n}\n";
        if (!lf) { err = "cannot write src/lib.keel"; return false; }
    } else {
        std::ofstream bf(fs::path(dir) / "src" / "main.keel");
        bf << "package " << name << "\n\npub fn main() i64 {\n    println(\"Hello from " << name << "!\")\n    return 0\n}\n";
        if (!bf) { err = "cannot write src/main.keel"; return false; }
    }
    return true;
}

DefaultStepDag synthesize_default_dag(const std::string& pkg_dir, const Manifest& mod) {
    namespace fs = std::filesystem;
    DefaultStepDag dag;
    dag.package_name = mod.name;
    if (fs::is_regular_file(fs::path(pkg_dir) / "src" / "main.keel")) {
        dag.entry_bin = (fs::path(pkg_dir) / "src" / "main.keel").string();
    }
    if (fs::is_regular_file(fs::path(pkg_dir) / "src" / "lib.keel")) {
        dag.entry_lib = (fs::path(pkg_dir) / "src" / "lib.keel").string();
    }
    const auto discover = [&](std::string_view directory, std::string_view suffix, auto& output) {
        const auto dir = fs::path(pkg_dir) / directory;
        if (!fs::is_directory(dir)) return;
        for (const auto& entry : fs::directory_iterator(dir)) {
            const auto filename = entry.path().filename().generic_string();
            if (entry.is_regular_file() && filename.ends_with(suffix) && valid_relative_path(filename)) {
                output.push_back(entry.path().string());
            }
        }
        std::ranges::sort(output);
    };
    discover("tests", "_test.keel", dag.test_files);
    discover("benches", "_bench.keel", dag.benchmark_files);
    return dag;
}

std::string eject_build_keel(const Manifest& mod, const DefaultStepDag& dag) {
    namespace fs = std::filesystem;
    auto literal = [](std::string_view value) {
        std::string escaped = "\"";
        for (char c : value) {
            if (c == '"' || c == '\\') escaped += '\\';
            escaped += c;
        }
        return escaped + '"';
    };
    std::ostringstream ss;
    ss << "package build\n\nimport std.build.{Build}\n\npub fn build(mut b: Build) -> void {\n"
       << "    b.step(\"install\", \"Install package artifacts\")\n"
       << "    let tests = b.step(\"test\", \"Run package tests\")\n"
       << "    let benches = b.step(\"bench\", \"Run package benchmarks\")\n"
       << "    let docs = b.step(\"doc\", \"Generate package documentation\")\n";
    auto action = [&](std::string_view method, const std::string& root, std::string_view target) {
        ss << "    " << target << ".depend_on(b.add_run_artifact(b.add_" << method
           << "(b.path(" << literal(root) << "))))\n";
    };
    auto source = [&](std::string_view mode, std::string_view root) {
        ss << "    let " << mode << " = b.add_" << mode << "(name: " << literal(mod.name)
           << ", root: b.path(" << literal(root) << "))\n"
           << "    b.install_artifact(" << mode << ")\n";
        action("test", std::string(root), "tests");
        action("bench", std::string(root), "benches");
        ss << "    docs.depend_on(b.add_doc(b.path(" << literal(root) << ")))\n";
    };
    if (!dag.entry_bin.empty()) {
        source("exe", "src/main.keel");
        ss << "    b.step(\"run\", \"Run the package\").depend_on(b.add_run_artifact(exe))\n";
    }
    if (!dag.entry_lib.empty()) source("lib", "src/lib.keel");
    for (const auto& path : dag.test_files) {
        action("test", "tests/" + fs::path(path).filename().generic_string(), "tests");
    }
    for (const auto& path : dag.benchmark_files) {
        action("bench", "benches/" + fs::path(path).filename().generic_string(), "benches");
    }
    ss << "}\n";
    return ss.str();
}


namespace {

// Portable unkeyed BLAKE3-256. One pending chunk is retained so the final
// root output can use the original block and ROOT flag.
using Words = std::array<uint32_t, 8>;
using Block = std::array<uint32_t, 16>;
constexpr Words kIv{0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
                    0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19};
constexpr uint32_t kChunkStart = 1, kChunkEnd = 2, kParent = 4, kRoot = 8;
constexpr std::string_view kHex = "0123456789abcdef";
constexpr std::string_view kHashPrefix = "blake3-";

void mix(Block& v, size_t a, size_t b, size_t c, size_t d, uint32_t x, uint32_t y) {
    v[a] += v[b] + x;
    v[d] = std::rotr(v[d] ^ v[a], 16);
    v[c] += v[d];
    v[b] = std::rotr(v[b] ^ v[c], 12);
    v[a] += v[b] + y;
    v[d] = std::rotr(v[d] ^ v[a], 8);
    v[c] += v[d];
    v[b] = std::rotr(v[b] ^ v[c], 7);
}

struct BlakeOutput {
    Words cv;
    Block block;
    uint64_t counter;
    uint32_t length;
    uint32_t flags;

    Words compress(bool root = false) const {
        constexpr std::array<size_t, 16> permutation{2, 6, 3, 10, 7, 0, 4, 13, 1, 11, 12, 5, 9, 14, 15, 8};
        const uint64_t count = root ? 0 : counter;
        Block v{cv[0], cv[1], cv[2], cv[3], cv[4], cv[5], cv[6], cv[7],
                kIv[0], kIv[1], kIv[2], kIv[3], static_cast<uint32_t>(count),
                static_cast<uint32_t>(count >> 32), length, flags | (root ? kRoot : 0)};
        Block m = block;
        for (int round = 0; round < 7; ++round) {
            mix(v, 0, 4, 8, 12, m[0], m[1]);
            mix(v, 1, 5, 9, 13, m[2], m[3]);
            mix(v, 2, 6, 10, 14, m[4], m[5]);
            mix(v, 3, 7, 11, 15, m[6], m[7]);
            mix(v, 0, 5, 10, 15, m[8], m[9]);
            mix(v, 1, 6, 11, 12, m[10], m[11]);
            mix(v, 2, 7, 8, 13, m[12], m[13]);
            mix(v, 3, 4, 9, 14, m[14], m[15]);
            Block next;
            for (size_t i = 0; i < next.size(); ++i) next[i] = m[permutation[i]];
            m = next;
        }
        Words digest;
        for (size_t i = 0; i < digest.size(); ++i) digest[i] = v[i] ^ v[i + 8];
        return digest;
    }
};

BlakeOutput parent_output(const Words& left, const Words& right) {
    Block block;
    std::ranges::copy(left, block.begin());
    std::ranges::copy(right, block.begin() + left.size());
    return {kIv, block, 0, 64, kParent};
}

BlakeOutput chunk_output(std::string_view bytes, uint64_t counter) {
    Words cv = kIv;
    for (size_t offset = 0;; offset += 64) {
        const auto input = bytes.substr(offset, 64);
        Block block{};
        for (size_t i = 0; i < input.size(); ++i) {
            block[i / 4] |= static_cast<uint32_t>(static_cast<unsigned char>(input[i])) << ((i % 4) * 8);
        }
        const bool last = offset + input.size() == bytes.size();
        const BlakeOutput output{cv, block, counter, static_cast<uint32_t>(input.size()),
                                 (offset == 0 ? kChunkStart : 0) | (last ? kChunkEnd : 0)};
        if (last) return output;
        cv = output.compress();
    }
}

class Blake3 {
public:
    void update(std::string_view input) {
        while (!input.empty()) {
            if (used_ == pending_.size()) {
                auto cv = chunk_output(pending_bytes(), chunks_).compress();
                for (uint64_t count = ++chunks_; (count & 1) == 0; count >>= 1) {
                    cv = parent_output(stack_[--depth_], cv).compress();
                }
                stack_[depth_++] = cv;
                used_ = 0;
            }
            const auto count = std::min(input.size(), pending_.size() - used_);
            std::ranges::copy(input.substr(0, count), pending_.begin() + used_);
            used_ += count;
            input.remove_prefix(count);
        }
    }

    std::string hex() const {
        auto output = chunk_output(pending_bytes(), chunks_);
        for (size_t i = depth_; i > 0; --i) output = parent_output(stack_[i - 1], output.compress());
        std::string digest;
        digest.reserve(64);
        for (uint32_t word : output.compress(true)) {
            for (int shift = 0; shift < 32; shift += 8) {
                digest += kHex[(word >> (shift + 4)) & 15];
                digest += kHex[(word >> shift) & 15];
            }
        }
        return digest;
    }

private:
    std::string_view pending_bytes() const { return {pending_.data(), used_}; }
    std::array<char, 1024> pending_;
    std::array<Words, 64> stack_;
    uint64_t chunks_ = 0;
    size_t used_ = 0;
    size_t depth_ = 0;
};

bool hex_digits(std::string_view text) {
    return text.find_first_not_of(kHex) == std::string_view::npos;
}

bool normalize_hash(std::string& hash) {
    if (hash.size() == 64 && hex_digits(hash)) hash.insert(0, kHashPrefix);
    if (hash.starts_with("blake3:")) hash[6] = '-';
    return hash.starts_with(kHashPrefix) && hash.size() == kHashPrefix.size() + 64 &&
           hex_digits(std::string_view(hash).substr(kHashPrefix.size()));
}

bool http_url(std::string_view url, bool https_only) {
    if (url.starts_with("https://")) url.remove_prefix(8);
    else if (!https_only && url.starts_with("http://")) url.remove_prefix(7);
    else return false;
    if (url.empty() || url.find_first_of("\\#") != std::string_view::npos ||
        std::ranges::any_of(url, [](unsigned char c) { return c < 33 || c > 126; })) return false;
    for (size_t i = url.find('%'); i != std::string_view::npos; i = url.find('%', i + 3)) {
        if (i + 2 >= url.size()) return false;
        unsigned decoded = 0;
        const auto [end, ec] = std::from_chars(url.data() + i + 1, url.data() + i + 3, decoded, 16);
        if (ec != std::errc{} || end != url.data() + i + 3 || decoded < 32 || decoded == 127) return false;
    }
    const auto authority = url.substr(0, url.find_first_of("/?"));
    if (authority.empty() || authority.find('@') != std::string_view::npos) return false;
    auto host = authority;
    std::string_view port;
    if (host.starts_with('[')) {
        const auto end = host.find(']');
        if (end == std::string_view::npos || end <= 1) return false;
        const auto ipv6 = host.substr(1, end - 1);
        if (ipv6.find(':') == std::string_view::npos ||
            ipv6.find_first_not_of("0123456789abcdefABCDEF:.") != std::string_view::npos) return false;
        port = host.substr(end + 1);
    } else {
        host = authority.substr(0, authority.find(':'));
        if (host.empty() || !std::ranges::all_of(host, [](char c) {
            return ascii_letter(c) || ascii_digit(c) || c == '.' || c == '-';
        }) || host.front() == '.' || host.find("..") != std::string_view::npos) return false;
        port = authority.substr(host.size());
    }
    if (port.empty()) return true;
    if (!port.starts_with(':')) return false;
    port.remove_prefix(1);
    unsigned number = 0;
    const auto [end, ec] = std::from_chars(port.data(), port.data() + port.size(), number);
    return ec == std::errc{} && end == port.data() + port.size() && number > 0 && number <= 65535;
}

bool valid_source(std::string& url, std::string& revision, std::string& err) {
    if (url.starts_with("git+")) {
        const auto fragment = url.find('#');
        if (fragment != std::string::npos) {
            if (!revision.empty() && revision != url.substr(fragment + 1)) {
                err = "Git URL and revision disagree";
                return false;
            }
            revision = url.substr(fragment + 1);
            url.resize(fragment);
        }
        return validate_git_source(url, revision, err);
    }
    if (!revision.empty()) {
        if (!validate_git_source(url, revision, err)) return false;
        url.insert(0, "git+");
        return true;
    }
    if (url.starts_with("sparse+")) return validate_sparse_index_url(url, err);
    if (http_url(url, false)) return true;
    err = "invalid package source URL";
    return false;
}

std::string quote_json(std::string_view text) {
    std::string result = "\"";
    for (unsigned char c : text) {
        switch (c) {
            case '"': result += "\\\""; break;
            case '\\': result += "\\\\"; break;
            default:
                if (c < 32) {
                    result += "\\u00";
                    result += kHex[c >> 4];
                    result += kHex[c & 15];
                } else result += static_cast<char>(c);
        }
    }
    return result + '"';
}

bool read_caps(DataReader& reader, std::vector<std::string>& capabilities) {
    std::unordered_set<std::string> seen;
    return reader.array([&] {
        std::string cap;
        if (reader.is_json() ? !reader.string(cap) : !reader.tag(cap)) return false;
        if (!valid_capability(cap) || !seen.insert(cap).second) {
            return reader.fail("invalid or duplicate capability `" + cap + "`");
        }
        capabilities.push_back(std::move(cap));
        return true;
    });
}

bool read_lock_entry(DataReader& reader, LockEntry& entry, bool sparse) {
    bool version_seen = false, source_seen = false;
    if (!reader.object([&](const std::string& key) {
        if (key == "name") return reader.string(entry.name);
        if (key == "version" || key == "vers") {
            if (version_seen) return reader.fail("duplicate package version");
            version_seen = true;
            return read_version(reader, entry.version);
        }
        if (key == "url" || key == "source" || key == "git") {
            if (source_seen) return reader.fail("duplicate package source");
            source_seen = true;
            if (!reader.string(entry.url)) return false;
            if (key == "git") entry.url.insert(0, "git+");
            return true;
        }
        if (key == "hash") return reader.string(entry.hash);
        if (key == "fingerprint") {
            if (reader.kind() != TokenKind::StringLit) return reader.integer(entry.fingerprint);
            std::string raw;
            if (!reader.string(raw)) return false;
            const auto parsed = parse_integer_magnitude(raw);
            if (parsed.error != std::errc{}) return reader.fail("invalid fingerprint");
            entry.fingerprint = parsed.magnitude;
            return true;
        }
        if (key == "capabilities") return read_caps(reader, entry.capabilities);
        if (key == "rev") return reader.string(entry.git_revision);
        if (!sparse && key == "lazy") return reader.boolean(entry.lazy);
        if (!sparse && key == "links_native") {
            if (!reader.is_json() && reader.word("None")) return true;
            if (!reader.is_json() && reader.word("Some")) {
                return reader.expect(TokenKind::LParen) && reader.string(entry.links_native) &&
                       reader.expect(TokenKind::RParen);
            }
            return reader.string(entry.links_native);
        }
        if (!sparse && key == "options") {
            return reader.object([&](const std::string& option) {
                return valid_package_name(option) && read_option_value(reader, entry.options[option]);
            });
        }
        if (!sparse && key == "deps") {
            return reader.object([&](const std::string& alias) {
                return valid_package_name(alias) && read_version(reader, entry.dependencies[alias]);
            });
        }
        return reader.fail("unknown package field `" + key + "`");
    })) return reader.fail("malformed package entry");
    if (!valid_package_name(entry.name) || !version_seen || !normalize_hash(entry.hash)) {
        return reader.fail("package requires a valid name, version and BLAKE3 hash");
    }
    if (entry.fingerprint && !verify_fingerprint(entry.name, entry.fingerprint)) {
        return reader.fail("invalid fingerprint for package `" + entry.name + "`");
    }
    std::string source_error;
    if (!valid_source(entry.url, entry.git_revision, source_error)) return reader.fail(source_error);
    std::ranges::sort(entry.capabilities);
    return true;
}

std::string lock_family(const LockEntry& entry) {
    SemVer version;
    return SemVer::parse(entry.version, version) ? version.compat_family() : entry.version;
}

auto lock_order(const LockEntry& entry) {
    SemVer version;
    (void)SemVer::parse(entry.version, version);
    return std::tuple{entry.name, entry.fingerprint, version, entry.version, entry.url, entry.hash};
}

}  // namespace

std::string blake3_hex(std::string_view bytes) {
    Blake3 hash;
    hash.update(bytes);
    return hash.hex();
}

std::string package_fingerprint(std::string_view canonical_package) {
    return blake3_hex("keel.package.v1::" + std::string(canonical_package));
}

uint64_t semantic_id_64(std::string_view fingerprint, std::string_view canonical_name) {
    Blake3 hash;
    hash.update(fingerprint);
    hash.update("::");
    hash.update(canonical_name);
    const auto digest = hash.hex();
    uint64_t id = 0;
    std::from_chars(digest.data(), digest.data() + 16, id, 16);
    return id;
}

std::string sparse_index_rel_path(const std::string& pkg_name) {
    if (!valid_package_name(pkg_name)) return {};
    if (pkg_name.size() == 1) return "1/" + pkg_name;
    if (pkg_name.size() == 2) return "2/" + pkg_name;
    if (pkg_name.size() == 3) return "3/" + pkg_name.substr(0, 1) + "/" + pkg_name;
    return pkg_name.substr(0, 2) + "/" + pkg_name.substr(2, 2) + "/" + pkg_name;
}

bool validate_sparse_index_url(std::string_view url, std::string& err) {
    err.clear();
    if (url.starts_with("sparse+") && url.ends_with('/') &&
        url.find('?') == std::string_view::npos && http_url(url.substr(7), true)) return true;
    err = "sparse registry URL must use sparse+https:// and end with '/'";
    return false;
}

bool validate_git_source(std::string_view url, std::string_view revision, std::string& err) {
    err.clear();
    if (url.starts_with("git+")) url.remove_prefix(4);
    if (!http_url(url, true) || url.find('?') != std::string_view::npos) {
        err = "Git source requires a credential-free HTTPS URL";
        return false;
    }
    if ((revision.size() != 40 && revision.size() != 64) || !hex_digits(revision)) {
        err = "Git source requires a full lowercase commit hash";
        return false;
    }
    return true;
}

bool parse_sparse_index_ndjson(const std::string& ndjson, std::vector<SparseIndexRecord>& out, std::string& err) {
    std::vector<SparseIndexRecord> records;
    std::set<std::pair<std::string, std::string>> versions;
    std::istringstream input(ndjson);
    std::string line;
    err.clear();
    for (size_t number = 1; std::getline(input, line); ++number) {
        if (line.find_first_not_of(" \t\r") == std::string::npos) continue;
        DataReader reader("sparse index (line " + std::to_string(number) + ")", line, err, DataSyntax::Json);
        LockEntry entry;
        if (!reader.document([&] { return read_lock_entry(reader, entry, true); })) return false;
        if (!versions.emplace(entry.name, entry.version).second) return reader.fail("duplicate published version");
        auto source = std::move(entry.url);
        if (!entry.git_revision.empty()) source += '#' + entry.git_revision;
        records.push_back({std::move(entry.name), std::move(entry.version), std::move(entry.hash),
                           std::move(source), std::move(entry.capabilities), entry.fingerprint});
    }
    out = std::move(records);
    return true;
}

std::string compute_package_tree_hash(const std::string& dir, const std::vector<std::string>& paths_whitelist) {
    namespace fs = std::filesystem;
    try {
        const fs::path root = fs::path(dir).lexically_normal();
        if (!fs::is_directory(fs::symlink_status(root))) return {};
        std::vector<std::string> paths;
        for (const auto& path : paths_whitelist) {
            if (!valid_relative_path(path)) return {};
            const auto normalized = fs::path(path).lexically_normal().generic_string();
            if (normalized == ".") { paths.clear(); break; }
            paths.push_back(normalized);
        }
        std::vector<std::string> files;
        for (auto it = fs::recursive_directory_iterator(root); it != fs::recursive_directory_iterator(); ++it) {
            const auto rel = it->path().lexically_relative(root).generic_string();
            const auto status = it->symlink_status();
            const bool included = paths.empty() || std::ranges::any_of(paths, [&](const auto& path) {
                return rel == path || rel.starts_with(path + "/");
            });
            if (fs::is_directory(status)) {
                if (!included && !std::ranges::any_of(paths, [&](const auto& path) {
                    return path.starts_with(rel + "/");
                })) it.disable_recursion_pending();
            } else if (included) {
                if (!fs::is_regular_file(status)) return {};
                files.push_back(rel);
            } else if (fs::is_symlink(status) && std::ranges::any_of(paths, [&](const auto& path) {
                return path.starts_with(rel + "/");
            })) {
                return {};
            }
        }
        std::ranges::sort(files);
        Blake3 hash;
        hash.update("keel.package.tree.v1");
        std::array<char, 64 * 1024> buffer;
        for (const auto& relative : files) {
            const auto file = root / relative;
            auto remaining = fs::file_size(file);
            hash.update(std::to_string(relative.size()) + ":" + relative + std::to_string(remaining) + ":");
            std::ifstream input(file, std::ios::binary);
            if (!input) return {};
            while (remaining) {
                const auto count = static_cast<size_t>(std::min<uintmax_t>(remaining, buffer.size()));
                if (!input.read(buffer.data(), static_cast<std::streamsize>(count))) return {};
                hash.update({buffer.data(), count});
                remaining -= count;
            }
            if (input.peek() != std::ifstream::traits_type::eof() || input.bad()) return {};
        }
        return std::string(kHashPrefix) + hash.hex();
    } catch (const fs::filesystem_error&) {
        return {};
    }
}

std::string serialize_keel_lock(const Lockfile& lock) {
    auto packages = lock.entries;
    for (auto& entry : packages) {
        std::string ignored;
        (void)normalize_hash(entry.hash);
        (void)valid_source(entry.url, entry.git_revision, ignored);
        std::ranges::sort(entry.capabilities);
        entry.capabilities.erase(std::unique(entry.capabilities.begin(), entry.capabilities.end()),
                                 entry.capabilities.end());
    }
    std::ranges::sort(packages, {}, lock_order);
    std::ostringstream out;
    out << "{\n  \"lock_version\": 1,\n  \"packages\": [";
    for (size_t i = 0; i < packages.size(); ++i) {
        const auto& entry = packages[i];
        if (i != 0) out << ',';
        out << "\n    {\"name\":" << quote_json(entry.name) << ",\"vers\":" << quote_json(entry.version)
            << ",\"hash\":" << quote_json(entry.hash) << ",\"url\":" << quote_json(entry.url)
            << ",\"lazy\":" << (entry.lazy ? "true" : "false");
        if (entry.fingerprint) out << ",\"fingerprint\":" << quote_json(format_fingerprint_hex(entry.fingerprint));
        if (!entry.git_revision.empty()) out << ",\"rev\":" << quote_json(entry.git_revision);
        if (!entry.links_native.empty()) out << ",\"links_native\":" << quote_json(entry.links_native);
        out << ",\"capabilities\":[";
        for (size_t j = 0; j < entry.capabilities.size(); ++j) {
            if (j != 0) out << ',';
            out << quote_json(entry.capabilities[j]);
        }
        out << "],\"options\":{";
        bool separator = false;
        for (const auto& [name, value] : entry.options) {
            if (separator) out << ',';
            separator = true;
            out << quote_json(name) << ':';
            if (const auto* boolean = std::get_if<bool>(&value)) out << (*boolean ? "true" : "false");
            else if (const auto* integer = std::get_if<int64_t>(&value)) out << std::to_string(*integer);
            else if (const auto* str = std::get_if<std::string>(&value)) out << quote_json(*str);
            else out << "{\"enum\":" << quote_json(std::get<EnumOptionValue>(value).tag) << '}';
        }
        out << "},\"deps\":{";
        separator = false;
        for (const auto& [name, version] : entry.dependencies) {
            if (separator) out << ',';
            separator = true;
            out << quote_json(name) << ':' << quote_json(version);
        }
        out << "}}";
    }
    return out.str() + "\n  ]\n}\n";
}

bool parse_keel_lock(const std::string& content, Lockfile& out, std::string& err) {
    DataReader reader("keel.lock", content, err, DataSyntax::Lock);
    Lockfile lock;
    uint64_t version = 0;
    bool has_packages = false;
    std::set<std::pair<std::string, std::string>> families;
    std::map<std::string, uint64_t> fingerprints;
    if (!reader.document([&] {
        return reader.object([&](const std::string& key) {
            if (key == "lock_version") return reader.integer(version);
            if (key != "packages") return reader.fail("unknown lockfile field `" + key + "`");
            has_packages = true;
            return reader.array([&] {
                LockEntry entry;
                if (!read_lock_entry(reader, entry, false)) return false;
                if (!families.emplace(entry.name, lock_family(entry)).second) {
                    return reader.fail("duplicate compatibility family for `" + entry.name + "`");
                }
                if (entry.fingerprint) {
                    auto [it, inserted] = fingerprints.emplace(entry.name, entry.fingerprint);
                    if (!inserted && it->second != entry.fingerprint) {
                        return reader.fail("conflicting package fingerprints for `" + entry.name + "`");
                    }
                }
                lock.entries.push_back(std::move(entry));
                return true;
            });
        });
    })) return false;
    if (version != 1 || !has_packages) return reader.fail("expected lock_version 1 and packages array");
    std::ranges::sort(lock.entries, {}, lock_order);
    out = std::move(lock);
    return true;
}

bool verify_locked_entry(const LockEntry& entry, bool active, const std::string& pkg_dir,
                         const std::vector<std::string>& paths_whitelist, std::string& err) {
    err.clear();
    if (entry.lazy && !active) return true;
    auto expected = entry.hash;
    if (!normalize_hash(expected)) {
        err = "invalid locked BLAKE3 digest for `" + entry.name + "`";
        return false;
    }
    auto actual = compute_package_tree_hash(pkg_dir, paths_whitelist);
    if (actual == expected) return true;
    err = "keel.lock integrity violation for `" + entry.name + "@" + entry.version +
          "`: expected `" + expected + "`, got `" + (actual.empty() ? "unreadable tree" : actual) + "`";
    return false;
}

std::vector<CapabilityEscalation> audit_capability_escalation(const Lockfile& old_lock,
                                                              const Lockfile& new_lock) {
    std::map<std::pair<std::string, std::string>, const LockEntry*> prior;
    for (const auto& entry : old_lock.entries) prior.emplace(std::pair{entry.name, lock_family(entry)}, &entry);
    std::vector<CapabilityEscalation> escalations;
    for (const auto& entry : new_lock.entries) {
        const auto old = prior.find({entry.name, lock_family(entry)});
        const LockEntry* previous = old == prior.end() ? nullptr : old->second;
        if (previous && previous->fingerprint && entry.fingerprint && previous->fingerprint != entry.fingerprint) {
            previous = nullptr;
        }
        CapabilityEscalation result{entry.name, previous ? previous->version : "<new>", entry.version, {}};
        for (const auto& capability : entry.capabilities) {
            if (!previous || std::ranges::find(previous->capabilities, capability) == previous->capabilities.end()) {
                result.added_capabilities.push_back(capability);
            }
        }
        std::ranges::sort(result.added_capabilities);
        result.added_capabilities.erase(std::unique(result.added_capabilities.begin(), result.added_capabilities.end()),
                                       result.added_capabilities.end());
        if (!result.added_capabilities.empty()) escalations.push_back(std::move(result));
    }
    std::ranges::sort(escalations, [](const auto& a, const auto& b) {
        return std::tie(a.package_name, a.new_version) < std::tie(b.package_name, b.new_version);
    });
    return escalations;
}

bool vendor_packages(const Lockfile& lock, const std::string& cache_root, const std::string& vendor_dir,
                     std::string& err) {
    namespace fs = std::filesystem;
    err.clear();
    std::vector<std::pair<fs::path, fs::path>> copies;
    try {
        for (const auto& entry : lock.entries) {
            SemVer version;
            auto digest = entry.hash;
            if (!valid_package_name(entry.name) || !SemVer::parse(entry.version, version) || !normalize_hash(digest)) {
                err = "invalid vendor package entry `" + entry.name + "`";
                return false;
            }
            const auto source = fs::path(cache_root) / digest;
            const auto destination = fs::path(vendor_dir) / (entry.name + "-" + entry.version);
            if (!fs::exists(fs::symlink_status(source)) && entry.lazy) continue;
            if (!verify_locked_entry(entry, true, source.string(), {}, err)) return false;
            if (fs::exists(fs::symlink_status(destination))) {
                if (!verify_locked_entry(entry, true, destination.string(), {}, err)) return false;
                continue;
            }
            copies.emplace_back(source, destination);
        }
        fs::create_directories(vendor_dir);
        if (!fs::is_directory(fs::symlink_status(vendor_dir))) {
            err = "vendor root must be a directory";
            return false;
        }
        for (const auto& [source, destination] : copies) {
            fs::path staging;
            do {
                staging = fs::path(vendor_dir) / (".keel-vendor-" + std::to_string(std::random_device{}()));
            } while (!fs::create_directory(staging));
            std::error_code ignored;
            try {
                fs::copy(source, staging, fs::copy_options::recursive | fs::copy_options::copy_symlinks);
                if (compute_package_tree_hash(staging.string(), {}) != source.filename().string()) {
                    fs::remove_all(staging, ignored);
                    err = "vendor copy digest changed for `" + destination.filename().string() + "`";
                    return false;
                }
                fs::rename(staging, destination);
            } catch (...) {
                fs::remove_all(staging, ignored);
                throw;
            }
        }
        return true;
    } catch (const fs::filesystem_error& ex) {
        err = "vendor failed: " + std::string(ex.what());
        return false;
    }
}

std::string WasmStaticManifest::sri(std::string_view hash) {
    constexpr std::string_view alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    if (hash.size() != 64 || hash.find_first_not_of("0123456789abcdef") != std::string_view::npos)
        throw std::invalid_argument("invalid SHA-256 in WASM static manifest");
    std::string result = "sha256-";
    unsigned accumulator = 0, bits = 0;
    for (const char digit : hash) {
        accumulator = (accumulator << 4) | static_cast<unsigned>(digit <= '9' ? digit - '0' : digit - 'a' + 10);
        bits += 4;
        if (bits < 6) continue;
        bits -= 6;
        result += alphabet[(accumulator >> bits) & 63];
    }
    result += alphabet[(accumulator << (6 - bits)) & 63];
    result += '=';
    return result;
}

std::string WasmStaticManifest::json() const {
    std::string result = "{\"schema\":" + quote_json(schema) + ",\"target\":" + quote_json(target) +
        ",\"abi_fingerprint\":" + quote_json(abi_fingerprint) + ",\"base_url\":" + quote_json(base_url) +
        ",\"packages\":{";
    bool comma = false;
    for (const auto& [name, package] : packages) {
        if (comma) result += ',';
        comma = true;
        result += quote_json(name) + ":{\"logical_id\":" + quote_json(package.logical_id) +
            ",\"semantic_fingerprint\":" + quote_json(package.semantic_fingerprint) +
            ",\"key\":" + quote_json(package.key) + ",\"url\":" + quote_json(package.url) +
            ",\"sha256\":" + quote_json(package.sha256) + ",\"integrity\":" + quote_json(package.integrity) +
            ",\"preload\":[";
        for (size_t i = 0; i < package.preload.size(); ++i) {
            if (i) result += ',';
            result += quote_json(package.preload[i]);
        }
        result += "]}";
    }
    return result + "}}\n";
}

WasmStaticManifest WasmStaticManifest::parse(std::string_view json) {
    std::string error, version;
    WasmStaticManifest manifest;
    bool has_base_url = false, has_packages = false;
    DataReader reader("keel-base-manifest.json", std::string(json), error, DataSyntax::Json);
    const auto fingerprint = [](std::string_view value) {
        return value.size() >= 16 && value.find_first_not_of("0123456789abcdef") == std::string_view::npos;
    };
    if (!reader.document([&] {
        return reader.object([&](const std::string& field) {
            if (field == "schema") return reader.string(version);
            if (field == "target") return reader.string(manifest.target);
            if (field == "abi_fingerprint") return reader.string(manifest.abi_fingerprint);
            if (field == "base_url") return (has_base_url = reader.string(manifest.base_url));
            if (field != "packages") return reader.fail("unknown field `" + field + "`");
            has_packages = true;
            return reader.object([&](const std::string& name) {
                if (!is_wasm_base_package(name)) return reader.fail("invalid base package `" + name + "`");
                auto& package = manifest.packages[name];
                bool has_preload = false;
                if (!reader.object([&](const std::string& key) {
                    if (key == "logical_id") return reader.string(package.logical_id);
                    if (key == "semantic_fingerprint") return reader.string(package.semantic_fingerprint);
                    if (key == "key") return reader.string(package.key);
                    if (key == "url") return reader.string(package.url);
                    if (key == "sha256") return reader.string(package.sha256);
                    if (key == "integrity") return reader.string(package.integrity);
                    if (key == "preload") return (has_preload = read_string_list(reader, package.preload));
                    return reader.fail("unknown package field `" + key + "`");
                })) return false;
                return (has_preload && fingerprint(package.semantic_fingerprint) &&
                    package.logical_id == "keel:" + name + "@" + package.semantic_fingerprint.substr(0, 16) &&
                    package.key.size() == 64 && fingerprint(package.key) &&
                    valid_wasm_package_path(package.url) &&
                    package.sha256.size() == 64 && fingerprint(package.sha256) &&
                    package.integrity == sri(package.sha256)) || reader.fail("invalid base package `" + name + "`");
            });
        });
    })) throw std::invalid_argument(error);
    if (version != schema || manifest.target.empty() || !fingerprint(manifest.abi_fingerprint) ||
        !has_base_url || !has_packages)
        throw std::invalid_argument("invalid WASM static manifest header");
    return manifest;
}

void WasmChunkPlan::apply_static_manifest(const WasmStaticManifest& manifest, std::string_view target,
                                         std::string_view base_url_override) {
    if (manifest.target != target)
        throw std::invalid_argument("WASM static manifest target mismatch");
    if (manifest.abi_fingerprint != target_abi_fingerprint)
        throw std::invalid_argument("WASM static manifest ABI fingerprint mismatch");
    const auto base = base_url_override.empty() ? std::string_view(manifest.base_url) : base_url_override;
    std::vector<std::pair<WasmChunk*, const WasmStaticPackage*>> external;
    for (auto& [name, chunk] : chunks) {
        const auto found = manifest.packages.find(name);
        if (!chunk.is_base() || found == manifest.packages.end()) continue;
        const auto& package = found->second;
        if (chunk.key != package.key || chunk.logical_id != package.logical_id ||
            chunk.package.semantic_fingerprint != package.semantic_fingerprint || chunk.preload != package.preload)
            throw std::invalid_argument("WASM static manifest mismatch for `" + name + "`");
        if (!valid_wasm_package_path(package.url))
            throw std::invalid_argument("invalid WASM static manifest URL for `" + name + "`");
        external.emplace_back(&chunk, &package);
    }
    for (const auto& [chunk, package] : external) {
        chunk->external = true;
        chunk->integrity = package->integrity;
        chunk->url = base.empty() ? package->url :
            std::string(base) + (base.ends_with('/') ? "" : "/") + package->url;
    }
}

}  // namespace keel::build
