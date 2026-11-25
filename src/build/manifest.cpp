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

}  // namespace keel::build
