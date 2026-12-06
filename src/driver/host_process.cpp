#include "host_codegen.hpp"
#include "keel/codegen/kir_backend.h"
#include "keel/runtime/rt_keel_abi.h"

#include <filesystem>
#include <iostream>
#include <vector>

namespace keel::driver {

int64_t run_probe_program(const char* executable, int64_t args_start, const char* working_directory) {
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
        const auto argc = keel_os_args_count();
        for (auto i = args_start; i < argc; ++i) args.push_back(keel_os_arg(i));
        return keel_backend_run(path.c_str(), args.data(), static_cast<int64_t>(args.size()));
    } catch (const std::exception& error) {
        std::cerr << "error: " << error.what() << '\n';
        return 1;
    }
}

}  // namespace keel::driver
