#pragma once

#include "keel/build/global_cache.hpp"

#include <memory>

namespace keel::build {

class VirtualWorkspaceTree {
public:
    explicit VirtualWorkspaceTree(const CacheZones& zones);
    ~VirtualWorkspaceTree();

    // Returns a digest from the sealed base only when the working file matches
    // a settled Git index entry. Other files use the persistent stat index.
    [[nodiscard]] std::optional<std::string> hash_file(const std::filesystem::path& file,
                                                       std::string& error);
    [[nodiscard]] bool is_tombstoned(const std::filesystem::path& file) const;
    [[nodiscard]] WorkspaceHashIndex& index();
    [[nodiscard]] uint64_t base_hits() const;
    [[nodiscard]] uint64_t stat_count() const;

private:
    struct State;
    std::unique_ptr<State> state_;
};

[[nodiscard]] std::string make_base_tree_manifest(const CacheZones& zones);
[[nodiscard]] std::string workspace_git_branch(const std::filesystem::path& workspace);

} // namespace keel::build
