#pragma once

#include <compare>
#include <filesystem>
#include <memory>
#include <optional>
#include <string>
#include <vector>

namespace keel::dev {

struct DevCompileTarget {
    std::string package;
    std::string cgu;
    auto operator<=>(const DevCompileTarget&) const = default;
};

struct DevPackageRoot {
    // Relative to the workspace. The deepest matching root owns a file.
    std::filesystem::path root;
    DevCompileTarget target;
};

enum class WorkspaceEditKind { Unchanged, View, ViewHir, Logic, StateLayout };

struct WorkspaceEdit {
    std::filesystem::path path; // Relative to the workspace.
    DevCompileTarget target;
    WorkspaceEditKind kind;
    std::optional<std::string> contents; // Absent when the file was removed.
    std::vector<std::string> dirty_functions; // @view and @pure Style functions.
};

// A single-consumer polling watcher. scan() compares against the last accepted
// snapshot, including deletions. Unchanged mtime and size skip hashing.
// Leave a failed scan unaccepted to retry it.
class WorkspaceWatcher {
public:
    WorkspaceWatcher(std::filesystem::path workspace, std::vector<DevPackageRoot> packages);
    ~WorkspaceWatcher();
    WorkspaceWatcher(WorkspaceWatcher&&) noexcept;
    WorkspaceWatcher& operator=(WorkspaceWatcher&&) noexcept;

    [[nodiscard]] const std::vector<WorkspaceEdit>& scan();
    void accept() noexcept;

private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};

} // namespace keel::dev
