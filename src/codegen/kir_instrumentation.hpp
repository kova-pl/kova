#pragma once

#include "keel/build/obs_manifest.hpp"
#include "keel/codegen/llvm_backend.hpp"

namespace keel::codegen {

void link_observation_object(const char* kir, const char* output, const char* object, const char* libraries,
                             int opt, bool release, bool self_link, bool release_symbols, LinkageMode linkage,
                             bool use_mold, std::vector<CoroFrameEvidence>& frames, KirSourceLocationTable& locations);
int check_observation_lock(std::string_view lock, std::string_view snapshot,
                           const build::ObsManifest& manifest, std::string_view opt);

struct ProbeLinkResult {
    int64_t status = 0;
    std::string failure;
    std::string data;
    std::string build_id;
    unsigned max_hits = 0;
    unsigned fields = 0;
};

ProbeLinkResult link_probe_kir(const std::filesystem::path& root, const std::string& snapshot,
                              std::size_t input_count, const char* input, const char* kir, const char* text,
                              const char* libraries, const std::string& compiler, std::string_view coro_mode,
                              const std::string& executable, const std::string& object);

}  // namespace keel::codegen
