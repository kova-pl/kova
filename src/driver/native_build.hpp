#pragma once

#include "keel/build/step_dag.hpp"

namespace keel::driver {

struct NativeLinkInputs {
    std::vector<std::string> objects;
    std::vector<std::string> libraries;
};

// A dependency passes its library steps; a project passes the selected artifact.
void build_native_inputs(const std::filesystem::path& root, const build::StepDag& dag,
                         const std::vector<build::StepId>& artifacts,
                         const std::filesystem::path& cache, NativeLinkInputs& inputs);

void add_native_library(NativeLinkInputs& inputs, std::string_view name);
std::string native_host_target();

}  // namespace keel::driver
