#include "keel/codegen/kir_backend.h"
#include "keel/codegen/llvm_backend.hpp"
#include "keel/kir/ir.hpp"

#include <array>
#include <charconv>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <sstream>
#include <string>
#include <string_view>
#include <vector>

#if defined(_WIN32)
#include <process.h>
#define KEEL_GETPID _getpid
#else
#include <unistd.h>
#define KEEL_GETPID getpid
#endif

extern "C" int64_t keel_backend_link_kir_ex(const char* kir_text, const char* out_exe_path,
                                            const char* keep_obj_path, int64_t opt_level,
                                            int64_t link_self_backend, const char* link_libraries,
                                            int64_t verify_llvm, int64_t retain_debug_obj);
extern "C" const char* keel_backend_last_timings_json(void);

namespace {

int failures = 0;

void check(bool condition, const std::string& label) {
    std::cout << (condition ? "PASS " : "FAIL ") << label << '\n';
    if (!condition) ++failures;
}

std::string read_text(const std::filesystem::path& path) {
    std::ifstream input(path, std::ios::binary);
    std::ostringstream contents;
    contents << input.rdbuf();
    return contents.str();
}

int run_and_capture(const std::filesystem::path& executable, std::string& output) {
    const auto capture = executable.string() + ".stdout";
    const auto command = "\"" + executable.string() + "\" > \"" + capture + "\" 2>&1";
    const int raw = std::system(command.c_str());
#if defined(_WIN32)
    const int code = raw;
#else
    const int code = raw == -1 ? -1 : (raw >> 8) & 0xff;
#endif
    output = read_text(capture);
    std::error_code error;
    std::filesystem::remove(capture, error);
    return code;
}

int64_t json_integer(std::string_view json, std::string_view key) {
    const auto needle = "\"" + std::string(key) + "\":";
    const auto position = json.find(needle);
    if (position == std::string_view::npos) return -1;
    const auto start = position + needle.size();
    const auto end = json.find_first_of(",}", start);
    if (end == std::string_view::npos) return -1;
    int64_t value = 0;
    const auto text = json.substr(start, end - start);
    const auto result = std::from_chars(text.data(), text.data() + text.size(), value);
    return result.ec == std::errc{} ? value : -1;
}

std::string make_kir(bool locations, std::string_view file = "src/alpha.keel") {
    std::ostringstream kir;
    kir << "KIR 2\n";
    if (locations) kir << "; @file 0 \"" << file << "\"\n";

    constexpr int helpers = 18;
    for (int index = 0; index < helpers; ++index) {
        const int base_line = 10 + index * 4;
        if (locations) kir << "; @loc 0 " << base_line << " 1\n";
        kir << "FN h" << index << " i64 x:i64\n";
        if (locations) kir << "; @loc 0 " << base_line + 2 << " 5\n";
        kir << "LET v" << index << " i64 (bin + (var x) (int " << index + 1 << "))\n";
        if (locations) kir << "; @loc 0 " << base_line + 3 << " 5\n";
        kir << "RET (var v" << index << ")\n";
        kir << "ENDFN\n";
    }

    if (locations) kir << "; @loc 0 90 1\n";
    kir << "FN add i64 a:i64 b:i64\n";
    if (locations) kir << "; @loc 0 92 5\n";
    kir << "LET sum i64 (bin + (var a) (var b))\n";
    if (locations) kir << "; @loc 0 93 5\n";
    kir << "RET (var sum)\n";
    kir << "ENDFN\n";

    if (locations) kir << "; @loc 0 100 1\n";
    kir << "FN main i64\n";
    if (locations) kir << "; @loc 0 102 5\n";
    kir << "LET a i64 (call add (int 20) (int 21))\n";
    if (locations) kir << "; @loc 0 103 5\n";
    kir << "EXPR (call print_i64 (var a))\n";
    if (locations) kir << "; @loc 0 104 5\n";
    kir << "LET b i64 (call h17 (int 1))\n";
    if (locations) kir << "; @loc 0 105 5\n";
    kir << "EXPR (call print_i64 (var b))\n";
    if (locations) kir << "; @loc 0 106 5\n";
    kir << "RET (int 0)\n";
    kir << "ENDFN\n";
    return kir.str();
}

void test_llvm_metadata(const std::filesystem::path& work) {
    keel::kir::TypePool types;
    keel::ir::IrModule module;
    keel::codegen::KirSourceLocationTable locations;
    std::string error;
    const auto kir = make_kir(true);
    const bool parsed = keel::codegen::deserialize_kir_module(kir, types, module, error, &locations);
    check(parsed, "KIR with @file/@loc parses for DWARF emission");
    if (!parsed) {
        std::cerr << error << '\n';
        return;
    }
    check(locations.files.size() == 1 && locations.files[0] == "src/alpha.keel",
          "@file table reaches the backend");

    keel::codegen::LlvmBackend backend;
    keel::codegen::CodegenOptions options;
    options.opt_level = 0;
    options.verify_llvm = true;
    std::string ir;
    check(backend.emit_llvm_ir(module, ir, error, options, &locations),
          "Debug LLVM IR verifies with DWARF metadata");
    check(ir.find("!DICompileUnit(") != std::string::npos, "Debug IR has a DICompileUnit");
    check(ir.find("Dwarf Version") != std::string::npos && ir.find("i32 5") != std::string::npos,
          "Debug IR declares Dwarf Version 5");
    check(ir.find("!DISubprogram(name: \"add\"") != std::string::npos &&
              ir.find("!DISubprogram(name: \"main\"") != std::string::npos &&
              ir.find("!DISubprogram(name: \"h17\"") != std::string::npos,
          "Debug IR has a DISubprogram per defined function");
    check(ir.find("!DIFile(filename: \"alpha.keel\"") != std::string::npos,
          "Debug IR preserves the .kir file table in DIFile entries");
    check(ir.find("!DILocation(line: 92") != std::string::npos &&
              ir.find("!DILocation(line: 102") != std::string::npos &&
              ir.find("!DILocation(line: 12") != std::string::npos,
          "Debug IR attaches .kir statement lines as DILocations");

    keel::kir::TypePool plain_types;
    keel::ir::IrModule plain_module;
    check(keel::codegen::deserialize_kir_module(make_kir(false), plain_types, plain_module, error),
          "KIR without source comments parses");
    std::string synthetic;
    keel::codegen::CodegenOptions synthetic_options;
    synthetic_options.opt_level = 0;
    synthetic_options.verify_llvm = true;
    check(backend.emit_llvm_ir(plain_module, synthetic, error, synthetic_options),
          "Debug build without source locations still verifies");
    check(synthetic.find("!DICompileUnit(") != std::string::npos &&
              synthetic.find("!DISubprogram(name: \"main\"") != std::string::npos,
          "synthetic Debug metadata is emitted without .kir locations");

    std::string release_ir;
    keel::codegen::CodegenOptions release_options;
    release_options.opt_level = 3;
    release_options.verify_llvm = true;
    check(backend.emit_llvm_ir(module, release_ir, error, release_options, &locations),
          "Release LLVM IR verifies");
    check(release_ir.find("!DICompileUnit(") == std::string::npos &&
              release_ir.find("Dwarf Version") == std::string::npos,
          "Release builds remain free of DWARF metadata");

    (void)work;
}

struct LinkResult {
    int code = -1;
    int64_t total = 0;
    int64_t hits = 0;
    int64_t misses = 0;
    std::string timings;
};

LinkResult build_kir(const std::string& kir, const std::filesystem::path& executable,
                     const char* keep_object) {
    const int code = static_cast<int>(keel_backend_link_kir_ex(
        kir.c_str(), executable.string().c_str(), keep_object, 0, 0, nullptr, 1, 0));
    LinkResult result;
    result.code = code;
    result.timings = keel_backend_last_timings_json();
    result.total = json_integer(result.timings, "cgu_total");
    result.hits = json_integer(result.timings, "cgu_hits");
    result.misses = json_integer(result.timings, "cgu_misses");
    return result;
}

#if defined(__APPLE__)
std::vector<std::string> debug_map_objects(const std::filesystem::path& executable) {
    const auto capture = executable.string() + ".nm";
    const auto command = "nm -ap \"" + executable.string() + "\" > \"" + capture + "\" 2>&1";
    (void)std::system(command.c_str());
    const auto text = read_text(capture);
    std::error_code error;
    std::filesystem::remove(capture, error);

    std::vector<std::string> objects;
    std::istringstream lines(text);
    for (std::string line; std::getline(lines, line);) {
        const auto marker = line.find(" OSO ");
        if (marker == std::string::npos) continue;
        auto path = line.substr(marker + 5);
        while (!path.empty() && (path.back() == '\r' || path.back() == ' ' || path.back() == '\t'))
            path.pop_back();
        const auto start = path.find_first_not_of(" \t");
        if (start == std::string::npos) continue;
        objects.push_back(path.substr(start));
    }
    return objects;
}

bool has_dwarf_sections(const std::filesystem::path& object) {
    const auto bytes = read_text(object);
    return bytes.find("__DWARF") != std::string::npos &&
           bytes.find("__debug_info") != std::string::npos;
}
#endif

void test_single_object_debug(const std::filesystem::path& work, const std::string& kir) {
    const auto executable = work / "dwarf-single";
    const auto object = work / "dwarf-single.o";
    const auto result = build_kir(kir, executable, object.string().c_str());
    check(result.code == 0 && result.total == 0, "single-object Debug build succeeds");
    check(std::filesystem::exists(object), "single-object Debug .o is retained");
    std::string output;
    const int code = result.code == 0 ? run_and_capture(executable, output) : -1;
    check(code == 0 && output == "41\n19\n", "single-object Debug executable output is exact");

#if defined(__APPLE__)
    const auto objects = debug_map_objects(executable);
    check(!objects.empty(), "linked Debug executable carries N_OSO debug map entries");
    bool resolvable = !objects.empty();
    for (const auto& path : objects) {
        if (!std::filesystem::is_regular_file(path)) resolvable = false;
    }
    check(resolvable, "every N_OSO entry points at an existing object file");
    check(has_dwarf_sections(object), "retained Debug .o contains __DWARF sections");
#else
    (void)work;
#endif
}

void test_sharded_debug(const std::filesystem::path& work) {
    const auto cache = work / "cache";
#if defined(_WIN32)
    _putenv_s("KEEL_GLOBAL_CACHE_DIR", cache.string().c_str());
    _putenv_s("KEEL_CGU_COUNT", "4");
#else
    setenv("KEEL_GLOBAL_CACHE_DIR", cache.string().c_str(), 1);
    setenv("KEEL_CGU_COUNT", "4", 1);
#endif

    const auto executable = work / "dwarf-sharded";
    const auto kir = make_kir(true);
    const auto cold = build_kir(kir, executable, nullptr);
    check(cold.code == 0, "sharded Debug build succeeds");
    check(cold.total >= 2 && cold.misses == cold.total, "cold sharded Debug compiles every CGU");
    std::string output;
    const int cold_code = cold.code == 0 ? run_and_capture(executable, output) : -1;
    check(cold_code == 0 && output == "41\n19\n", "sharded Debug executable output is exact");

    const auto warm = build_kir(kir, executable, nullptr);
    check(warm.code == 0 && warm.hits == warm.total && warm.misses == 0,
          "unchanged sharded Debug build hits every cached object");

    std::string relocated = kir;
    const auto file_line = relocated.find("; @file 0 \"src/alpha.keel\"");
    if (file_line != std::string::npos)
        relocated.replace(file_line, std::strlen("; @file 0 \"src/alpha.keel\""),
                          "; @file 0 \"/tmp/other-workspace/src/alpha.keel\"");
    const auto relocated_exe = work / "dwarf-sharded-relocated";
    const auto moved = build_kir(relocated, relocated_exe, nullptr);
    check(moved.code == 0 && moved.hits == moved.total && moved.misses == 0,
          "virtualized source paths reuse sharded Debug CGU objects");

#if defined(__APPLE__)
    const auto objects = debug_map_objects(executable);
    check(objects.size() >= 2, "sharded Debug executable carries per-CGU N_OSO entries");
    bool all_exist = !objects.empty();
    bool all_dwarf = !objects.empty();
    for (const auto& path : objects) {
        if (!std::filesystem::is_regular_file(path)) all_exist = false;
        if (!has_dwarf_sections(path)) all_dwarf = false;
    }
    check(all_exist, "every sharded N_OSO entry points at a persistent cached .o");
    check(all_dwarf, "every sharded Debug .o contains __DWARF sections");
    const auto relocated_objects = debug_map_objects(relocated_exe);
    check(!relocated_objects.empty(), "relocated sharded build still carries N_OSO entries");
#endif

    std::cout << "DWARF sharded: total=" << cold.total << " hits=" << cold.hits
              << " misses=" << cold.misses << " warm_hits=" << warm.hits << '\n';
}

}  // namespace

int main() {
    namespace fs = std::filesystem;
    const auto work = fs::temp_directory_path() /
        ("keel-dwarf-test-" + std::to_string(static_cast<long long>(KEEL_GETPID())));
    std::error_code error;
    fs::remove_all(work, error);
    fs::create_directories(work, error);

    test_llvm_metadata(work);
    test_single_object_debug(work, make_kir(true));
    test_sharded_debug(work);

    fs::remove_all(work, error);
    if (failures != 0) {
        std::cerr << failures << " DWARF test(s) failed\n";
        return 1;
    }
    std::cout << "All DWARF debug tests passed\n";
    return 0;
}
