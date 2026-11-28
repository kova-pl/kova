#include "native_build.hpp"

#include "keel/build/options.hpp"
#include "keel/build/registry.hpp"
#include "keel/codegen/kir_backend.h"
#include "keel/runtime/rt_os_crypto.h"

#include <algorithm>
#include <fstream>
#include <iostream>
#include <map>
#include <random>
#include <set>

namespace keel::driver {
namespace {

namespace fs = std::filesystem;

class NativeScratch {
public:
    explicit NativeScratch(const fs::path& cache) {
        fs::create_directories(cache);
        std::random_device random;
        for (int attempt = 0; attempt < 16; ++attempt) {
            path = cache / ("tmp-" + std::to_string(random()));
            if (fs::create_directory(path)) return;
        }
        throw std::runtime_error("cannot create native build scratch directory");
    }
    ~NativeScratch() { std::error_code error; fs::remove_all(path, error); }
    NativeScratch(const NativeScratch&) = delete;
    NativeScratch& operator=(const NativeScratch&) = delete;
    fs::path path;
};

std::string run_tool(const std::vector<std::string>& args, const fs::path& root,
                     bool show_stdout = false) {
    if (args.empty() || args.size() > 512) throw std::runtime_error("invalid native tool argv");
    std::vector<const char*> argv;
    for (const auto& arg : args) {
        if (arg.find('\0') != std::string::npos) throw std::runtime_error("NUL in native tool argv");
        argv.push_back(arg.c_str());
    }
    argv.push_back(nullptr);
    struct Output {
        keel_process_output_t value{};
        ~Output() { keel_process_output_destroy(&value); }
    } output;
    constexpr uint64_t timeout = 120'000'000'000;
    const auto directory = root.u8string();
    const auto status = keel_process_run_at(argv.data(), reinterpret_cast<const char*>(directory.c_str()),
                                            1024 * 1024, timeout, nullptr, &output.value);
    const auto& result = output.value;
    if (result.stderr_bytes.len)
        std::cerr.write(reinterpret_cast<const char*>(result.stderr_bytes.data), result.stderr_bytes.len);
    if (status != 0) throw std::runtime_error("cannot execute " + args.front());
    if (result.exit_code != 0 || result.signal_num != 0 || result.timed_out) {
        throw std::runtime_error(args.front() + (result.timed_out ? " timed out" :
            " failed (exit " + std::to_string(result.exit_code) + ")"));
    }
    if (!result.stdout_bytes.len) return {};
    std::string bytes(reinterpret_cast<const char*>(result.stdout_bytes.data), result.stdout_bytes.len);
    if (show_stdout) std::cout << bytes;
    return bytes;
}

void append_unique(std::vector<std::string>& to, std::string value) {
    if (std::ranges::find(to, value) == to.end()) to.push_back(std::move(value));
}

fs::path input_path(const fs::path& root, const fs::path& generated, const build::LazyPath& path) {
    return (path.is_generated ? generated : root) / path.rel_path;
}

std::vector<fs::path> runtime_includes() {
    std::vector<fs::path> paths;
    for (const auto* root : {keel_backend_installed_root(), keel_backend_source_root()}) {
        if (!root || !*root) continue;
        const auto path = fs::path(root) / "include";
        if (fs::is_regular_file(path / "keel/runtime/rt_types.h")) {
            paths.push_back(path);
            break;
        }
    }
    return paths;
}

void generate_inputs(const fs::path& root, const fs::path& generated, const build::StepDag& dag,
                     build::StepId artifact, std::set<build::StepId>& completed) {
    for (const auto id : dag.prune_and_schedule(artifact)) {
        const auto& node = dag.steps()[id];
        if (!completed.insert(id).second) continue;
        if (node.kind == build::StepKind::WriteFiles) {
            for (const auto& [path, bytes] : node.generated_files) {
                const auto output = generated / path;
                fs::create_directories(output.parent_path());
                std::ofstream file(output, std::ios::binary);
                file.write(bytes.data(), static_cast<std::streamsize>(bytes.size()));
                file.close();
                if (!file) throw std::runtime_error("cannot write " + output.string());
            }
        } else if (node.kind == build::StepKind::SystemCommand) {
            auto args = node.args;
            for (const auto& output : node.outputs) fs::create_directories((generated / output).parent_path());
            for (auto& arg : args) {
                if (std::ranges::find(node.outputs, arg) != node.outputs.end()) {
                    arg = (generated / arg).string();
                } else if (const auto input = std::ranges::find(node.inputs, arg, &build::LazyPath::rel_path);
                           input != node.inputs.end()) {
                    arg = input_path(root, generated, *input).string();
                }
            }
            (void)run_tool(args, root, true);
            for (const auto& output : node.outputs) {
                if (!fs::is_regular_file(generated / output))
                    throw std::runtime_error(node.name + " did not produce " + output);
            }
        }
    }
}

fs::path compile_native(const fs::path& source, const std::vector<std::string>& flags,
                        const std::vector<fs::path>& includes, const fs::path& root,
                        const fs::path& cache, const fs::path& staging,
                        std::map<std::string, std::string>& versions, NativeLinkInputs& inputs) {
    const auto ext = source.extension();
    const bool cxx = ext == ".cpp" || ext == ".cc" || ext == ".mm";
    const bool objc = ext == ".m" || ext == ".mm";
    const std::string tool = cxx ? "clang++" : "clang";
    auto [version, inserted] = versions.try_emplace(tool);
    if (inserted) version->second = run_tool({tool, "--version"}, root);

    std::vector<std::string> args{tool};
#ifdef _WIN32
    args.emplace_back("-fms-runtime-lib=dll");
#else
    args.emplace_back("-fPIC");
#endif
#ifdef __APPLE__
    args.emplace_back("-mmacosx-version-min=" KEEL_MACOS_PROGRAM_MIN_VERSION);
    if (objc) add_native_library(inputs, "objc");
    if (cxx) add_native_library(inputs, "c++");
#elif !defined(_WIN32)
    if (cxx) {
        auto library = run_tool({tool, "-print-file-name=libstdc++.so"}, root);
        if (const auto last = library.find_last_not_of("\r\n"); last != std::string::npos) library.resize(last + 1);
        if (fs::path(library).is_absolute()) append_unique(inputs.libraries, std::move(library));
        else add_native_library(inputs, "stdc++");
    }
    (void)objc;
#else
    (void)objc;
    (void)inputs;
#endif
    for (const auto& path : includes) args.push_back("-I" + path.string());
    args.insert(args.end(), flags.begin(), flags.end());

    // Cache against the actual preprocessor output so changes to included
    // headers, macros, sysroots and include resolution all invalidate the object.
    const auto expanded = staging / "preprocessed";
    auto preprocess = args;
    preprocess.insert(preprocess.end(), {"-E", source.string(), "-o", expanded.string()});
    (void)run_tool(preprocess, root);
    std::ifstream file(expanded, std::ios::binary);
    if (!file) throw std::runtime_error("clang did not preprocess " + source.string());
    std::string material = "keel.native.v1\n" + version->second;
    for (const auto& arg : args) material += std::to_string(arg.size()) + ":" + arg;
    material += '\n';
    material.append(std::istreambuf_iterator<char>(file), {});
    if (file.bad()) throw std::runtime_error("cannot read preprocessed " + source.string());
    file.close();
    const auto object = cache / (build::blake3_hex(material) + ".o");
    if (fs::is_regular_file(object)) return object;

    const auto temporary = staging / "native.o";
    const auto language = objc ? (cxx ? "objective-c++-cpp-output" : "objective-c-cpp-output") :
                                 (cxx ? "c++-cpp-output" : "cpp-output");
    args.insert(args.end(), {"-Qunused-arguments", "-x", language, "-c", expanded.string(), "-o", temporary.string()});
    (void)run_tool(args, root);
    std::error_code error;
    fs::rename(temporary, object, error);
    if (error && !fs::is_regular_file(object)) throw fs::filesystem_error("publish native object", object, error);
    return object;
}

}  // namespace

std::string native_host_target() {
    const auto arch = std::string(keel_host_arch());
    const std::string_view os = keel_host_os();
    return arch + (os == "macos" ? "-macos-none" : os == "windows" ? "-windows-msvc" : "-linux-gnu");
}

void add_native_library(NativeLinkInputs& inputs, std::string_view name) {
    if (!build::valid_system_library(name)) throw std::runtime_error("invalid native library " + std::string(name));
    if (name.starts_with("framework:") || name.ends_with(".framework")) {
#ifdef __APPLE__
        name = name.starts_with("framework:") ? name.substr(10) : name.substr(0, name.size() - 10);
        for (size_t i = 1; i < inputs.libraries.size(); ++i) {
            if (inputs.libraries[i - 1] == "-framework" && inputs.libraries[i] == name) return;
        }
        inputs.libraries.insert(inputs.libraries.end(), {"-framework", std::string(name)});
        return;
#else
        throw std::runtime_error("Apple framework requires a macOS target: " + std::string(name));
#endif
    }
#ifdef _WIN32
    append_unique(inputs.libraries, std::string(name) + (name.ends_with(".lib") ? "" : ".lib"));
#else
    append_unique(inputs.libraries, "-l" + std::string(name));
#endif
}

void build_native_inputs(const fs::path& root, const build::StepDag& dag,
                         const std::vector<build::StepId>& artifacts, const fs::path& cache,
                         NativeLinkInputs& inputs) {
    std::optional<NativeScratch> scratch;
    std::set<build::StepId> completed;
    std::map<std::string, std::string> versions;
    const auto includes = runtime_includes();
    for (const auto id : artifacts) {
        const auto& artifact = dag.steps().at(id);
        const auto order = dag.prune_and_schedule(id);
        if (artifact.native_sources.empty() && std::ranges::none_of(order, [&](auto dep) {
                const auto kind = dag.steps()[dep].kind;
                return kind == build::StepKind::SystemCommand;
            })) {
            for (const auto& name : artifact.system_libraries) add_native_library(inputs, name);
            continue;
        }
        if (!scratch) scratch.emplace(cache);
        generate_inputs(root, scratch->path, dag, id, completed);
        auto headers = includes;
        for (const auto& path : artifact.include_paths) headers.push_back(input_path(root, scratch->path, path));
        for (const auto& source : artifact.native_sources) {
            const auto path = input_path(root, scratch->path, source.path);
            append_unique(inputs.objects, compile_native(path, source.flags, headers, root, cache,
                                                        scratch->path, versions, inputs).string());
        }
        for (const auto& name : artifact.system_libraries) add_native_library(inputs, name);
    }
}

}  // namespace keel::driver
