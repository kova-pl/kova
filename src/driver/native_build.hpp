#pragma once

#include "keel/build/manifest.hpp"
#include "keel/build/step_dag.hpp"

#include <functional>
#include <memory>

namespace keel::driver {

struct NativeLinkInputs {
    std::vector<std::string> objects;
    std::vector<std::string> libraries;
};

class NativeBuild {
public:
    using Compile = std::function<void(const build::BuildStep&, const std::filesystem::path&,
                                       const std::filesystem::path&)>;

    NativeBuild(const std::filesystem::path& root, std::filesystem::path cache, build::StepDag dag,
                build::BuildEvalResult evaluation = {}, Compile compile = {});
    ~NativeBuild();

    const build::StepDag dag;
    const build::BuildEvalResult evaluation;

    std::filesystem::path source(build::StepId artifact);
    void prepare(build::StepId artifact, NativeLinkInputs& inputs);
    void run_commands(build::StepId target);
    std::filesystem::path publication_path(build::StepId artifact);
    void complete(build::StepId artifact);
    void finish(build::StepId artifact, const std::filesystem::path& output);

private:
    struct State;
    State& state();
    void execute(build::StepId target, build::StepId skip = build::kInvalidStep);

    std::filesystem::path root_;
    std::filesystem::path cache_;
    Compile compile_;
    std::unique_ptr<State> state_;
};

struct NativeProject {
    build::Manifest manifest;
    std::map<std::string, std::pair<std::filesystem::path, std::filesystem::path>> overlay_sources;
    std::map<std::filesystem::path, build::Manifest> dependency_manifests;
    std::map<std::filesystem::path, std::string> dependency_lock_digests;
    std::map<std::string, std::string> flags;
    std::unique_ptr<NativeBuild> script;
};

int native_artifact_opt_level(const build::BuildStep& artifact);
std::string native_host_target();
bool native_dependency_path(const NativeProject& project, std::string_view path);
NativeLinkInputs resolve_native_inputs(const std::filesystem::path& project_root, const NativeProject& project,
                                       const std::vector<std::string>& loaded_paths, const std::filesystem::path& entry,
                                       std::string_view target, bool testing, const std::filesystem::path& global_cache,
                                       build::StepId selected = build::kInvalidStep);

}  // namespace keel::driver
