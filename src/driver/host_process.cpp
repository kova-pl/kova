#include "keel/codegen/kir_backend.h"

#include <cstdlib>
#include <filesystem>
#include <string_view>
#include <iostream>
#include <vector>

extern "C" const char* keel_argv(int64_t index);
extern "C" int64_t keel_argc();

namespace keel::driver {
bool check_uses_host_tool_cli(int argc, char** argv);
}

namespace {

void enable_semantic_locations() {
#if defined(_WIN32)
    _putenv_s("KEEL_KIR_LOCS", "1");
#else
    ::setenv("KEEL_KIR_LOCS", "1", 1);
#endif
}

}  // namespace

extern "C" int64_t keel_host_check_uses_tool(int64_t argc) {
    std::vector<char*> argv;
    argv.reserve(static_cast<size_t>(argc) + 1);
    for (int64_t i = 0; i < argc; ++i) {
        auto* argument = const_cast<char*>(keel_argv(i));
        if (i >= 2 && std::string_view(argument) == "--emit-sema-json") enable_semantic_locations();
        argv.push_back(argument);
    }
    argv.push_back(nullptr);
    return keel::driver::check_uses_host_tool_cli(static_cast<int>(argc), argv.data()) ? 1 : 0;
}

extern "C" int64_t keel_host_dispatch_current_tool(int64_t argc) {
    const std::string_view command = keel_argv(1);
    if (command == "lint" || command == "inspect" || command == "check")
        enable_semantic_locations();
    std::vector<char*> argv;
    argv.reserve(static_cast<size_t>(argc) + 1);
    for (int64_t i = 0; i < argc; ++i) argv.push_back(const_cast<char*>(keel_argv(i)));
    argv.push_back(nullptr);
    return keel_host_dispatch_tool(static_cast<int>(argc), argv.data());
}

extern "C" int64_t keel_host_run(const char* executable, int64_t args_start, const char* working_directory) {
    namespace fs = std::filesystem;
    try {
        struct RestoreDirectory {
            fs::path path;
            ~RestoreDirectory() {
                if (!path.empty()) {
                    std::error_code error;
                    fs::current_path(path, error);
                }
            }
        } restore;
        const auto path = fs::absolute(executable).string();
        if (working_directory && *working_directory) {
            restore.path = fs::current_path();
            fs::current_path(working_directory);
        }
        std::vector<const char*> args;
        const auto argc = keel_argc();
        for (auto i = args_start; i < argc; ++i) args.push_back(keel_argv(i));
        return keel_backend_run(path.c_str(), args.data(), static_cast<int64_t>(args.size()));
    } catch (const std::exception& error) {
        std::cerr << "error: " << error.what() << '\n';
        return 1;
    }
}
