#include "keel/build/global_cache.hpp"
#include "keel/codegen/kir_backend.h"
#include "keel/codegen/llvm_backend.hpp"
#include "keel/common/json.hpp"

#include <chrono>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <iterator>
#include <string>

extern "C" void keel_backend_set_global_cache_dir(const char* path);

namespace {

namespace fs = std::filesystem;

int failures = 0;

void check(bool condition, const char* message) {
    if (condition) return;
    std::cerr << "FAIL: " << message << '\n';
    ++failures;
}

struct Build {
    int status;
    double deserialize_ms;
    bool skipped;
    int total;
    int hits;
    int misses;
};

Build build(const std::string& kir, const fs::path& exe, int opt_level = 0, bool verify = false) {
#if defined(_WIN32)
    const char* link_flags = "/Brepro";
#else
    const char* link_flags = nullptr;
#endif
    const auto status = keel_backend_link_kir_ex(kir.c_str(), exe.string().c_str(), nullptr,
                                                 opt_level, 0, link_flags, verify, 1);
    const auto timing = keel::sema::JsonReader(keel_backend_last_timings_json()).read();
    return {static_cast<int>(status), timing.at("kir_deserialize_ms").number<double>().value_or(-1),
        timing.at("kir_materialization_skipped").flag(), timing.at("cgu_total").number<int>().value_or(-1),
        timing.at("cgu_hits").number<int>().value_or(-1), timing.at("cgu_misses").number<int>().value_or(-1)};
}

bool full_hit(const Build& build) {
    return build.status == 0 && build.deserialize_ms == 0 && build.skipped &&
        build.total >= 2 && build.hits == build.total && build.misses == 0 &&
        keel_backend_last_timing_us(7) > 0;
}

bool materialized(const Build& build) {
    return build.status == 0 && build.deserialize_ms > 0 && !build.skipped;
}

std::string read(const fs::path& path) {
    std::ifstream input(path, std::ios::binary);
    return {std::istreambuf_iterator<char>(input), std::istreambuf_iterator<char>()};
}

int run(const fs::path& executable) {
    std::string error;
    return keel::codegen::LlvmBackend::run_executable(executable.string(), error);
}

void test_module_manifest(const fs::path& work) {
    const auto first = work / "worktree-1" / "program.exe";
    const auto second = work / "worktree-2" / "program.exe";
    fs::create_directories(first.parent_path());
    fs::create_directories(second.parent_path());
    const keel::build::GlobalCacheLayout layout(work / "cache");
    keel_backend_set_global_cache_dir(layout.root().string().c_str());

    std::string kir = "KIR 2\nFN main i64\nRET (call value0)\nENDFN\n";
    for (int i = 0; i < 32; ++i)
        kir += "FN value" + std::to_string(i) + " i64\nRET (int 41)\nENDFN\n";

    const auto cold = build(kir, first);
    check(materialized(cold) && cold.total >= 2 && cold.misses == cold.total,
          "cold build materializes KIR and produces CGU objects");
    if (cold.status != 0) return;

    fs::path manifest;
    for (const auto& entry : fs::recursive_directory_iterator(layout.root())) {
        if (entry.path().extension() == ".cgu") manifest = entry.path();
    }
    const auto keys = keel::build::read_cgu_cache_index(manifest);
    check(keys.size() == static_cast<size_t>(cold.total), "manifest lists all CGUs in link order");
    if (keys.empty()) return;

    const auto first_binary = read(first);
    check(!first_binary.empty() && run(first) == 41, "cold executable returns expected value");
    check(full_hit(build(kir, first)), "second build skips KIR materialization");
    check(full_hit(build(kir, second)), "second worktree skips KIR materialization");
    check(first_binary == read(second) && run(second) == 41,
          "cross-worktree linked binary is byte-identical and executes identically");

    keel_backend_require_kir_materialization();
    const auto inspection = build(kir, second);
    check(materialized(inspection) && inspection.hits == inspection.total,
          "IR consumers materialize KIR and can reuse the individual CGUs");

    auto mutated = kir;
    mutated[mutated.find("41")] = '5';
    const auto changed = build(mutated, second);
    check(materialized(changed) && changed.misses == 1 && changed.hits == changed.total - 1 &&
          run(second) == 51, "one edited KIR byte invalidates the manifest and rebuilds only its CGU");
    check(materialized(build(kir, second, 0, true)), "LLVM verification invalidates the manifest");
    check(full_hit(build(kir, second, 0, true)), "LLVM verification has a reusable manifest of its own");
    const auto optimized = build(kir, second, 2);
    check(materialized(optimized) && optimized.total == 0 && run(second) == 41,
          "optimization bypasses the O0 module manifest");

    const auto object = layout.cgu_object_path(keys.front());
    fs::permissions(object, fs::perms::owner_write, fs::perm_options::add);
    fs::remove(object);
    const auto missing = build(kir, second);
    check(materialized(missing) && missing.misses == 1 && missing.hits == missing.total - 1,
          "a missing object disables the skip and rebuilds one CGU");
    check(full_hit(build(kir, second)), "missing object repair restores full hits");

    auto corrupted = read(object);
    check(!corrupted.empty(), "cached object exists after repair");
    if (corrupted.empty()) return;
    corrupted.back() ^= 1;
    fs::permissions(object, fs::perms::owner_write, fs::perm_options::add);
    std::ofstream(object, std::ios::binary | std::ios::trunc).write(corrupted.data(), corrupted.size());
    const auto corrupt = build(kir, second);
    check(materialized(corrupt) && corrupt.misses == 1 && corrupt.hits == corrupt.total - 1 &&
          run(second) == 41, "same-size object corruption is detected and repaired before linking");

    const auto stored_stamp = fs::last_write_time(object);
    fs::permissions(object, fs::perms::owner_write, fs::perm_options::add);
    std::ofstream(object, std::ios::binary | std::ios::trunc).write(corrupted.data(), corrupted.size());
    fs::last_write_time(object, stored_stamp);
    const auto* previous_mode = std::getenv("KEEL_CACHE_FULL_VERIFY");
    const std::string saved_mode = previous_mode ? previous_mode : "";
#if defined(_WIN32)
    _putenv_s("KEEL_CACHE_FULL_VERIFY", "1");
#else
    setenv("KEEL_CACHE_FULL_VERIFY", "1", 1);
#endif
    const auto audited = build(kir, second);
#if defined(_WIN32)
    _putenv_s("KEEL_CACHE_FULL_VERIFY", saved_mode.c_str());
#else
    if (saved_mode.empty()) unsetenv("KEEL_CACHE_FULL_VERIFY");
    else setenv("KEEL_CACHE_FULL_VERIFY", saved_mode.c_str(), 1);
#endif
    check(materialized(audited) && audited.misses == 1 && run(second) == 41,
          "full verification detects corruption with an unchanged size and mtime");

#if defined(__linux__)
    auto dwo = object;
    dwo += ".dwo";
    fs::remove(dwo);
    const auto debug_sidecar = build(kir, second);
    check(materialized(debug_sidecar) && debug_sidecar.misses == 1 && fs::exists(dwo),
          "missing split DWARF is rebuilt alongside its CGU");
#endif

    fs::remove(manifest);
    const auto missing_manifest = build(kir, second);
    check(materialized(missing_manifest) && missing_manifest.hits == missing_manifest.total,
          "a missing manifest falls back to verified per-CGU lookup");
    check(full_hit(build(kir, second)) && run(second) == 41, "rebuilt manifest is reusable");
    keel_backend_set_global_cache_dir(nullptr);
}

}  // namespace

int main() {
#if defined(_WIN32)
    _putenv_s("KEEL_CGU_COUNT", "4");
    _putenv_s("KEEL_CGU_CACHE", "1");
    _putenv_s("KEEL_CORO_MODE", "stackful");
#else
    setenv("KEEL_CGU_COUNT", "4", 1);
    setenv("KEEL_CGU_CACHE", "1", 1);
    setenv("KEEL_CORO_MODE", "stackful", 1);
#endif
    const auto nonce = std::chrono::steady_clock::now().time_since_epoch().count();
    const auto work = fs::temp_directory_path() / ("keel-global-cache-" + std::to_string(nonce));
    test_module_manifest(work);
    std::error_code error;
    fs::remove_all(work, error);
    return failures != 0;
}
