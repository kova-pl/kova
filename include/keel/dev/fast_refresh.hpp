#pragma once

#include "keel/dev/redbox_stream.hpp"
#include "keel/view_backend/kview_verifier.hpp"

#include <compare>
#include <map>
#include <mutex>
#include <stop_token>

namespace keel::dev {

struct ArtifactContract {
    uint64_t view_hir_digest = 0;
    uint64_t code_cgu_digest = 0;
    uint64_t state_layout_fingerprint = 0;
    uint64_t callback_sig_digest = 0;
    uint64_t capture_contract_digest = 0;
};

[[nodiscard]] FastRefreshPath classify_refresh_path(const ArtifactContract& old_contract,
                                                    const ArtifactContract& new_contract) noexcept;

class GenerationLibraryPool {
    struct Image;

public:
    using Symbol = void (*)();

    // Keep one lease through each native call, suspended coroutine (including
    // its cleanup), or transfer that reads generation-owned static data.
    // Releasing the last lease closes the native image, even if the pool is gone.
    class Lease {
    public:
        Lease() = default;

        [[nodiscard]] explicit operator bool() const noexcept { return bool(image_); }
        [[nodiscard]] Symbol symbol(const std::string& name) const;
        [[nodiscard]] std::string evacuate_static_string(std::string_view text) const;

    private:
        friend class GenerationLibraryPool;
        explicit Lease(std::shared_ptr<const Image> image) : image_(std::move(image)) {}
        std::shared_ptr<const Image> image_;
    };

    // Load a uniquely named generation artifact. The pool indexes the live
    // images without retaining them. Load and symbol errors throw runtime_error.
    [[nodiscard]] Lease load(uint64_t generation, const std::string& path);
    [[nodiscard]] bool is_leased(uint64_t generation) const;

private:
    mutable std::mutex mutex_;
    std::map<uint64_t, std::weak_ptr<const Image>> images_;
};

struct InstanceKey {
    uint64_t component_id = 0;
    std::optional<std::string> row_key;
    auto operator<=>(const InstanceKey&) const = default;
};

struct SnapshotField {
    InstanceKey instance_key;
    std::string declaring_type;
    std::string field_name;
    uint32_t codec_id = 0;
    bool is_signal = false;
    // Snapshot-local identity. A signal without an ID owns an independent slot.
    std::optional<uint64_t> shared_signal_id;
    // Owned, canonical codec bytes. Signal fields encode the current value.
    std::vector<uint8_t> value_bytes;
};

struct StateSnapshot {
    std::vector<SnapshotField> fields;
};

struct StateSchemaField {
    InstanceKey instance_key;
    std::string declaring_type;
    std::string field_name;
    uint32_t codec_id = 0;
    bool is_signal = false;
    bool required = true;
    std::optional<std::vector<uint8_t>> default_value;
};

struct StateSchema {
    // The target schema is expanded over concrete instances, including row keys.
    std::vector<StateSchemaField> fields;
};

enum class MigrationError : uint8_t {
    None,
    MissingRequiredDefault,
    InvalidSnapshot,
    InvalidSchema,
};

struct StateMigrationResult {
    StateSnapshot snapshot;
    MigrationError error = MigrationError::None;
    std::string diagnostic;

    [[nodiscard]] explicit operator bool() const noexcept { return error == MigrationError::None; }
};

[[nodiscard]] StateMigrationResult migrate_state_snapshot(const StateSnapshot& source,
                                                          const StateSchema& target);

struct DispatchTable {
    GenerationLibraryPool::Lease library;
    std::map<uint64_t, GenerationLibraryPool::Symbol> entries;

