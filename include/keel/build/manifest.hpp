#pragma once

#include <cstdint>
#include <string>
#include <vector>

namespace keel::build {

struct Manifest {
    std::string name;
    std::string version = "0.1.0";
    uint64_t fingerprint = 0;
    std::string min_keel_version = "0.1.0";
    std::vector<std::string> paths;
    std::vector<std::string> capabilities;  // .net, .fs, .env, .proc, .ffi, .unsafe
    std::vector<std::string> dependencies;
    std::string links_native;
};

struct WorkspaceManifest {
    std::vector<std::string> members;
};

struct DefaultStepDag {
    std::string package_name;
    std::string entry_bin;   // e.g. src/main.keel
    std::string entry_lib;   // e.g. src/lib.keel
    std::string out_prefix = "keel-out";
    std::vector<std::string> test_files;
};

// Generates a 64-bit anti-hijack fingerprint: upper 32 bits random ID, lower 32 bits FNV1a(name).
[[nodiscard]] uint64_t generate_fingerprint(const std::string& pkg_name);
[[nodiscard]] bool verify_fingerprint(const std::string& pkg_name, uint64_t fp) noexcept;
[[nodiscard]] std::string format_fingerprint_hex(uint64_t fp);

// Pure-data isomorphic parser for `keel.mod` and `keel.work` (zero code execution).
[[nodiscard]] bool parse_keel_mod(const std::string& content, Manifest& out, std::string& err);
[[nodiscard]] bool parse_keel_work(const std::string& content, WorkspaceManifest& out, std::string& err);

// Initializes a new Keel package directory (`keel init [--bin | --lib | --work]`).
[[nodiscard]] bool init_package(const std::string& dir, const std::string& name,
                                const std::string& mode, std::string& err);

// Synthesizes a zero-boilerplate default Step DAG from package directory layout.
[[nodiscard]] DefaultStepDag synthesize_default_dag(const std::string& pkg_dir, const Manifest& mod);

// Generates an explicit `build.keel` equivalent to the default Step DAG (`--eject-build`).
[[nodiscard]] std::string eject_build_keel(const Manifest& mod, const DefaultStepDag& dag);

}  // namespace keel::build
