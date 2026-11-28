#include "native_build.hpp"

#include "keel/build/options.hpp"
#include "keel/build/global_cache.hpp"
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

void add_native_library(NativeLinkInputs& inputs, std::string_view name);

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

std::string read_file(const fs::path& path) {
    std::ifstream file(path, std::ios::binary);
    if (!file) throw std::runtime_error("cannot open " + path.string());
    std::string bytes(std::istreambuf_iterator<char>(file), {});
    if (file.bad()) throw std::runtime_error("cannot read " + path.string());
    return bytes;
}

void append_key(std::string& material, std::string_view value) {
    material += std::to_string(value.size()) + ":";
    material += value;
}

// Stable compiler input paths let identical codegen output reuse native
// objects. Keep the original scratch tree alive in case it was referenced
// by an absolute path embedded in a generated file.
fs::path cache_generated_inputs(const fs::path& root, const fs::path& cache, const fs::path& scratch) {
    const auto generated = scratch / "generated";
    if (!fs::is_directory(generated)) return generated;
    std::map<fs::path, std::string> contents;
    for (const auto& entry : fs::recursive_directory_iterator(generated)) {
        const auto type = entry.symlink_status().type();
        if (type != fs::file_type::regular && type != fs::file_type::directory)
            throw std::runtime_error("invalid generated input " + entry.path().string());
        contents.emplace(entry.path().lexically_relative(generated),
                         type == fs::file_type::regular ? build::blake3_hex(read_file(entry.path())) : "");
    }
    std::string material = "keel.native.generated.v1";
    append_key(material, root.generic_string());
    for (const auto& [path, hash] : contents) {
        append_key(material, path.generic_string());
        append_key(material, hash);
    }
    const auto destination = cache / "generated" / build::blake3_hex(material);
    if (fs::is_directory(destination)) return destination;
    fs::create_directories(destination.parent_path());
    const auto staging = scratch / "publish";
    fs::copy(generated, staging, fs::copy_options::recursive);
    std::error_code error;
    fs::rename(staging, destination, error);
    if (error && !fs::is_directory(destination))
        throw fs::filesystem_error("publish generated native inputs", destination, error);
    return destination;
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

void run_system_command(const fs::path& root, const fs::path& generated, const build::BuildStep& node) {
    auto args = node.args;
    for (const auto& output : node.outputs) fs::create_directories((generated / output).parent_path());
    for (auto& arg : args) {
        if (std::ranges::find(node.outputs, arg) != node.outputs.end()) {
            arg = (generated / arg).string();
        } else if (const auto input = std::ranges::find(node.inputs, arg, &build::LazyPath::rel_path);
                   input != node.inputs.end()) {
            const auto path = input_path(root, generated, *input);
            if (input->is_generated && !fs::exists(path))
                throw std::runtime_error(node.name + " requires an unmaterialized input " + input->rel_path);
            arg = path.string();
        }
    }
    (void)run_tool(args, root, true);
    for (const auto& output : node.outputs) {
        if (!fs::is_regular_file(generated / output))
            throw std::runtime_error(node.name + " did not produce " + output);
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
    if (cxx && inserted) {
        for (const auto* name : {"stdc++", "gcc_s"}) {
            auto library = run_tool({tool, "-print-file-name=lib" + std::string(name) + ".so"}, root);
            if (const auto last = library.find_last_not_of("\r\n"); last != std::string::npos) library.resize(last + 1);
            if (fs::path(library).is_absolute()) append_unique(inputs.libraries, std::move(library));
            else add_native_library(inputs, name);
        }
        add_native_library(inputs, "m");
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
    std::string material = "keel.native.v2";
    append_key(material, version->second);
    append_key(material, source.generic_string());
    for (const auto& arg : args) append_key(material, arg);
    material += '\n';
    material += read_file(expanded);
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

fs::path extension_package_root(const fs::path& source) {
    for (auto dir = source.parent_path(); dir != dir.parent_path(); dir = dir.parent_path()) {
        if (dir.parent_path().filename() == "x" &&
            (fs::is_regular_file(dir / "keel.mod") || fs::is_regular_file(dir / "build.keel") ||
             fs::is_directory(dir / "native"))) return dir;
    }
    return {};
}

build::StepId select_artifact(const build::StepDag& dag, const build::BuildEvalResult& evaluation,
                             const fs::path& root, const std::set<fs::path>& sources,
                             bool dependency, bool testing) {
    const auto matches = [&](const build::BuildStep& node) {
        return !node.inputs.empty() &&
            sources.contains(fs::weakly_canonical(root / node.inputs.front().rel_path));
    };
    if (!testing && evaluation.entry_step != build::kInvalidStep &&
        matches(dag.steps()[evaluation.entry_step])) return evaluation.entry_step;
    for (const auto& node : dag.steps()) {
        const bool eligible = testing ? node.kind == build::StepKind::CompileTest :
            node.kind == build::StepKind::CompileLib || node.kind == build::StepKind::CompileExe ||
            node.kind == build::StepKind::CompileBench;
        if (eligible && matches(node)) return node.id;
    }
    if (dependency && evaluation.entry_step != build::kInvalidStep &&
        dag.steps()[evaluation.entry_step].kind == build::StepKind::CompileLib) return evaluation.entry_step;
    return build::kInvalidStep;
}

bool is_native_target(const std::string& triple) {
    build::TargetTriple target;
    build::TargetTriple host;
    return build::TargetTriple::parse(triple, target) && build::TargetTriple::parse(native_host_target(), host) &&
        target.os == host.os && target.arch == host.arch && target.abi == host.abi;
}

void build_package(const fs::path& root, const build::Manifest& manifest, const std::set<fs::path>& sources,
                   const build::BuildEvalDomain& domain, const fs::path& cache, bool dependency,
                   bool testing, NativeLinkInputs& inputs) {
    build::StepDag dag;
    build::BuildEvalResult evaluation;
    auto id = build::kInvalidStep;
    if (fs::is_regular_file(root / "build.keel")) {
        build::BuildOptions options;
        std::string error;
        if (!domain.evaluate(read_file(root / "build.keel"), manifest, dag, options, evaluation, error))
            throw std::runtime_error((root / "build.keel").string() + ": " + error);
        id = select_artifact(dag, evaluation, root, sources, dependency, testing);
    } else {
        std::vector<fs::path> paths;
        if (fs::is_directory(root / "native")) {
            for (const auto& file : fs::directory_iterator(root / "native")) {
                if (file.is_regular_file() && file.path().extension() == ".c")
                    paths.push_back(file.path().lexically_relative(root));
            }
        }
        if (!paths.empty()) {
            build::BuildStep step;
            step.target = domain.target_triple;
            id = dag.add_step(std::move(step));
            std::ranges::sort(paths);
            for (const auto& path : paths)
                dag.add_native_source(id, {build::kInvalidStep, path.generic_string(), false}, {});
        }
    }
    if (id != build::kInvalidStep) NativeBuild(root, cache, std::move(dag)).prepare(id, inputs);
    if (!manifest.links_native.empty()) add_native_library(inputs, manifest.links_native);
}

}  // namespace

struct NativeBuild::State {
    explicit State(const fs::path& cache) : scratch(cache), generated(scratch.path / "generated") {}

    NativeScratch scratch;
    fs::path generated;
    std::set<build::StepId> completed;
};

NativeBuild::NativeBuild(const fs::path& root, fs::path cache, build::StepDag graph, build::BuildEvalResult result,
                         Compile compile)
    : dag(std::move(graph)), evaluation(std::move(result)), root_(fs::absolute(root).lexically_normal()),
      cache_(cache.empty() ? build::resolve_cache_zones(root_).local_cache / "native" : fs::absolute(cache)), compile_(std::move(compile)) {}

NativeBuild::~NativeBuild() = default;

NativeBuild::State& NativeBuild::state() {
    if (!state_) state_ = std::make_unique<State>(cache_);
    return *state_;
}

void NativeBuild::execute(build::StepId target, build::StepId skip) {
    for (const auto id : dag.prune_and_schedule(target)) {
        const auto& node = dag.steps()[id];
        if (id == skip || (state_ && state_->completed.contains(id))) continue;
        using enum build::StepKind;
        switch (node.kind) {
        case WriteFiles:
            for (const auto& [path, bytes] : node.generated_files) {
                const auto output = state().generated / path;
                fs::create_directories(output.parent_path());
                std::ofstream file(output, std::ios::binary);
                file.write(bytes.data(), static_cast<std::streamsize>(bytes.size()));
                file.close();
                if (!file) throw std::runtime_error("cannot write " + output.string());
            }
            break;
        case SystemCommand:
            run_system_command(root_, state().generated, node);
            break;
        case Install: {
            const auto input = input_path(root_, state().generated, node.inputs.front());
            const auto output = root_ / node.output_path;
            fs::create_directories(output.parent_path());
            fs::copy_file(input, output, fs::copy_options::overwrite_existing);
            break;
        }
        case CompileExe:
        case CompileLib:
        case CompileTest:
        case CompileBench: {
            if (!compile_ || !is_native_target(node.target))
                throw std::runtime_error("cannot materialize build prerequisite " + node.name + " for " + node.target);
            const auto output = state().generated / node.output_path;
            fs::create_directories(output.parent_path());
            compile_(node, source(id), output);
            if (!fs::is_regular_file(output)) throw std::runtime_error(node.name + " did not produce " + node.output_path);
            break;
        }
        default:
            continue;
        }
        if (state_) state_->completed.insert(id);
    }
}

fs::path NativeBuild::source(build::StepId id) {
    const auto& source = dag.steps().at(id).inputs.front();
    if (!source.is_generated) return root_ / source.rel_path;
    execute(source.producer);
    const auto path = input_path(root_, state().generated, source);
    if (!fs::is_regular_file(path)) throw std::runtime_error("could not materialize build root " + source.rel_path);
    return path;
}

void NativeBuild::prepare(build::StepId id, NativeLinkInputs& inputs) {
    const auto& artifact = dag.steps().at(id);
    for (const auto& name : artifact.system_libraries) add_native_library(inputs, name);
    execute(id, id);
    if (artifact.native_sources.empty()) return;
    if (!is_native_target(artifact.target))
        throw std::runtime_error("native sources require the host target, got " + artifact.target);

    auto& build = state();
    const auto generated = cache_generated_inputs(root_, cache_, build.scratch.path);
    std::map<std::string, std::string> versions;
    auto headers = runtime_includes();
    for (const auto& path : artifact.include_paths) headers.push_back(input_path(root_, generated, path));
    for (const auto& source : artifact.native_sources) {
        const auto path = input_path(root_, generated, source.path);
        append_unique(inputs.objects, compile_native(path, source.flags, headers, root_, cache_,
                                                    build.scratch.path, versions, inputs).string());
    }
}

void NativeBuild::run_commands(build::StepId target) {
    execute(target);
}

void NativeBuild::finish(build::StepId id, const fs::path& output) {
    const auto target = evaluation.default_target;
    if (target == build::kInvalidStep || target == id) return;
    const auto order = dag.prune_and_schedule(target);
    if (std::ranges::any_of(order, [&](auto consumer) {
            return std::ranges::any_of(dag.steps()[consumer].inputs, [&](const auto& path) { return path.producer == id; });
        })) {
        const auto emitted = state().generated / dag.steps()[id].output_path;
        fs::create_directories(emitted.parent_path());
        fs::copy_file(output, emitted);
    }
    execute(target, id);
}

int native_artifact_opt_level(const build::BuildStep& artifact) {
    if (artifact.optimize == "release_small") return 4;
    if (artifact.optimize == "release_fast" || artifact.optimize == "release_safe") return 3;
    return 0;
}

std::string native_host_target() {
    const auto arch = std::string(keel_host_arch());
    const std::string_view os = keel_host_os();
    return arch + (os == "macos" ? "-macos-none" : os == "windows" ? "-windows-msvc" : "-linux-gnu");
}

bool native_dependency_path(const NativeProject& project, std::string_view path) {
    return project.overlay_sources.contains(fs::path(path).make_preferred().string()) ||
           !extension_package_root(fs::path(path)).empty();
}

NativeLinkInputs resolve_native_inputs(const fs::path& project_root, const NativeProject& project,
                                       const std::vector<std::string>& loaded_paths, const fs::path& entry,
                                       std::string_view target, bool testing, const fs::path& global_cache,
                                       build::StepId selected) {
    const auto host = native_host_target();
    const std::string triple = target.empty() ? host : std::string(target);
    const auto cache = project_root.empty() ? fs::absolute(global_cache) / "native"
                                            : build::resolve_cache_zones(project_root).local_cache / "native";
    std::map<fs::path, std::set<fs::path>> dependency_sources;
    for (const auto& path : loaded_paths) {
        const auto overlay = project.overlay_sources.find(fs::path(path).make_preferred().string());
        if (overlay != project.overlay_sources.end()) {
            const auto& [root, source] = overlay->second;
            dependency_sources[root].insert(source);
        } else if (const auto root = extension_package_root(path); !root.empty() && root != project_root) {
            dependency_sources[root].insert(path);
        }
    }
    std::map<fs::path, build::Manifest> dependencies;
    std::vector<build::Manifest> closure{project.manifest};
    for (const auto& [root, sources] : dependency_sources) {
        build::Manifest manifest;
        manifest.name = root.filename().string();
        std::string error;
        if (const auto found = project.dependency_manifests.find(root); found != project.dependency_manifests.end())
            manifest = found->second;
        else if (fs::is_regular_file(root / "keel.mod") &&
            !build::parse_keel_mod(read_file(root / "keel.mod"), manifest, error))
            throw std::runtime_error(root.string() + ": " + error);
        closure.push_back(manifest);
        dependencies.emplace(root, std::move(manifest));
    }
    std::string error;
    if (!build::validate_links_native_unique(closure, error)) throw std::runtime_error(error);
    NativeLinkInputs inputs;
    if (selected != build::kInvalidStep && project.script) {
        auto& script = *project.script;
        script.prepare(selected, inputs);
        if (!project.manifest.links_native.empty()) add_native_library(inputs, project.manifest.links_native);
    } else if (!project_root.empty()) {
        build_package(project_root, project.manifest, {fs::weakly_canonical(entry)},
                      {triple, host, project.flags}, cache, false, testing, inputs);
    }
    for (const auto& [root, manifest] : dependencies) {
        build_package(root, manifest, dependency_sources.at(root), {triple, host, {}}, cache, true, false, inputs);
    }
    return inputs;
}

}  // namespace keel::driver

extern "C" int64_t keel_host_copy_build_inputs(const char* from, const char* to, const char* scratch) {
    namespace fs = std::filesystem;
    try {
        const auto utf8_path = [](std::string_view text) {
            return fs::path(std::u8string(text.begin(), text.end()));
        };
        const auto root = utf8_path(from);
        const auto destination = utf8_path(to);
        const auto scratch_root = fs::canonical(utf8_path(scratch));
        const fs::recursive_directory_iterator end;
        for (auto entry = fs::recursive_directory_iterator(root); entry != end; ++entry) {
            const auto& path = entry->path();
            const auto name = path.filename();
            if (path == scratch_root || name == ".git" || name == ".kovar-cache" ||
                name == ".keel-cache" || name == ".kovar-bridge.lock") {
                entry.disable_recursion_pending();
                continue;
            }
            const auto output = destination / path.lexically_relative(root);
            const auto status = entry->symlink_status();
            const auto existing = fs::symlink_status(output);
            if (fs::exists(existing)) {
                if (!fs::is_directory(existing)) entry.disable_recursion_pending();
            } else if (fs::is_directory(status)) {
                fs::create_directory(output);
            } else if (fs::is_regular_file(status)) {
                fs::copy_file(path, output);
#ifdef _WIN32
                fs::permissions(output, fs::perms::owner_write, fs::perm_options::add);
#endif
            } else if (fs::is_symlink(status)) {
                fs::copy_symlink(path, output);
            }
        }
        return 0;
    } catch (const std::exception&) {
        return -1;
    }
}
