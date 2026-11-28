#pragma once

#include "keel/build/manifest.hpp"
#include "keel/build/registry.hpp"

#include <filesystem>

namespace keel::build {

struct FetchOptions {
    bool update = false;
    bool offline = false;
};

struct DependencySource {
    std::filesystem::path root;
    std::string alias;
    std::string package;
    Manifest manifest;
    std::string lock_digest;
};

[[nodiscard]] bool fetch_dependencies(const std::filesystem::path& project, FetchOptions options,
                                      std::string& error);

// The fetch readers extend the v1 manifest and lock codecs with Git selectors and local sources.
[[nodiscard]] bool read_fetch_lock(const std::filesystem::path& path, Lockfile& lock, std::string& error);
[[nodiscard]] bool load_dependency_sources(const std::filesystem::path& project, Manifest& manifest,
                                           std::vector<DependencySource>& sources, std::string& error);

}  // namespace keel::build
