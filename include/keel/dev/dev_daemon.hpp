#pragma once

#include "keel/dev/redbox_stream.hpp"
#include "keel/view_backend/html_emitter.hpp"

#include <chrono>
#include <compare>
#include <filesystem>
#include <functional>
#include <map>
#include <memory>
#include <optional>
#include <set>
#include <span>
#include <stop_token>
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
    using ResolvedViews = std::map<std::filesystem::path, std::set<std::string, std::less<>>>;
    WorkspaceWatcher(std::filesystem::path workspace, std::vector<DevPackageRoot> packages);
    ~WorkspaceWatcher();
    WorkspaceWatcher(WorkspaceWatcher&&) noexcept;
    WorkspaceWatcher& operator=(WorkspaceWatcher&&) noexcept;

    // Paths are workspace-relative. Identities come from the accepted analysis.
    void set_resolved_views(ResolvedViews views);
    [[nodiscard]] const std::vector<WorkspaceEdit>& scan();
    void accept() noexcept;

private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};

enum class DevRefreshPath { Path0, PathA_LogicHotSwap, PathB_StateMigration };

struct DevRefreshStats {
    // These count calls made by the daemon. The downstream compiler handles
    // Path A and B work outside this API.
    size_t llvm_invocations = 0;
    size_t lld_invocations = 0;
    size_t views_rebuilt = 0;
    size_t view_cache_hits = 0;
};

struct DevCachedView {
    std::string unit_digest;
    std::vector<uint8_t> kview_bytes;
    std::string ssr_html;
    std::string atomic_css;
};

struct DevViewPatch {
    uint64_t view_id;
    // Replacement HTML and CSS for this view. The buffers share cache storage.
    std::shared_ptr<const DevCachedView> output;

    [[nodiscard]] std::span<const uint8_t> kview_bytes() const noexcept { return output->kview_bytes; }
    [[nodiscard]] std::string_view css_patch() const noexcept { return output->atomic_css; }
    [[nodiscard]] std::string_view html_patch() const noexcept { return output->ssr_html; }
};

struct DevHotPatch {
    uint64_t generation = 0;
    DevRefreshPath path = DevRefreshPath::Path0;
    std::vector<DevViewPatch> dirty_views;
    double elapsed_ms = 0;
};

struct DevRefreshResult {
    std::optional<DevRefreshPath> path;
    std::vector<DevCompileTarget> affected_targets;
    std::shared_ptr<const DevHotPatch> patch;
    DevRefreshStats stats;
};

struct DevSsrContext {
    view_backend::SsrCompileOptions options;
    view_backend::SsrDataSource data;
};

struct DevViewInput {
    view_backend::ViewHirUnit unit;
    DevCompileTarget target;
    // Per-view SSR inputs supplied by the lowerer. Changes to their digest
    // invalidate the cached HTML even when the reactive instructions match.
    std::string ssr_data_digest = {};
    std::function<DevSsrContext()> ssr_context = {};
};

struct DevPatchOptions {
    // The typed frontend supplies the affected units for this edit, including
    // users of changed Style presets. Inputs are the exact bytes from the scan.
    // This callback must perform ViewHIR lowering only.
    std::function<std::vector<DevViewInput>(const WorkspaceEdit&)> lower_views;
    // Optional runtime data and metadata used to render reactive SSR fragments.
    // The returned context borrows storage until the current refresh returns.
    // Child views use daemon-managed references to independently cached fragments.
    std::function<DevSsrContext(const view_backend::ViewHirUnit&)> ssr_context;
    DevIsolationController* isolation = nullptr;
};

struct DevWatchOptions {
    std::chrono::milliseconds poll_interval{5};
    // Runs on the watch thread. A downstream compile can call
    // complete_compiled_refresh() here when it has published the new host.
    std::function<void(const DevRefreshResult&)> on_refresh;
    // If supplied, a failed scan is reported and retried on the next poll.
    // Otherwise the exception exits the watch loop.
    std::function<void(std::string_view)> on_error;
};

class DevPatchEngine {
public:
    explicit DevPatchEngine(WorkspaceWatcher watcher, DevPatchOptions options = {});
    ~DevPatchEngine();
    DevPatchEngine(const DevPatchEngine&) = delete;
    DevPatchEngine& operator=(const DevPatchEngine&) = delete;

    // Seed from watched .view_hir.json files and any caller-supplied units.
    void initialize(std::span<const DevViewInput> initial_views = {});

    // Call initialization and refresh methods from one thread.
    // Poll once. Path 0 publishes atomically. A failed refresh can be retried
    // with the same files. Paths A and B return the exact downstream targets.
    [[nodiscard]] DevRefreshResult refresh();

    // Block the calling thread and poll until stopped. Use this as the sole
    // writer while it runs. A stop wakes the polling wait immediately.
    void watch(std::stop_token stop, const DevWatchOptions& options = {});

    // Call after a successful downstream compile/link (and migration for B).
    // Pass the complete running host's ViewHIR set. Accepts the scan that
    // produced the plan, so saves made during compilation remain visible.
    void complete_compiled_refresh(std::span<const DevViewInput> host_views);

    // Readers may retain the immutable buffers across subsequent refreshes.
    [[nodiscard]] std::shared_ptr<const DevCachedView> cached_view(uint64_t view_id) const;
    [[nodiscard]] uint64_t generation() const;

private:
    friend class DevPreviewServer;
    struct Impl;
    std::shared_ptr<Impl> impl_;
};

struct DevPreviewOptions {
    // Defaults to the lowest cached view ID. Set this for a specific entry view.
    std::optional<uint64_t> root_view_id;
    // Resolve this from the toolchain's std directory when running outside the repo.
    std::filesystem::path resume_module = "std/wasm/loader/keel-ui-resume.mjs";
};

class DevPreviewServer {
public:
    explicit DevPreviewServer(DevPatchEngine& engine, DevPreviewOptions options = {});
    ~DevPreviewServer();

    // Listen on 127.0.0.1. Port 0 lets the OS pick an available port.
    uint16_t start(uint16_t port = 0);
    void stop() noexcept;
    [[nodiscard]] uint16_t port() const noexcept;

private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};

} // namespace keel::dev
