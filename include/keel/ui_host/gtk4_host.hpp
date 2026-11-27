#pragma once

#include "keel/ui/layout_pipeline.hpp"

#include <array>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <memory>
#include <optional>
#include <span>
#include <string>
#include <string_view>
#include <vector>

struct _GtkWidget;
struct _GskRenderNode;

namespace keel::ui_host {

using ui::Composite;
using ui::MountBatch;
using ui::NodeId;
using ui::Paint;
using ui::Rect;
using ui::Role;
using ui::Viewport;
using view_backend::DirtyTier;
using view_backend::PrimitiveKind;

// Host-only properties are applied after the corresponding CreateNode has
// been replayed. The MountBatch ABI intentionally has no platform string slot.
struct LinuxProps {
    std::string gtk_css_class;
};

enum class AccessibleRole : uint8_t {
    None, Group, Heading, Text, Button, Link, Image, List, ListItem, Option,
    TextBox, Dialog, Status,
};

[[nodiscard]] AccessibleRole accessible_role_for(Role role) noexcept;
[[nodiscard]] std::string_view accessible_role_name(AccessibleRole role) noexcept;
[[nodiscard]] std::string_view atspi_role_name(AccessibleRole role) noexcept;
[[nodiscard]] std::string_view primitive_name(PrimitiveKind primitive) noexcept;

// Returns a trimmed CSS identifier, or nullopt when the token is not safe for
// gtk_widget_add_css_class(). The accepted grammar is
// [A-Za-z_][A-Za-z0-9_-]* with a host limit of 64 bytes.
[[nodiscard]] std::optional<std::string> sanitize_gtk_css_class(std::string_view text);

struct TextMeasurement {
    float width = 0;
    float height = 0;
    uint32_t lines = 0;
};

// Portable mirror of the state materialized by the GTK backend. Bounds are
// parent-local, exactly like RetainedNode::bounds in LayoutPipeline.
struct HostNode {
    NodeId id = ui::kNoNode;
    NodeId parent = ui::kNoNode;
    std::vector<NodeId> children;
    PrimitiveKind primitive = PrimitiveKind::View;
    Role role = Role::None;
    std::string name;
    std::string text;
    Rect bounds{};
    float border_width = 0;
    Composite composite{1, 0, 0, 1, 0, 0, 1, 0, 0};
    Paint paint{};
    uint32_t font_token = 0;
    float font_size = 14;
    uint8_t boundary_flags = 0;
    bool repaint_boundary = false;
    NodeId repaint_layer = ui::kNoNode;
    uint64_t gsk_render_node_id = 0;
    uint64_t paint_revision = 0;
    uint64_t composite_revision = 0;
    std::string gtk_css_class;
    TextMeasurement text_measurement;
};

struct GskLayer {
    NodeId boundary = ui::kNoNode;
    NodeId parent_layer = ui::kNoNode;
    uint64_t render_node_id = 0;
    uint64_t generation = 1;
    uint64_t invalidations = 0;
    size_t nodes = 0;
};

struct AccessibilityNode {
    NodeId id = ui::kNoNode;
    AccessibleRole role = AccessibleRole::None;
    std::string name;
    Rect bounds{};
    std::vector<AccessibilityNode> children;
};

struct HostStats {
    uint64_t batches = 0;
    uint64_t ops = 0;
    std::array<uint64_t, 4> dirty_ops{};
    uint64_t creates = 0;
    uint64_t removes = 0;
    uint64_t moves = 0;
    uint64_t bounds = 0;
    uint64_t texts = 0;
    uint64_t paints = 0;
    uint64_t repaint_layers = 0;
    uint64_t composites = 0;
    uint64_t css_updates = 0;
    uint64_t gsk_nodes_created = 0;
    uint64_t gsk_reuses = 0;
    uint64_t gsk_invalidations = 0;
    uint64_t frame_steps = 0;
};

class Gtk4NativeHost {
public:
    explicit Gtk4NativeHost(Viewport viewport = {1280, 800});
    ~Gtk4NativeHost();
    Gtk4NativeHost(const Gtk4NativeHost&) = delete;
    Gtk4NativeHost& operator=(const Gtk4NativeHost&) = delete;
    Gtk4NativeHost(Gtk4NativeHost&&) noexcept;
    Gtk4NativeHost& operator=(Gtk4NativeHost&&) noexcept;

    // Replays one sealed frame. All strings are copied before returning; the
    // caller may reset or reuse the source FrameArena immediately afterwards.
    void apply_mount_batch(const MountBatch& batch);
    void apply(const MountBatch& batch) { apply_mount_batch(batch); }

    // Apply platform-specific props only while the node is live. Empty clears;
    // malformed classes are rejected without changing the current class.
    void set_linux_props(NodeId id, const LinuxProps& props);
    [[nodiscard]] const std::string& gtk_css_class(NodeId id) const;

    void resize(Viewport viewport);
    [[nodiscard]] Viewport viewport() const noexcept;
    [[nodiscard]] NodeId root() const noexcept;
    [[nodiscard]] bool contains(NodeId id) const noexcept;
    [[nodiscard]] size_t node_count() const noexcept;
    [[nodiscard]] const HostNode& node(NodeId id) const;
    [[nodiscard]] std::optional<HostNode> find_node(NodeId id) const;
    [[nodiscard]] std::vector<NodeId> children(NodeId id) const;
    [[nodiscard]] std::vector<NodeId> preorder() const;

    [[nodiscard]] const HostStats& stats() const noexcept;
    [[nodiscard]] AccessibilityNode accessibility_tree() const;
    [[nodiscard]] std::string accessibility_tree_json() const;

    [[nodiscard]] TextMeasurement measure_text(std::string_view text, uint32_t font_token,
                                               float font_size, float width) const;
    [[nodiscard]] TextMeasurement text_measurement(NodeId id) const;

    // Springs advance only through this explicit clock, in fixed 120 Hz steps.
    // Composite scroll offsets apply immediately; transform/opacity animate.
    void advance_frame_clock(std::chrono::nanoseconds elapsed);
    void step_frame_clock();
    [[nodiscard]] Composite presented_composite(NodeId id) const;
    [[nodiscard]] bool springs_animating() const noexcept;

    [[nodiscard]] std::optional<GskLayer> gsk_layer(NodeId boundary) const;
    [[nodiscard]] std::vector<GskLayer> gsk_layers() const;
    [[nodiscard]] uint64_t gsk_render_node_id(NodeId boundary) const;

    void reset() noexcept;

#if defined(KEEL_HAVE_GTK4)
    bool initialize_native(std::string* error = nullptr);
    void shutdown_native() noexcept;
    void present_native();
    [[nodiscard]] bool native_ready() const noexcept;
    [[nodiscard]] _GtkWidget* native_window() const noexcept;
    [[nodiscard]] _GtkWidget* native_root() const noexcept;
    [[nodiscard]] _GtkWidget* native_widget(NodeId id) const noexcept;
    // Borrowed snapshot of a repaint boundary, available after GTK renders it.
    [[nodiscard]] _GskRenderNode* native_render_node(NodeId boundary) const noexcept;
    [[nodiscard]] unsigned native_accessible_role(NodeId id) const noexcept;
    [[nodiscard]] TextMeasurement native_text_measurement(NodeId id) const;
#endif

private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};

} // namespace keel::ui_host
