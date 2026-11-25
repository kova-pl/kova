#include <unordered_map>
#include "keel/build/registry.hpp"
#include <algorithm>
#include <array>
#include "keel/build/manifest.hpp"

#include "keel/common/diag.hpp"
#include "keel/common/source.hpp"
#include "keel/frontend/lexer.hpp"
#include "keel/frontend/literals.hpp"

#include <charconv>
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

uint32_t fnv1a_32(std::string_view sv) noexcept {
    uint32_t h = 2166136261u;
    for (unsigned char c : sv) {
        h ^= c;
        h *= 16777619u;
    }
    return h;
}

bool ascii_letter(char c) {
    return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z');
}

bool ascii_digit(char c) {
    return c >= '0' && c <= '9';
}

bool valid_version(std::string_view text) {
    for (int part = 0; part < 3; ++part) {
        const size_t dot = text.find('.');
        const auto component = text.substr(0, dot);
        if (component.empty() || (component.size() > 1 && component.front() == '0')) return false;
        uint32_t value = 0;
        const auto [end, ec] = std::from_chars(component.data(), component.data() + component.size(), value);
        if (ec != std::errc{} || end != component.data() + component.size()) return false;
        if (part == 2) return dot == std::string_view::npos;
        if (dot == std::string_view::npos) return false;
        text.remove_prefix(dot + 1);
    }
    return false;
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

// Keep this parser confined to data literals. No AST lowering or evaluation is involved.
class DataReader {
public:
    DataReader(std::string filename, const std::string& content, std::string& error)
        : src_(std::move(filename), content), err_(error) {
        err_.clear();
        DiagEngine diag;
        toks_ = Lexer(src_, diag).tokenize();
        if (diag.has_errors()) fail("invalid token");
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
        const auto parsed = parse_integer_magnitude(raw);
        if (parsed.error != std::errc{}) return fail("invalid or overflowing integer literal");
        value = parsed.magnitude;
        return true;
    }

    bool tag(std::string& value) {
        if (!expect(TokenKind::Dot)) return false;
        if (kind() != TokenKind::Ident && kind() != TokenKind::KwUnsafe) return fail("expected enum tag");
        value = text();
        return word(value);
    }

    template <typename ReadField>
    bool object(ReadField read) {
        take(TokenKind::Dot);
        std::unordered_set<std::string> fields;
        return sequence(TokenKind::LBrace, TokenKind::RBrace, [&] {
            if (text().empty() || (!ascii_letter(text().front()) && text().front() != '_')) {
                return fail("expected a field name");
            }
            std::string field(text());
            word(field);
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
        while (kind() == TokenKind::DocComment || kind() == TokenKind::Newline ||
               (kind() == TokenKind::Semi && toks_[pos_].is_synthetic_semi())) ++pos_;
    }

    template <typename Read>
    bool sequence(TokenKind open, TokenKind close, Read read) {
        if (!expect(open)) return false;
        while (!take(close)) {
            if (!read()) return false;
            if (take(close)) return true;
            if (!expect(TokenKind::Comma)) return false;
        }
        return true;
    }

    SourceFile src_;
    std::string& err_;
    std::vector<Token> toks_;
    size_t pos_ = 0;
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
    return reader.string(output) && (valid_version(output) || reader.fail("expected version MAJOR.MINOR.PATCH"));
}

bool read_option_value(DataReader& reader, OptionValue& value) {
    switch (reader.kind()) {
        case TokenKind::KwTrue:
        case TokenKind::KwFalse:
            return reader.boolean(value.emplace<bool>());
        case TokenKind::StringLit:
            return reader.string(value.emplace<std::string>());
        case TokenKind::Dot:
            return reader.tag(value.emplace<EnumOptionValue>().tag);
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

bool read_dependencies(DataReader& reader, std::map<std::string, ManifestDependency>& deps) {
    return reader.object([&](const std::string& alias) {
        ManifestDependency dep;
        dep.package = alias;
        if (!reader.object([&](const std::string& key) {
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
            if (key == "options") return reader.object([&](const std::string& option) {
                return read_option_value(reader, dep.options[option]);
            });
            return reader.fail("unknown dependency field `" + key + "`");
        })) return false;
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

bool parse_keel_mod(const std::string& content, Manifest& out, std::string& err) {
    DataReader reader("keel.mod", content, err);
    Manifest mod;
    if (!reader.document([&] {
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
            if (key == "deps") return read_dependencies(reader, mod.deps);
            if (key == "build_deps") return read_dependencies(reader, mod.build_deps);
            if (key == "dev_deps") return read_dependencies(reader, mod.dev_deps);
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
    })) return false;
    if (!valid_package_name(mod.name)) return reader.fail("missing or invalid package name");
    if (mod.fingerprint && !verify_fingerprint(mod.name, mod.fingerprint)) {
        return reader.fail("fingerprint checksum mismatch for package `" + mod.name + "`");
    }
    out = std::move(mod);
    return true;
}

bool parse_keel_work(const std::string& content, WorkspaceManifest& out, std::string& err) {
    DataReader reader("keel.work", content, err);
    WorkspaceManifest work;
    bool has_members = false;
    if (!reader.document([&] {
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
                    return reader.string(value) &&
                        ((key == "overrides" ? valid_relative_path(value, true) :
                          value.starts_with("sparse+https://") && value.ends_with('/')) ||
                         reader.fail("invalid workspace " + key + " entry `" + alias + "`"));
                });
            }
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
    })) return false;
    if (!has_members) return reader.fail("missing members array");
    out = std::move(work);
    return true;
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
           << "    keel: \"0.1.0\",\n"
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
    fs::path tests_dir = fs::path(pkg_dir) / "tests";
    if (fs::is_directory(tests_dir)) {
        for (const auto& entry : fs::directory_iterator(tests_dir)) {
            if (entry.is_regular_file() && entry.path().filename().string().ends_with("_test.keel")) {
                dag.test_files.push_back(entry.path().string());
            }
        }
    }
    std::ranges::sort(dag.test_files);
    return dag;
}

std::string eject_build_keel(const Manifest& mod, const DefaultStepDag& dag) {
    std::ostringstream ss;
    ss << "package build\n\nimport std.build\n\npub fn build(mut b: Build) void {\n";
    if (!dag.entry_bin.empty()) {
        ss << "    let exe = b.add_exe(name: \"" << mod.name << "\", root: b.path(\"src/main.keel\"))\n"
           << "    b.install_artifact(exe)\n";
    }
    if (!dag.entry_lib.empty()) {
        ss << "    let lib = b.add_lib(name: \"" << mod.name << "\", root: b.path(\"src/lib.keel\"))\n"
           << "    b.install_artifact(lib)\n";
    }
    ss << "}\n";
    return ss.str();
}


namespace {

std::string sha256_hex_str(std::string_view data) {
    static constexpr uint32_t k[64] = {
        0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
        0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
        0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
        0x983e5152,0xa831c66d,0xb00327c8,0xbef9a3f7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
        0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
        0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
        0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
        0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2
    };
    uint32_t h[8] = {
        0x6a09e667,0xbb67ae85,0x3c6ef372,0xa54ff53a,
        0x510e527f,0x9b05688c,0x1f83d9ab,0x5be0cd19
    };
    auto rotr = [](uint32_t x, uint32_t n) noexcept { return (x >> n) | (x << (32 - n)); };
    std::vector<uint8_t> msg(data.begin(), data.end());
    uint64_t bit_len = static_cast<uint64_t>(msg.size()) * 8ULL;
    msg.push_back(0x80);
    while ((msg.size() % 64) != 56) msg.push_back(0x00);
    for (int i = 7; i >= 0; --i) msg.push_back(static_cast<uint8_t>((bit_len >> (i * 8)) & 0xFF));
    for (size_t off = 0; off < msg.size(); off += 64) {
        uint32_t w[64];
        for (int i = 0; i < 16; ++i) {
            w[i] = (uint32_t(msg[off + i * 4]) << 24) | (uint32_t(msg[off + i * 4 + 1]) << 16) |
                   (uint32_t(msg[off + i * 4 + 2]) << 8) | uint32_t(msg[off + i * 4 + 3]);
        }
        for (int i = 16; i < 64; ++i) {
            uint32_t s0 = rotr(w[i - 15], 7) ^ rotr(w[i - 15], 18) ^ (w[i - 15] >> 3);
            uint32_t s1 = rotr(w[i - 2], 17) ^ rotr(w[i - 2], 19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16] + s0 + w[i - 7] + s1;
        }
        uint32_t a = h[0], b = h[1], c = h[2], d = h[3];
        uint32_t e = h[4], f = h[5], g = h[6], hh = h[7];
        for (int i = 0; i < 64; ++i) {
            uint32_t S1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25);
            uint32_t ch = (e & f) ^ ((~e) & g);
            uint32_t temp1 = hh + S1 + ch + k[i] + w[i];
            uint32_t S0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22);
            uint32_t maj = (a & b) ^ (a & c) ^ (b & c);
            uint32_t temp2 = S0 + maj;
            hh = g; g = f; f = e; e = d + temp1;
            d = c; c = b; b = a; a = temp1 + temp2;
        }
        h[0] += a; h[1] += b; h[2] += c; h[3] += d;
        h[4] += e; h[5] += f; h[6] += g; h[7] += hh;
    }
    std::ostringstream hex;
    hex << std::hex << std::setfill('0');
    for (int i = 0; i < 8; ++i) hex << std::setw(8) << h[i];
    return hex.str();
}

std::string json_field(std::string_view line, std::string_view key) {
    std::string pat = "\"";
    pat += key;
    pat += "\":\"";
    size_t pos = line.find(pat);
    if (pos == std::string_view::npos) return {};
    pos += pat.size();
    size_t end = line.find('"', pos);
    return end == std::string_view::npos ? std::string{} : std::string(line.substr(pos, end - pos));
}

std::vector<std::string> json_str_array(std::string_view line, std::string_view key) {
    std::vector<std::string> out;
    std::string pat = "\"";
    pat += key;
    pat += "\":[";
    size_t pos = line.find(pat);
    if (pos == std::string_view::npos) return out;
    pos += pat.size();
    size_t end = line.find(']', pos);
    if (end == std::string_view::npos) return out;
    std::string_view arr = line.substr(pos, end - pos);
    size_t i = 0;
    while (i < arr.size()) {
        size_t q1 = arr.find('"', i);
        if (q1 == std::string_view::npos) break;
        size_t q2 = arr.find('"', q1 + 1);
        if (q2 == std::string_view::npos) break;
        out.emplace_back(arr.substr(q1 + 1, q2 - q1 - 1));
        i = q2 + 1;
    }
    return out;
}

}  // namespace

std::string sparse_index_rel_path(const std::string& pkg_name) {
    if (pkg_name.size() == 1) return "1/" + pkg_name;
    if (pkg_name.size() == 2) return "2/" + pkg_name;
    if (pkg_name.size() == 3) return "3/" + pkg_name.substr(0, 1) + "/" + pkg_name;
    return pkg_name.substr(0, 2) + "/" + pkg_name.substr(2, 2) + "/" + pkg_name;
}

bool parse_sparse_index_ndjson(const std::string& ndjson,
                               std::vector<SparseIndexRecord>& out,
                               std::string& err) {
    out.clear();
    std::istringstream iss(ndjson);
    std::string line;
    while (std::getline(iss, line)) {
        if (line.empty()) continue;
        SparseIndexRecord rec;
        rec.name = json_field(line, "name");
        rec.version = json_field(line, "vers");
        rec.hash = json_field(line, "hash");
        rec.url = json_field(line, "url");
        rec.capabilities = json_str_array(line, "capabilities");
        if (rec.name.empty() || rec.version.empty() || rec.hash.empty()) {
            err = "malformed sparse index record: missing name/vers/hash";
            return false;
        }
        out.push_back(std::move(rec));
    }
    return true;
}

std::string compute_package_tree_hash(const std::string& dir,
                                      const std::vector<std::string>& paths_whitelist) {
    namespace fs = std::filesystem;
    std::vector<fs::path> files;
    if (fs::exists(dir)) {
        for (const auto& entry : fs::recursive_directory_iterator(dir)) {
            if (!entry.is_regular_file()) continue;
            std::string rel = fs::relative(entry.path(), dir).generic_string();
            if (!paths_whitelist.empty()) {
                bool allowed = false;
                for (const auto& prefix : paths_whitelist) {
                    if (rel == prefix || rel.starts_with(prefix + "/")) {
                        allowed = true;
                        break;
                    }
                }
                if (!allowed) continue;
            }
            files.push_back(entry.path());
        }
    }
    std::sort(files.begin(), files.end());
    std::ostringstream canonical;
    for (const auto& f : files) {
        std::string rel = fs::relative(f, dir).generic_string();
        std::ifstream ifs(f, std::ios::binary);
        std::ostringstream content;
        content << ifs.rdbuf();
        std::string bytes = content.str();
        canonical << rel << '\0' << bytes.size() << '\0' << bytes << '\n';
    }
    return "sha256:" + sha256_hex_str(canonical.str());
}

std::string serialize_keel_lock(const Lockfile& lock) {
    std::ostringstream out;
    out << "{\n  \"lock_version\": 1,\n  \"packages\": [\n";
    for (size_t i = 0; i < lock.entries.size(); ++i) {
        const auto& e = lock.entries[i];
        out << "    {\"name\":\"" << e.name << "\",\"vers\":\"" << e.version
            << "\",\"hash\":\"" << e.hash << "\",\"url\":\"" << e.url
            << "\",\"lazy\":" << (e.lazy ? "true" : "false") << ",\"capabilities\":[";
        for (size_t j = 0; j < e.capabilities.size(); ++j) {
            if (j > 0) out << ",";
            out << "\"" << e.capabilities[j] << "\"";
        }
        out << "]}" << (i + 1 < lock.entries.size() ? "," : "") << "\n";
    }
    out << "  ]\n}\n";
    return out.str();
}

bool parse_keel_lock(const std::string& content, Lockfile& out, std::string& err) {
    out.entries.clear();
    std::istringstream iss(content);
    std::string line;
    while (std::getline(iss, line)) {
        if (line.find("\"name\":") == std::string::npos) continue;
        LockEntry e;
        e.name = json_field(line, "name");
        e.version = json_field(line, "vers");
        e.hash = json_field(line, "hash");
        e.url = json_field(line, "url");
        e.lazy = line.find("\"lazy\":true") != std::string::npos;
        e.capabilities = json_str_array(line, "capabilities");
        if (e.name.empty() || e.hash.empty()) {
            err = "invalid keel.lock entry";
            return false;
        }
        out.entries.push_back(std::move(e));
    }
    return true;
}

bool verify_locked_entry(const LockEntry& entry,
                         bool is_active_platform,
                         const std::string& pkg_dir,
                         const std::vector<std::string>& paths_whitelist,
                         std::string& err) {
    if (entry.lazy && !is_active_platform) {
        return true;  // Zero network/disk I/O for inactive lazy dependencies
    }
    std::string actual = compute_package_tree_hash(pkg_dir, paths_whitelist);
    if (actual != entry.hash) {
        err = "keel.lock integrity violation for `" + entry.name + "@" + entry.version +
              "`: expected `" + entry.hash + "`, got `" + actual + "`";
        return false;
    }
    return true;
}

std::vector<CapabilityEscalation> audit_capability_escalation(const Lockfile& old_lock,
                                                              const Lockfile& new_lock) {
    std::unordered_map<std::string, const LockEntry*> old_map;
    for (const auto& e : old_lock.entries) old_map[e.name] = &e;

    std::vector<CapabilityEscalation> escalations;
    for (const auto& ne : new_lock.entries) {
        std::unordered_set<std::string> prev_caps;
        std::string old_ver = "<new>";
        if (auto it = old_map.find(ne.name); it != old_map.end()) {
            old_ver = it->second->version;
            for (const auto& c : it->second->capabilities) prev_caps.insert(c);
        }
        CapabilityEscalation esc;
        esc.package_name = ne.name;
        esc.old_version = old_ver;
        esc.new_version = ne.version;
        for (const auto& c : ne.capabilities) {
            if (!prev_caps.contains(c)) esc.added_capabilities.push_back(c);
        }
        if (!esc.added_capabilities.empty()) escalations.push_back(std::move(esc));
    }
    return escalations;
}

bool vendor_packages(const Lockfile& lock,
                     const std::string& cache_root,
                     const std::string& vendor_dir,
                     std::string& err) {
    namespace fs = std::filesystem;
    std::error_code ec;
    fs::create_directories(vendor_dir, ec);
    for (const auto& e : lock.entries) {
        fs::path src = fs::path(cache_root) / e.hash;
        if (!fs::exists(src)) {
            if (e.lazy) continue;
            err = "missing cached package for vendor: `" + e.name + "` (" + src.string() + ")";
            return false;
        }
        fs::path dst = fs::path(vendor_dir) / (e.name + "-" + e.version);
        fs::remove_all(dst, ec);
        fs::copy(src, dst, fs::copy_options::recursive, ec);
        if (ec) {
            err = "failed to vendor `" + e.name + "`: " + ec.message();
            return false;
        }
    }
    return true;
}

}  // namespace keel::build
