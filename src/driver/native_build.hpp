#pragma once

#include "keel/build/manifest.hpp"
#include "keel/build/step_dag.hpp"

namespace keel::driver {

struct NativeProject {
    build::Manifest manifest;
    std::map<std::string, std::pair<std::filesystem::path, std::filesystem::path>> overlay_sources;
    std::map<std::filesystem::path, build::Manifest> dependency_manifests;
    std::map<std::string, std::string> flags;
};

struct NativeLinkInputs {
    std::vector<std::string> objects;
    std::vector<std::string> libraries;
};

std::string native_host_target();
bool native_dependency_path(const NativeProject& project, std::string_view path);
NativeLinkInputs resolve_native_inputs(const std::filesystem::path& project_root, const NativeProject& project,
                                       const std::vector<std::string>& loaded_paths, const std::filesystem::path& entry,
                                       std::string_view target, bool testing, const std::filesystem::path& global_cache,
                                       build::StepId selected = build::kInvalidStep);
void run_build_commands(const std::filesystem::path& root, const build::StepDag& dag, build::StepId target);

}  // namespace keel::driver