    [[nodiscard]] static std::shared_ptr<const DispatchTable> load(
        GenerationLibraryPool& pool, uint64_t generation, const std::string& path,
        const std::map<uint64_t, std::string>& symbols);
};

enum class RefreshViewFormat : uint8_t { Kview, HtmlCss };

struct RefreshView {
    RefreshViewFormat format = RefreshViewFormat::Kview;
    // HtmlCss is the trusted view backend's serialized web payload.
    std::vector<uint8_t> bytes;
};

// In-place reuse requires resident host-owned cleanup. A handle whose cleanup
// executes generation code must carry its own library lease.
using IslandHandle = std::shared_ptr<void>;

struct RefreshGeneration {
    uint64_t generation = 0;
    ArtifactContract contract;
    RefreshView view;
    std::shared_ptr<const view_backend::ViewHostRegistry> view_registry;
    std::shared_ptr<const DispatchTable> dispatch;
    IslandHandle island;
};

struct PathBMigration {
    std::shared_ptr<const view_backend::ViewHostRegistry> view_registry;
    // Export uses the live island read-only and copies strings and containers
    // into owned codec bytes before the source lease can be released.
    std::function<StateSnapshot(const void*, const DispatchTable&)> export_snapshot;
    std::function<StateSchema(const StateSnapshot&)> describe_schema;
    // Import allocates a detached typed island and restores one slot per shared
    // signal ID. Remount creates fresh dependencies and memo caches there.
    // Both hooks keep visible effects dormant and report isolated traps by
    // throwing. The host can observe the remounted island through later frames.
    std::function<IslandHandle(const StateSnapshot&, const DispatchTable&)> import_snapshot;
    std::function<void(const RefreshGeneration&)> remount;
};

struct RefreshRequest {
    uint64_t generation = 0;
    ArtifactContract contract;
    RefreshView view;
    // Called only for Paths A and B. May compile/link or load a prepared image.
    std::function<std::shared_ptr<const DispatchTable>()> build_dispatch;
    std::optional<PathBMigration> migration;
};

enum class RefreshStatus : uint8_t { Published, Busy, StaleGeneration, Rejected };

struct RefreshResult {
    RefreshStatus status;
    FastRefreshPath path;
    MigrationError migration_error = MigrationError::None;
    std::string diagnostic;

    [[nodiscard]] explicit operator bool() const noexcept {
        return status == RefreshStatus::Published;
    }
};

class FastRefreshCoordinator {
    struct Core;
    struct PublishedGeneration;

public:
    // Guard synchronous frame work and mutable island borrows. Before a
    // coroutine suspends, release the frame and retain a separate native lease
    // and the island stop token through its cleanup.
    class Frame {
    public:
        Frame(Frame&&) noexcept = default;
        Frame& operator=(Frame&&) = delete;
        ~Frame();

        [[nodiscard]] const RefreshGeneration& state() const noexcept;
        [[nodiscard]] std::stop_token island_stop_token() const noexcept;

    private:
        friend class FastRefreshCoordinator;
        explicit Frame(std::shared_ptr<Core> core);
        std::shared_ptr<Core> core_;
    };

    // The controller must outlive this coordinator. Serialize any external
    // controller calls with refresh() and rollback_active_trap() on the dev host.
    FastRefreshCoordinator(DevIsolationController& isolation, RefreshGeneration initial,
                           bool sandbox_mode = false);
    FastRefreshCoordinator(const FastRefreshCoordinator&) = delete;
    FastRefreshCoordinator& operator=(const FastRefreshCoordinator&) = delete;

    [[nodiscard]] std::optional<Frame> begin_frame() const;
    [[nodiscard]] uint64_t active_generation() const;

    // owner_id is the host's routing key. The generation fence applies to
    // every owner. Use begin_async_completion to guard concurrent delivery.
    [[nodiscard]] bool accept_async_completion(uint64_t generation, uint64_t owner_id) const;
    [[nodiscard]] std::optional<Frame> begin_async_completion(uint64_t generation,
                                                              uint64_t owner_id) const;

    // The renderer reads the entire published tuple through a Frame. Native
    // cursor/scroll state remains in the resident host across publications.
    [[nodiscard]] RefreshResult refresh(RefreshRequest request);

    // Report a trap after releasing its frame. Returns false if the host is
    // busy, the failing generation is no longer active, or there is no checkpoint.
    [[nodiscard]] bool rollback_active_trap(uint64_t failing_generation, const TrapRecord& trap,
                                            const KviewSourceMap* source_map = nullptr);

private:
    [[nodiscard]] std::optional<Frame> acquire_frame(std::optional<uint64_t> generation) const;

    DevIsolationController& isolation_;
    std::shared_ptr<Core> core_;
    bool sandbox_mode_;
};

} // namespace keel::dev
