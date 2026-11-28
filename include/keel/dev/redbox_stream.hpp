#pragma once

#include "keel/obs/agent_stream.hpp"
#include "keel/view_backend/kview_wire.hpp"

#include <cstdint>
#include <optional>
#include <span>
#include <string>
#include <string_view>
#include <vector>

namespace keel::dev {

using keel::obs::AgentStreamSink;
using keel::obs::JsonValue;
using keel::obs::json_escape;
using keel::obs::json_quote;

enum class TrapKind : uint8_t {
    BoundsCheck,
    DivZero,
    IntOverflow,
    Panic,
    ViewBudget,
    Runtime,
};

[[nodiscard]] std::string_view to_string(TrapKind kind) noexcept;
[[nodiscard]] std::string_view trap_code(TrapKind kind) noexcept;

struct TriggerEvent {
    std::string name;
    uint64_t event_id = 0;
    uint64_t sequence = 0;
    bool operator==(const TriggerEvent&) const = default;
};

struct SourceLocation {
    std::string file;
    uint32_t line = 0;
    uint32_t col = 0;
    bool operator==(const SourceLocation&) const = default;
};

enum class SourceOrigin : uint8_t {
    KviewSmap,
    NativeDwarf,
    Unresolved,
};

[[nodiscard]] std::string_view to_string(SourceOrigin origin) noexcept;

struct TrapRecord {
    TrapKind trap_kind = TrapKind::Runtime;
    // PC relative to the start of the .kview PROG section.
    std::optional<uint32_t> kview_pc;
    SourceLocation native_location;
    std::string message;
    std::vector<std::string> component_stack;
    std::vector<TriggerEvent> trigger_events;
};

struct KviewSourceMapEntry {
    uint32_t pc = 0;
    SourceLocation location;
    bool operator==(const KviewSourceMapEntry&) const = default;
};

// A decoded SMAP section with its STRP file strings already resolved. Entries
// are ordered by the instruction-start PC within the PROG section.
class KviewSourceMap {
public:
    [[nodiscard]] const std::vector<KviewSourceMapEntry>& entries() const noexcept {
        return entries_;
    }

    [[nodiscard]] const KviewSourceMapEntry* find(uint32_t pc) const noexcept;

private:
    friend std::optional<KviewSourceMap> decode_kview_source_map(std::span<const uint8_t>);
    std::vector<KviewSourceMapEntry> entries_;
};

// Returns nullopt when the module has no SMAP section. Throws
// std::runtime_error when an SMAP-bearing module is malformed.
[[nodiscard]] std::optional<KviewSourceMap> decode_kview_source_map(
    std::span<const uint8_t> kview_bytes);

struct ResolvedTrapSource {
    SourceLocation location;
    SourceOrigin origin = SourceOrigin::Unresolved;
    std::optional<uint32_t> kview_pc;
};

// Prefers an exact SMAP hit for trap.kview_pc. Native DWARF file/line/col is
// used when the kview PC is absent or has no SMAP entry.
[[nodiscard]] ResolvedTrapSource resolve_view_trap(
    const TrapRecord& trap, const KviewSourceMap* source_map = nullptr);

struct RedboxOverlayModel {
    std::string title;
    TrapKind trap_kind = TrapKind::Runtime;
    std::string code;
    std::string message;
    SourceLocation source;
    SourceOrigin source_origin = SourceOrigin::Unresolved;
    std::optional<uint32_t> kview_pc;
    std::vector<std::string> component_stack;
    std::vector<TriggerEvent> trigger_events;
    uint64_t rollback_generation = 0;
};

using RedboxDiagnostic = RedboxOverlayModel;

enum class DevHostState : uint8_t {
    Active,
    RedboxIsolated,
};

enum class FastRefreshPath : uint8_t {
    Path0,
    PathA,
    PathB,
};

[[nodiscard]] std::string_view to_string(FastRefreshPath path) noexcept;

// Host-side self-healing boundary for isolated business traps. It never
// invalidates the host window: an isolated trap rolls the presented generation
// back to last_good_generation while keeping the Redbox model available for
// the overlay. Publishing a repaired generation clears the Redbox.
class DevIsolationController {
public:
    DevIsolationController(uint64_t generation, AgentStreamSink& sink);
    DevIsolationController(uint64_t active_generation, uint64_t last_good_generation,
                           AgentStreamSink& sink);

    void on_isolated_trap(const TrapRecord& trap,
                          const KviewSourceMap* source_map = nullptr);
    void on_isolated_trap(uint64_t failing_generation, uint64_t rollback_generation,
                          const TrapRecord& trap, const KviewSourceMap* source_map = nullptr);
    void on_generation_published(uint64_t generation, FastRefreshPath path,
                                 uint32_t latency_ms);
    void on_refresh_rejected(uint64_t attempted_generation, FastRefreshPath path,
                             std::string_view reason);
    void on_migration_failed(uint64_t attempted_generation, std::string_view reason);

    [[nodiscard]] uint64_t active_generation() const noexcept { return active_generation_; }
    [[nodiscard]] uint64_t last_good_generation() const noexcept {
        return last_good_generation_;
    }
    [[nodiscard]] DevHostState state() const noexcept { return state_; }
    [[nodiscard]] const std::optional<RedboxDiagnostic>& active_redbox() const noexcept {
        return active_redbox_;
    }
    [[nodiscard]] const std::optional<std::string>& redbox_warning() const noexcept {
        return redbox_warning_;
    }

private:
    AgentStreamSink* sink_;
    uint64_t active_generation_ = 0;
    uint64_t last_good_generation_ = 0;
    DevHostState state_ = DevHostState::Active;
    std::optional<RedboxDiagnostic> active_redbox_;
    std::optional<std::string> redbox_warning_;
};

} // namespace keel::dev
