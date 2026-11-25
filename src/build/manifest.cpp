#include <unordered_map>
#include "keel/build/registry.hpp"
#include <algorithm>
#include <array>
#include "keel/build/manifest.hpp"

#include "keel/common/diag.hpp"
#include "keel/common/source.hpp"
#include "keel/frontend/lexer.hpp"

#include <cstdlib>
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

std::string unquote(std::string_view sv) {
    if (sv.size() >= 2 && sv.front() == '"' && sv.back() == '"') {
        return std::string(sv.substr(1, sv.size() - 2));
    }
    return std::string(sv);
}

bool is_valid_capability(const std::string& cap) {
    static const std::unordered_set<std::string> kValid = {
        "net", "fs", "env", "proc", "ffi", "unsafe"
    };
    return kValid.contains(cap);
}

}  // namespace

uint64_t generate_fingerprint(const std::string& pkg_name) {
    std::random_device rd;
    uint32_t rand_hi = rd();
    if (rand_hi == 0) rand_hi = 0x9E3779B9u;
    uint32_t checksum_lo = fnv1a_32(pkg_name);
    return (static_cast<uint64_t>(rand_hi) << 32) | static_cast<uint64_t>(checksum_lo);
}

bool verify_fingerprint(const std::string& pkg_name, uint64_t fp) noexcept {
    if (fp == 0) return false;
    return static_cast<uint32_t>(fp & 0xFFFF'FFFFULL) == fnv1a_32(pkg_name);
}

std::string format_fingerprint_hex(uint64_t fp) {
    std::ostringstream ss;
    ss << "0x" << std::hex << std::setw(16) << std::setfill('0') << fp;
    return ss.str();
}

bool parse_keel_mod(const std::string& content, Manifest& out, std::string& err) {
    SourceFile src("keel.mod", content);
    DiagEngine diag;
    Lexer lex(src, diag);
    auto toks = lex.tokenize();
    if (diag.has_errors()) {
        err = "lexical error in keel.mod";
        return false;
    }

    auto text = [&](size_t i) -> std::string_view { return src.slice(toks[i].span()); };
    size_t i = 0;
    while (i < toks.size() && toks[i].kind != TokenKind::Eof) {
        if (toks[i].kind == TokenKind::Ident && i + 2 < toks.size() && toks[i + 1].kind == TokenKind::Colon) {
            std::string key(text(i));
            i += 2;
            if (key == "name" && toks[i].kind == TokenKind::StringLit) {
                out.name = unquote(text(i++));
            } else if (key == "version" && toks[i].kind == TokenKind::StringLit) {
                out.version = unquote(text(i++));
            } else if (key == "keel" && toks[i].kind == TokenKind::StringLit) {
                out.min_keel_version = unquote(text(i++));
            } else if (key == "links_native" && toks[i].kind == TokenKind::StringLit) {
                out.links_native = unquote(text(i++));
            } else if (key == "fingerprint" && toks[i].kind == TokenKind::IntLit) {
                std::string raw(text(i++));
                out.fingerprint = std::strtoull(raw.c_str(), nullptr, 0);
            } else if ((key == "paths" || key == "capabilities" || key == "dependencies") &&
                       toks[i].kind == TokenKind::LBracket) {
                ++i;
                while (i < toks.size() && toks[i].kind != TokenKind::RBracket && toks[i].kind != TokenKind::Eof) {
                    if (toks[i].kind == TokenKind::StringLit) {
                        std::string v = unquote(text(i));
                        if (key == "paths") out.paths.push_back(v);
                        else if (key == "dependencies") out.dependencies.push_back(v);
                    } else if (key == "capabilities" && toks[i].kind == TokenKind::Dot &&
                               i + 1 < toks.size() && toks[i + 1].kind == TokenKind::Ident) {
                        std::string cap(text(i + 1));
                        if (!is_valid_capability(cap)) {
                            err = "invalid capability `." + cap + "` in keel.mod";
                            return false;
                        }
                        out.capabilities.push_back(cap);
                        ++i;
                    }
                    ++i;
                }
                if (i < toks.size() && toks[i].kind == TokenKind::RBracket) ++i;
            }
            continue;
        }
        ++i;
    }

    if (out.name.empty()) {
        err = "keel.mod missing required `name` field";
        return false;
    }
    if (out.fingerprint != 0 && !verify_fingerprint(out.name, out.fingerprint)) {
        err = "keel.mod fingerprint checksum mismatch for package `" + out.name + "`";
        return false;
    }
    return true;
}

bool parse_keel_work(const std::string& content, WorkspaceManifest& out, std::string& err) {
    SourceFile src("keel.work", content);
    DiagEngine diag;
    Lexer lex(src, diag);
    auto toks = lex.tokenize();
    if (diag.has_errors()) {
        err = "lexical error in keel.work";
        return false;
    }

    auto text = [&](size_t i) -> std::string_view { return src.slice(toks[i].span()); };
    for (size_t i = 0; i < toks.size(); ++i) {
        if (toks[i].kind == TokenKind::Ident && text(i) == "members" &&
            i + 2 < toks.size() && toks[i + 1].kind == TokenKind::Colon &&
            toks[i + 2].kind == TokenKind::LBracket) {
            i += 3;
            while (i < toks.size() && toks[i].kind != TokenKind::RBracket && toks[i].kind != TokenKind::Eof) {
                if (toks[i].kind == TokenKind::StringLit) out.members.push_back(unquote(text(i)));
                ++i;
            }
        }
    }
    return true;
}

bool init_package(const std::string& dir, const std::string& name,
                  const std::string& mode, std::string& err) {
    namespace fs = std::filesystem;
    std::error_code ec;
    fs::create_directories(fs::path(dir) / "src", ec);
    if (ec) { err = ec.message(); return false; }

    if (mode == "work") {
        std::ofstream wf(fs::path(dir) / "keel.work");
        wf << "{\n    members: [\n        \"packages/app\",\n    ],\n}\n";
        return true;
    }

    const uint64_t fp = generate_fingerprint(name);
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
    }
    if (mode == "lib") {
        std::ofstream lf(fs::path(dir) / "src" / "lib.keel");
        lf << "package " << name << "\n\npub fn add(a: i64, b: i64) i64 {\n    return a + b\n}\n";
    } else {
        std::ofstream bf(fs::path(dir) / "src" / "main.keel");
        bf << "package " << name << "\n\npub fn main() i64 {\n    println(\"Hello from " << name << "!\")\n    return 0\n}\n";
    }
    return true;
}

DefaultStepDag synthesize_default_dag(const std::string& pkg_dir, const Manifest& mod) {
    namespace fs = std::filesystem;
    DefaultStepDag dag;
    dag.package_name = mod.name;
    if (fs::exists(fs::path(pkg_dir) / "src" / "main.keel")) {
        dag.entry_bin = (fs::path(pkg_dir) / "src" / "main.keel").string();
    }
    if (fs::exists(fs::path(pkg_dir) / "src" / "lib.keel")) {
        dag.entry_lib = (fs::path(pkg_dir) / "src" / "lib.keel").string();
    }
    fs::path tests_dir = fs::path(pkg_dir) / "tests";
    if (fs::exists(tests_dir)) {
        for (const auto& entry : fs::directory_iterator(tests_dir)) {
            if (entry.path().filename().string().ends_with("_test.keel")) {
                dag.test_files.push_back(entry.path().string());
            }
        }
    }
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
