#pragma once

#include "keel/ui/layout_pipeline.hpp"

#include <functional>
#include <iosfwd>
#include <memory>
#include <optional>

namespace keel::ui {

using view_backend::Literal;
using view_backend::PropertyId;
using view_backend::ViewHirUnit;

class SimWindow;
using SignalId = uint32_t;

enum class EventKind : uint8_t { Click, Input, Scroll };

struct SimEvent {
    EventKind kind;
    NodeId node_id;
    std::string_view text;
    float dx = 0, dy = 0;
};

using EventHandler = std::function<void(SimWindow&, const SimEvent&)>;

struct Accessibility {
    Role role = Role::None;
    std::string name;
};

struct HirLocation {
    uint64_t view_id;
    uint32_t template_id, structural_slot_id;
    std::span<const uint64_t> item_keys;
};

// Wave 1 HIR carries import identities, opaque event IDs and Each counts.
// These bindings supply host values, event routing, and stable item identities.
struct HirHostBindings {
    std::function<Literal(const view_backend::FieldImport&)> read_field;
    std::function<SignalId(const view_backend::FieldImport&)> resolve_signal;
    std::function<size_t(const view_backend::CallbackImport&)> thunk_arity;
    std::function<Literal(const view_backend::CallbackImport&, std::span<const Literal>)> call_thunk;
    std::function<void(SimWindow&, const view_backend::CallbackImport&, const SimEvent&)> dispatch_event;
    std::function<const ViewHirUnit*(const view_backend::ChildViewImport&)> resolve_child;
    std::function<std::vector<uint64_t>(HirLocation, uint32_t count)> item_keys;
    std::function<Accessibility(HirLocation)> accessibility;
    std::array<std::optional<uint32_t>, 3> event_ids{}; // Click, Input, Scroll
};

class SimWindow {
public:
    explicit SimWindow(Viewport viewport, TextMeasure measure = nullptr);
    ~SimWindow();
    SimWindow(const SimWindow&) = delete;
    SimWindow& operator=(const SimWindow&) = delete;

    // Mount into an empty window and commit once. The HIR is retained by value.
    void mount_view_hir(const ViewHirUnit& unit, HirHostBindings host = {});
    NodeId create_node(NodeId parent, NodeSpec spec, NodeId before = kNoNode);
    // Refresh the keys of a mounted Each whose count stayed the same.
    void refresh_hir_children(NodeId parent, uint32_t structural_slot_id);
    void remove_node(NodeId id);
    void reorder_children(NodeId parent, std::span<const NodeId> order);
    void set_style(NodeId id, Style style);
    void set_text(NodeId id, std::string_view text);
    void set_property(NodeId id, PropertyId property, const Literal& value);
    void resize(Viewport viewport);

    SignalId create_signal(Literal value);
    void bind_signal(NodeId id, PropertyId property, SignalId signal);
    void set_signal(SignalId signal, Literal value);

    void on(NodeId id, EventKind event, EventHandler handler);
    // Events dispatch synchronously and commit once after their handlers.
    // A missing or ambiguous role/name match returns false without a commit.
    bool click_by_role(Role role, std::string_view name);
    void input_text(NodeId id, std::string_view text);
    void scroll_node(NodeId id, float dx, float dy);

    [[nodiscard]] MountBatch commit();
    [[nodiscard]] MountBatch last_batch() const;
    void clear_trace() noexcept;
    [[nodiscard]] size_t last_commit_mount_ops() const noexcept;
    [[nodiscard]] size_t last_commit_relayout_nodes() const noexcept;
    [[nodiscard]] size_t last_commit_repaint_layers() const noexcept;
    [[nodiscard]] size_t last_commit_composite_ops() const noexcept;
    [[nodiscard]] size_t frame_heap_allocs() const noexcept;
    [[nodiscard]] bool has_layout_overflow() const noexcept;
    [[nodiscard]] bool has_overlapping_hitboxes() const noexcept;
    [[nodiscard]] std::string accessibility_tree_json() const;
    [[nodiscard]] const LayoutPipeline& layout() const noexcept;

private:
    struct State;
    std::unique_ptr<State> state_;
};

// Writes one deterministic JSON trace record for the last commit.
void write_trace(std::ostream& out, const SimWindow& sim);

} // namespace keel::ui
