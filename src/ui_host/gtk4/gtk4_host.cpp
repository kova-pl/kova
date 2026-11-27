#include "keel/ui_host/gtk4_host.hpp"

#include "keel/ui/paint_color.hpp"

#include <algorithm>
#include <array>
#include <climits>
#include <cmath>
#include <cstddef>
#include <iterator>
#include <limits>
#include <locale>
#include <map>
#include <optional>
#include <sstream>
#include <stdexcept>
#include <string>
#include <string_view>
#include <unordered_map>
#include <unordered_set>
#include <utility>
#include <vector>

#if defined(KEEL_HAVE_GTK4)
#include <gtk/gtk.h>
#endif

namespace keel::ui_host {
namespace {

namespace ui = keel::ui;

constexpr size_t kMaxCssClassBytes = 64;
constexpr float kFrameSeconds = 1.0f / 120.0f;
constexpr int64_t kFrameNanoseconds = 8'333'333;
constexpr float kSpringStiffness = 190.0f;
constexpr float kSpringDamping = 28.0f;

bool ascii_space(char c) {
    return c == ' ' || c == '\t' || c == '\n' || c == '\r' || c == '\f' || c == '\v';
}

bool ascii_alpha(char c) {
    return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z');
}

bool ascii_digit(char c) {
    return c >= '0' && c <= '9';
}

bool ascii_ident_start(char c) {
    return ascii_alpha(c) || c == '_';
}

bool ascii_ident_continue(char c) {
    return ascii_ident_start(c) || ascii_digit(c) || c == '-';
}

bool valid_viewport(Viewport viewport) {
    return std::isfinite(viewport.w) && std::isfinite(viewport.h) &&
           viewport.w >= 0 && viewport.h >= 0;
}

bool valid_rect(Rect rect) {
    return std::isfinite(rect.x) && std::isfinite(rect.y) &&
           std::isfinite(rect.w) && std::isfinite(rect.h) &&
           rect.w >= 0 && rect.h >= 0;
}

bool valid_composite(const Composite& composite) {
    const float values[] = {
        composite.a, composite.b, composite.c, composite.d, composite.tx, composite.ty,
        composite.opacity, composite.scroll_x, composite.scroll_y,
    };
    return std::all_of(std::begin(values), std::end(values),
                       [](float value) { return std::isfinite(value); });
}

bool valid_paint(const Paint& paint) {
    return std::isfinite(paint.radius) && paint.radius >= 0;
}

std::array<float, 9> composite_fields(const Composite& composite) {
    return {
        composite.a, composite.b, composite.c, composite.d, composite.tx, composite.ty,
        composite.opacity, composite.scroll_x, composite.scroll_y,
    };
}

Composite composite_from_fields(const std::array<float, 9>& fields) {
    return {
        fields[0], fields[1], fields[2], fields[3], fields[4], fields[5],
        fields[6], fields[7], fields[8],
    };
}

size_t tier_index(DirtyTier tier) {
    const auto index = static_cast<size_t>(tier);
    if (index >= 4) throw std::invalid_argument("invalid UI dirty tier");
    return index;
}

void json_string(std::ostream& out, std::string_view value) {
    out << '"';
    constexpr char hex[] = "0123456789abcdef";
    for (const unsigned char byte : value) {
        if (byte < 32) {
            out << "\\u00" << hex[byte >> 4] << hex[byte & 15];
        } else {
            if (byte == '"' || byte == '\\') out << '\\';
            out << static_cast<char>(byte);
        }
    }
    out << '"';
}

#if defined(KEEL_HAVE_GTK4)
struct KeelGtkMount {
    GtkWidget parent_instance;
    gboolean repaint_boundary;
    GskRenderNode* render_node;
};

struct KeelGtkMountClass {
    GtkWidgetClass parent_class;
};

G_DEFINE_TYPE(KeelGtkMount, keel_gtk_mount, GTK_TYPE_WIDGET)

void keel_gtk_mount_snapshot(GtkWidget* widget, GtkSnapshot* snapshot) {
    auto& mount = *reinterpret_cast<KeelGtkMount*>(widget);
    GtkWidget* child = gtk_widget_get_first_child(widget);
    if (!child) return;
    if (!mount.repaint_boundary) {
        gtk_widget_snapshot_child(widget, child, snapshot);
        return;
    }

    // GTK invalidates this snapshot when the child changes, including edits
    // and focus changes originating in GTK. The mount's own transform and
    // opacity are applied outside the retained subtree.
    GtkSnapshot* contents = gtk_snapshot_new();
    gtk_widget_snapshot_child(widget, child, contents);
    g_clear_pointer(&mount.render_node, gsk_render_node_unref);
    mount.render_node = gtk_snapshot_free_to_node(contents);
    if (mount.render_node) gtk_snapshot_append_node(snapshot, mount.render_node);
}

void keel_gtk_mount_dispose(GObject* object) {
    auto& mount = *reinterpret_cast<KeelGtkMount*>(object);
    g_clear_pointer(&mount.render_node, gsk_render_node_unref);
    if (GtkWidget* child = gtk_widget_get_first_child(GTK_WIDGET(object))) {
        gtk_widget_unparent(child);
    }
    G_OBJECT_CLASS(keel_gtk_mount_parent_class)->dispose(object);
}

void keel_gtk_mount_class_init(KeelGtkMountClass* klass) {
    G_OBJECT_CLASS(klass)->dispose = keel_gtk_mount_dispose;
    auto* widget_class = GTK_WIDGET_CLASS(klass);
    widget_class->snapshot = keel_gtk_mount_snapshot;
    gtk_widget_class_set_layout_manager_type(widget_class, GTK_TYPE_BIN_LAYOUT);
    gtk_widget_class_set_css_name(widget_class, "keel-mount");
    gtk_widget_class_set_accessible_role(widget_class, GTK_ACCESSIBLE_ROLE_PRESENTATION);
}

void keel_gtk_mount_init(KeelGtkMount*) {}

void write_css_rgba(std::ostream& css, uint32_t bits) {
    const auto rgba = ui::rgba8_from_rrggbbaa(bits);
    css << "rgba(" << static_cast<unsigned>(rgba.r) << ','
        << static_cast<unsigned>(rgba.g) << ',' << static_cast<unsigned>(rgba.b) << ','
        << static_cast<double>(rgba.a) / 255.0 << ')';
}
#endif

} // namespace

AccessibleRole accessible_role_for(Role role) noexcept {
    switch (role) {
    case Role::None: return AccessibleRole::None;
    case Role::Group: return AccessibleRole::Group;
    case Role::Heading: return AccessibleRole::Heading;
    case Role::Text: return AccessibleRole::Text;
    case Role::Button: return AccessibleRole::Button;
    case Role::Link: return AccessibleRole::Link;
    case Role::Image: return AccessibleRole::Image;
    case Role::List: return AccessibleRole::List;
    case Role::ListItem: return AccessibleRole::ListItem;
    case Role::Option: return AccessibleRole::Option;
    case Role::TextBox: return AccessibleRole::TextBox;
    case Role::Dialog: return AccessibleRole::Dialog;
    case Role::Status: return AccessibleRole::Status;
    }
    return AccessibleRole::None;
}

std::string_view accessible_role_name(AccessibleRole role) noexcept {
    switch (role) {
    case AccessibleRole::None: return "None";
    case AccessibleRole::Group: return "Group";
    case AccessibleRole::Heading: return "Heading";
    case AccessibleRole::Text: return "Text";
    case AccessibleRole::Button: return "Button";
    case AccessibleRole::Link: return "Link";
    case AccessibleRole::Image: return "Image";
    case AccessibleRole::List: return "List";
    case AccessibleRole::ListItem: return "ListItem";
    case AccessibleRole::Option: return "Option";
    case AccessibleRole::TextBox: return "TextBox";
    case AccessibleRole::Dialog: return "Dialog";
    case AccessibleRole::Status: return "Status";
    }
    return "None";
}

std::string_view atspi_role_name(AccessibleRole role) noexcept {
    switch (role) {
    case AccessibleRole::None: return "unknown";
    case AccessibleRole::Group: return "grouping";
    case AccessibleRole::Heading: return "heading";
    case AccessibleRole::Text: return "label";
    case AccessibleRole::Button: return "push button";
    case AccessibleRole::Link: return "link";
    case AccessibleRole::Image: return "image";
    case AccessibleRole::List: return "list";
    case AccessibleRole::ListItem: return "list item";
    case AccessibleRole::Option: return "option";
    case AccessibleRole::TextBox: return "text";
    case AccessibleRole::Dialog: return "dialog";
    case AccessibleRole::Status: return "status bar";
    }
    return "unknown";
}

std::string_view primitive_name(PrimitiveKind primitive) noexcept {
    switch (primitive) {
    case PrimitiveKind::View: return "View";
    case PrimitiveKind::Text: return "Text";
    case PrimitiveKind::Image: return "Image";
    case PrimitiveKind::Scroll: return "Scroll";
    case PrimitiveKind::VirtualList: return "VirtualList";
    case PrimitiveKind::Input: return "Input";
    case PrimitiveKind::Canvas: return "Canvas";
    case PrimitiveKind::Overlay: return "Overlay";
    }
    return "View";
}

std::optional<std::string> sanitize_gtk_css_class(std::string_view text) {
    while (!text.empty() && ascii_space(text.front())) text.remove_prefix(1);
    while (!text.empty() && ascii_space(text.back())) text.remove_suffix(1);
    if (text.empty() || text.size() > kMaxCssClassBytes || !ascii_ident_start(text.front())) {
        return std::nullopt;
    }
    if (!std::all_of(text.begin() + 1, text.end(), ascii_ident_continue)) return std::nullopt;
    return std::string(text);
}

struct Gtk4NativeHost::Impl {
    struct Spring {
        float value = 0;
        float velocity = 0;
        float target = 0;

        void step() {
            const float acceleration = (target - value) * kSpringStiffness - velocity * kSpringDamping;
            velocity += acceleration * kFrameSeconds;
            value += velocity * kFrameSeconds;
            if (std::abs(target - value) < 0.0001f && std::abs(velocity) < 0.001f) {
                value = target;
                velocity = 0;
            }
        }

        [[nodiscard]] bool moving() const noexcept {
            return std::abs(target - value) >= 0.0001f || std::abs(velocity) >= 0.001f;
        }
    };

    struct NodeState {
        HostNode node;
        std::array<Spring, 9> springs;
        bool has_composite = false;
        TextMeasurement native_text_measurement;

        [[nodiscard]] Composite presented_composite() const {
            std::array<float, 9> fields{};
            for (size_t i = 0; i < fields.size(); ++i) fields[i] = springs[i].value;
            return composite_from_fields(fields);
        }
    };

    explicit Impl(Viewport initial) : view_size(initial) {
        if (!valid_viewport(initial)) throw std::invalid_argument("invalid GTK4 host viewport");
        text_cache = std::make_unique<ui::ShapedTextCache>(512);
    }

    ~Impl() {
#if defined(KEEL_HAVE_GTK4)
        native_shutdown();
#endif
    }

    Viewport view_size;
    NodeId root_id = ui::kNoNode;
    std::unordered_map<NodeId, NodeState> nodes;
    std::map<NodeId, GskLayer> layers;
    HostStats stats;
    uint64_t next_gsk_render_id = 1;
    int64_t pending_frame_ns = 0;
    mutable std::unique_ptr<ui::ShapedTextCache> text_cache;

    void advance_clock(int64_t elapsed_ns) {
        if (elapsed_ns < 0) throw std::invalid_argument("negative GTK4 frame interval");
        pending_frame_ns += elapsed_ns;
        if (pending_frame_ns < kFrameNanoseconds) return;
        while (pending_frame_ns >= kFrameNanoseconds) {
            pending_frame_ns -= kFrameNanoseconds;
            step_all_springs();
        }
#if defined(KEEL_HAVE_GTK4)
        native_sync_composites();
#endif
    }

    [[nodiscard]] NodeState& require(NodeId id) {
        if (id == ui::kNoNode) throw std::out_of_range("GTK4 host node ID is zero");
        const auto found = nodes.find(id);
        if (found == nodes.end()) throw std::out_of_range("unknown GTK4 host node");
        return found->second;
    }

    [[nodiscard]] const NodeState& require(NodeId id) const {
        if (id == ui::kNoNode) throw std::out_of_range("GTK4 host node ID is zero");
        const auto found = nodes.find(id);
        if (found == nodes.end()) throw std::out_of_range("unknown GTK4 host node");
        return found->second;
    }

    void count_tier(DirtyTier tier) {
        ++stats.dirty_ops[tier_index(tier)];
    }

    void update_text_shape(NodeState& state) {
        const auto& node = state.node;
        if (node.primitive != PrimitiveKind::Text && node.primitive != PrimitiveKind::Input) {
            state.node.text_measurement = {};
            return;
        }
        const float width = std::max(0.0f, node.bounds.w - 2 * node.border_width);
        const auto shaped = text_cache->measure(node.text, node.font_token, node.font_size, width);
        state.node.text_measurement = {
            shaped.w,
            shaped.h,
            static_cast<uint32_t>(std::min<size_t>(shaped.lines, std::numeric_limits<uint32_t>::max())),
        };
    }

    void refresh_layer_ids(NodeId id, NodeId inherited) {
        auto& state = require(id);
        NodeId effective = inherited;
        if (state.node.repaint_boundary) {
            const auto layer = layers.find(id);
            if (layer == layers.end()) throw std::logic_error("missing GTK4 repaint layer");
            layer->second.parent_layer = inherited;
            effective = id;
        }
        state.node.repaint_layer = effective;
        state.node.gsk_render_node_id = ui::kNoNode;
        if (effective != ui::kNoNode) {
            const auto layer = layers.find(effective);
            if (layer == layers.end()) throw std::logic_error("broken GTK4 repaint layer");
            state.node.gsk_render_node_id = layer->second.render_node_id;
        }
        for (const NodeId child : state.node.children) refresh_layer_ids(child, effective);
    }

    void assign_layers(NodeId id, NodeId inherited) {
        auto& state = require(id);
        if (state.node.repaint_boundary) {
            auto layer = layers.find(id);
            if (layer == layers.end()) {
                GskLayer created;
                created.boundary = id;
                created.parent_layer = inherited;
                created.render_node_id = next_gsk_render_id++;
                ++stats.gsk_nodes_created;
                layer = layers.emplace(id, created).first;
            } else {
                layer->second.parent_layer = inherited;
            }
            inherited = id;
        }
        state.node.repaint_layer = inherited;
        state.node.gsk_render_node_id = ui::kNoNode;
        if (inherited != ui::kNoNode) {
            const auto layer = layers.find(inherited);
            if (layer == layers.end()) throw std::logic_error("broken GTK4 repaint layer");
            state.node.gsk_render_node_id = layer->second.render_node_id;
        }
        for (const NodeId child : state.node.children) assign_layers(child, inherited);
    }

    void invalidate_layer(NodeId boundary) {
        if (boundary == ui::kNoNode) return;
        auto layer = layers.find(boundary);
        if (layer == layers.end()) throw std::logic_error("invalid GTK4 repaint layer");
        ++layer->second.invalidations;
        ++layer->second.generation;
        layer->second.render_node_id = next_gsk_render_id++;
        ++stats.gsk_invalidations;
        ++stats.gsk_nodes_created;
        refresh_layer_ids(boundary, layer->second.parent_layer);
    }

    void invalidate_effective_layer(NodeId id) {
        const auto& state = require(id);
        invalidate_layer(state.node.repaint_layer);
    }

    void set_composite(NodeState& state, const Composite& composite) {
        const auto values = composite_fields(composite);
        if (!state.has_composite) {
            for (size_t i = 0; i < values.size(); ++i) {
                state.springs[i].value = values[i];
                state.springs[i].target = values[i];
                state.springs[i].velocity = 0;
            }
            state.has_composite = true;
        } else {
            for (size_t i = 0; i < values.size(); ++i) {
                state.springs[i].target = values[i];
            }
            // Scrolling is input, not an animation. It must be visible on the
            // frame that delivered SetComposite.
            for (size_t i = 7; i < 9; ++i) {
                state.springs[i].value = values[i];
                state.springs[i].velocity = 0;
            }
        }
        state.node.composite = composite;
        ++state.node.composite_revision;
    }

    void enable_repaint_layer(NodeId id) {
        auto& state = require(id);
        if (state.node.repaint_boundary) return;
        const NodeId inherited = state.node.parent == ui::kNoNode
            ? ui::kNoNode
            : require(state.node.parent).node.repaint_layer;
        state.node.repaint_boundary = true;
        state.node.boundary_flags |= ui::BOUNDARY_REPAINT_LAYER;
        assign_layers(id, inherited);
        invalidate_layer(inherited);
    }

    void disable_repaint_layer(NodeId id) {
        auto& state = require(id);
        if (!state.node.repaint_boundary) return;
        const NodeId inherited = state.node.parent == ui::kNoNode
            ? ui::kNoNode
            : require(state.node.parent).node.repaint_layer;
        layers.erase(id);
        state.node.repaint_boundary = false;
        state.node.boundary_flags &= static_cast<uint8_t>(~ui::BOUNDARY_REPAINT_LAYER);
        assign_layers(id, inherited);
        invalidate_layer(inherited);
    }

    void collect_subtree(NodeId id, std::vector<NodeId>& out) const {
        const auto& state = require(id);
        out.push_back(id);
        for (const NodeId child : state.node.children) collect_subtree(child, out);
    }

    void erase_subtree(NodeId id) {
        std::vector<NodeId> removed;
        collect_subtree(id, removed);
#if defined(KEEL_HAVE_GTK4)
        if (native_initialized) {
            structural_dirty.insert(id);
            for (const NodeId node : removed) {
                native_destroy_node(node);
                text_dirty.erase(node);
                bounds_dirty.erase(node);
                paint_dirty.erase(node);
                composite_dirty.erase(node);
            }
        }
#endif
        for (const NodeId node : removed) layers.erase(node);
        for (const NodeId node : removed) nodes.erase(node);
    }

    void insert_child(NodeState& parent, NodeId id, NodeId before) {
        if (before == ui::kNoNode) {
            parent.node.children.push_back(id);
            return;
        }
        const auto position = std::find(parent.node.children.begin(), parent.node.children.end(), before);
        if (position == parent.node.children.end()) {
            throw std::invalid_argument("GTK4 host sibling placement is invalid");
        }
        parent.node.children.insert(position, id);
    }

    void apply_create(const KeelMountOp& op, const MountBatch& batch) {
        const auto& create = op.payload.create;
        if (op.node_id == ui::kNoNode || nodes.contains(op.node_id)) {
            throw std::invalid_argument("GTK4 host node ID is invalid or duplicated");
        }
        if (create.primitive > static_cast<uint8_t>(PrimitiveKind::Overlay) ||
            create.role > static_cast<uint8_t>(Role::Status) ||
            (create.boundary_flags & static_cast<uint8_t>(~(
                ui::BOUNDARY_RELAYOUT_RIGID | ui::BOUNDARY_REPAINT_LAYER))) != 0) {
            throw std::invalid_argument("invalid GTK4 host node metadata");
        }

        NodeState state;
        state.node.id = op.node_id;
        state.node.parent = create.placement.parent;
        state.node.primitive = static_cast<PrimitiveKind>(create.primitive);
        state.node.role = static_cast<Role>(create.role);
        state.node.name = batch.string(create.name);
        state.node.boundary_flags = create.boundary_flags;
        state.node.repaint_boundary = (create.boundary_flags & ui::BOUNDARY_REPAINT_LAYER) != 0;
        const auto initial_composite = composite_fields(state.node.composite);
        for (size_t i = 0; i < initial_composite.size(); ++i) {
            state.springs[i].value = initial_composite[i];
            state.springs[i].target = initial_composite[i];
        }

        NodeId inherited = ui::kNoNode;
        if (create.placement.parent == ui::kNoNode) {
            if (root_id != ui::kNoNode) throw std::invalid_argument("GTK4 host already has a root");
            root_id = op.node_id;
        } else {
            auto parent = nodes.find(create.placement.parent);
            if (parent == nodes.end()) throw std::invalid_argument("unknown GTK4 host parent");
            if (create.placement.before != ui::kNoNode &&
                std::find(parent->second.node.children.begin(), parent->second.node.children.end(),
                          create.placement.before) == parent->second.node.children.end()) {
                throw std::invalid_argument("unknown GTK4 host sibling");
            }
            inherited = parent->second.node.repaint_layer;
        }

        auto [position, inserted] = nodes.emplace(op.node_id, std::move(state));
        (void)inserted;
        if (create.placement.parent != ui::kNoNode) {
            insert_child(nodes.at(create.placement.parent), op.node_id, create.placement.before);
        }
        assign_layers(op.node_id, inherited);
        update_text_shape(position->second);
        invalidate_layer(inherited);
#if defined(KEEL_HAVE_GTK4)
        if (native_initialized) native_mark_created(op.node_id);
#endif
        ++stats.creates;
    }

    void apply_move(const KeelMountOp& op) {
        auto& state = require(op.node_id);
        const auto& move = op.payload.move;
        if (state.node.parent != move.parent) {
            throw std::invalid_argument("GTK4 host moves must stay within one parent");
        }
        if (move.before == op.node_id) throw std::invalid_argument("GTK4 host move targets itself");
        if (move.parent == ui::kNoNode) {
            throw std::invalid_argument("GTK4 host cannot reorder the root");
        }
        auto& parent = require(move.parent);
        auto& siblings = parent.node.children;
        if (move.before != ui::kNoNode &&
            std::find(siblings.begin(), siblings.end(), move.before) == siblings.end()) {
            throw std::invalid_argument("GTK4 host move sibling is invalid");
        }
        const auto current = std::find(siblings.begin(), siblings.end(), op.node_id);
        if (current == siblings.end()) throw std::logic_error("GTK4 host parent link is broken");
        siblings.erase(current);
        insert_child(parent, op.node_id, move.before);
        invalidate_layer(parent.node.repaint_layer);
#if defined(KEEL_HAVE_GTK4)
        if (native_initialized) structural_dirty.insert(op.node_id);
#endif
        ++stats.moves;
    }

    void apply_remove(const KeelMountOp& op) {
        auto& state = require(op.node_id);
        const NodeId parent = state.node.parent;
        NodeId parent_layer = ui::kNoNode;
        if (parent == ui::kNoNode) {
            if (root_id != op.node_id) throw std::logic_error("GTK4 host root link is broken");
        } else {
            auto& parent_state = require(parent);
            parent_layer = parent_state.node.repaint_layer;
            auto& siblings = parent_state.node.children;
            const auto found = std::find(siblings.begin(), siblings.end(), op.node_id);
            if (found == siblings.end()) throw std::logic_error("GTK4 host parent link is broken");
            siblings.erase(found);
        }
        invalidate_layer(parent_layer);
        erase_subtree(op.node_id);
        if (root_id == op.node_id) root_id = ui::kNoNode;
        ++stats.removes;
    }

    void apply_set_bounds(const KeelMountOp& op) {
        const auto& bounds = op.payload.bounds;
        if (!valid_rect(bounds.rect) || !std::isfinite(bounds.border_width) ||
            bounds.border_width < 0) {
            throw std::invalid_argument("invalid GTK4 host bounds");
        }
        auto& state = require(op.node_id);
        state.node.bounds = bounds.rect;
#if defined(KEEL_HAVE_GTK4)
        if (native_initialized && state.node.border_width != bounds.border_width) {
            paint_dirty.insert(op.node_id);
        }
#endif
        state.node.border_width = bounds.border_width;
        ++state.node.paint_revision;
        update_text_shape(state);
        invalidate_effective_layer(op.node_id);
#if defined(KEEL_HAVE_GTK4)
        if (native_initialized) bounds_dirty.insert(op.node_id);
#endif
        ++stats.bounds;
    }

    void apply_set_text(const KeelMountOp& op, const MountBatch& batch) {
        const auto& text = op.payload.text;
        if (!std::isfinite(text.font_size) || text.font_size <= 0) {
            throw std::invalid_argument("invalid GTK4 host font size");
        }
        auto& state = require(op.node_id);
        state.node.text = batch.string(text.text);
        state.node.font_token = text.font_token;
        state.node.font_size = text.font_size;
        ++state.node.paint_revision;
        update_text_shape(state);
        invalidate_effective_layer(op.node_id);
#if defined(KEEL_HAVE_GTK4)
        if (native_initialized) text_dirty.insert(op.node_id);
#endif
        ++stats.texts;
    }

    void apply_set_paint(const KeelMountOp& op) {
        const auto& paint = op.payload.paint;
        if (!valid_paint(paint)) throw std::invalid_argument("invalid GTK4 host paint");
        auto& state = require(op.node_id);
        state.node.paint = paint;
        ++state.node.paint_revision;
        invalidate_effective_layer(op.node_id);
#if defined(KEEL_HAVE_GTK4)
        if (native_initialized) paint_dirty.insert(op.node_id);
#endif
        ++stats.paints;
    }

    void apply_set_repaint_layer(const KeelMountOp& op) {
        if (op.payload.repaint_layer > 1) {
            throw std::invalid_argument("invalid GTK4 repaint layer flag");
        }
        if (op.payload.repaint_layer != 0) enable_repaint_layer(op.node_id);
        else disable_repaint_layer(op.node_id);
#if defined(KEEL_HAVE_GTK4)
        const auto found = native_nodes.find(op.node_id);
        if (found != native_nodes.end()) {
            native_set_repaint_layer(*found->second.mount, op.payload.repaint_layer != 0);
        }
#endif
        ++stats.repaint_layers;
    }

    void apply_set_composite(const KeelMountOp& op) {
        const auto& composite = op.payload.composite;
        if (!valid_composite(composite)) throw std::invalid_argument("invalid GTK4 host composite");
        auto& state = require(op.node_id);
        set_composite(state, composite);
        if (state.node.repaint_layer != ui::kNoNode) ++stats.gsk_reuses;
#if defined(KEEL_HAVE_GTK4)
        if (native_initialized) composite_dirty.insert(op.node_id);
#endif
        ++stats.composites;
    }

    void apply_batch(const MountBatch& batch) {
        ++stats.batches;
        stats.ops += batch.size();
        for (uint32_t i = 0; i < batch.size(); ++i) {
            const auto op = batch.op(i);
            switch (static_cast<ui::MountOpcode>(op.opcode)) {
            case ui::MountOpcode::CreateNode:
                count_tier(DirtyTier::DIRTY_TREE);
                apply_create(op, batch);
                break;
            case ui::MountOpcode::RemoveNode:
                count_tier(DirtyTier::DIRTY_TREE);
                apply_remove(op);
                break;
            case ui::MountOpcode::MoveNode:
                count_tier(DirtyTier::DIRTY_TREE);
                apply_move(op);
                break;
            case ui::MountOpcode::SetComposite:
                count_tier(DirtyTier::DIRTY_COMPOSITE);
                apply_set_composite(op);
                break;
            case ui::MountOpcode::SetPaint:
                count_tier(DirtyTier::DIRTY_PAINT);
                apply_set_paint(op);
                break;
            case ui::MountOpcode::SetBounds:
                count_tier(DirtyTier::DIRTY_LAYOUT);
                apply_set_bounds(op);
                break;
            case ui::MountOpcode::SetText:
                count_tier(DirtyTier::DIRTY_LAYOUT);
                apply_set_text(op, batch);
                break;
            case ui::MountOpcode::SetRepaintLayer:
                count_tier(DirtyTier::DIRTY_PAINT);
                apply_set_repaint_layer(op);
                break;
            default:
                throw std::invalid_argument("unknown GTK4 host mount opcode");
            }
        }
#if defined(KEEL_HAVE_GTK4)
        native_sync_batch();
#endif
    }

    AccessibilityNode accessibility(NodeId id) const {
        const auto& state = require(id);
        AccessibilityNode result;
        result.id = id;
        result.role = accessible_role_for(state.node.role);
        result.name = state.node.name;
        result.bounds = state.node.bounds;
        result.children.reserve(state.node.children.size());
        for (const NodeId child : state.node.children) result.children.push_back(accessibility(child));
        return result;
    }

    void step_all_springs() {
        for (auto& [id, state] : nodes) {
            (void)id;
            for (auto& spring : state.springs) spring.step();
        }
        ++stats.frame_steps;
    }

#if defined(KEEL_HAVE_GTK4)
    struct NativeNode {
        GtkWidget* widget = nullptr;
        GtkWidget* surface = nullptr;
        KeelGtkMount* mount = nullptr;
        GtkCssProvider* paint_provider = nullptr;
        std::string paint_class;
        std::string applied_css;
    };

    GtkWidget* native_window_widget = nullptr;
    GtkWidget* native_box_widget = nullptr;
    GtkWidget* native_root_widget = nullptr;
    std::unordered_map<NodeId, NativeNode> native_nodes;
    std::unordered_set<NodeId> text_dirty;
    std::unordered_set<NodeId> structural_dirty;
    std::unordered_set<NodeId> bounds_dirty;
    std::unordered_set<NodeId> paint_dirty;
    std::unordered_set<NodeId> composite_dirty;
    guint native_tick_id = 0;
    int64_t last_tick_microseconds = 0;
    bool native_initialized = false;

    static GtkAccessibleRole native_role(Role role) {
        switch (role) {
        case Role::None: return GTK_ACCESSIBLE_ROLE_NONE;
        case Role::Group: return GTK_ACCESSIBLE_ROLE_GROUP;
        case Role::Heading: return GTK_ACCESSIBLE_ROLE_HEADING;
        case Role::Text: return GTK_ACCESSIBLE_ROLE_LABEL;
        case Role::Button: return GTK_ACCESSIBLE_ROLE_BUTTON;
        case Role::Link: return GTK_ACCESSIBLE_ROLE_LINK;
        case Role::Image: return GTK_ACCESSIBLE_ROLE_IMG;
        case Role::List: return GTK_ACCESSIBLE_ROLE_LIST;
        case Role::ListItem: return GTK_ACCESSIBLE_ROLE_LIST_ITEM;
        case Role::Option: return GTK_ACCESSIBLE_ROLE_OPTION;
        case Role::TextBox: return GTK_ACCESSIBLE_ROLE_TEXT_BOX;
        case Role::Dialog: return GTK_ACCESSIBLE_ROLE_DIALOG;
        case Role::Status: return GTK_ACCESSIBLE_ROLE_STATUS;
        }
        return GTK_ACCESSIBLE_ROLE_NONE;
    }

    static int pixel_extent(float value) {
        if (!std::isfinite(value)) return 0;
        const auto rounded = std::lround(std::max(0.0f, value));
        return static_cast<int>(std::min<long>(rounded, INT_MAX));
    }

    static void draw_canvas(GtkDrawingArea*, cairo_t*, int, int, gpointer) {}

    static gboolean frame_tick(GtkWidget*, GdkFrameClock* clock, gpointer data) {
        auto& self = *static_cast<Impl*>(data);
        const int64_t now = gdk_frame_clock_get_frame_time(clock);
        if (self.last_tick_microseconds == 0) {
            self.last_tick_microseconds = now;
            return G_SOURCE_CONTINUE;
        }
        const int64_t elapsed = std::max<int64_t>(0, now - self.last_tick_microseconds);
        self.last_tick_microseconds = now;
        self.advance_clock(elapsed * 1000);
        return G_SOURCE_CONTINUE;
    }

    void native_mark_created(NodeId id) {
        structural_dirty.insert(id);
        text_dirty.insert(id);
        bounds_dirty.insert(id);
        paint_dirty.insert(id);
        composite_dirty.insert(id);
    }

    void native_create_node(NodeId id) {
        if (native_nodes.contains(id)) return;
        const auto& node = require(id).node;
        NativeNode native;
        switch (node.primitive) {
        case PrimitiveKind::View:
            native.widget = gtk_fixed_new();
            native.surface = native.widget;
            break;
        case PrimitiveKind::Text:
            native.widget = gtk_label_new(nullptr);
            gtk_label_set_wrap(GTK_LABEL(native.widget), TRUE);
            gtk_label_set_xalign(GTK_LABEL(native.widget), 0);
            gtk_label_set_yalign(GTK_LABEL(native.widget), 0);
            gtk_label_set_ellipsize(GTK_LABEL(native.widget), PANGO_ELLIPSIZE_END);
            break;
        case PrimitiveKind::Image:
            native.widget = gtk_picture_new();
            break;
        case PrimitiveKind::Scroll:
        case PrimitiveKind::VirtualList:
            native.widget = gtk_scrolled_window_new();
            gtk_scrolled_window_set_policy(GTK_SCROLLED_WINDOW(native.widget),
                                           GTK_POLICY_NEVER, GTK_POLICY_AUTOMATIC);
            native.surface = gtk_fixed_new();
            gtk_scrolled_window_set_child(GTK_SCROLLED_WINDOW(native.widget), native.surface);
            break;
        case PrimitiveKind::Input:
            native.widget = gtk_entry_new();
            break;
        case PrimitiveKind::Canvas:
            native.widget = gtk_drawing_area_new();
            gtk_drawing_area_set_draw_func(GTK_DRAWING_AREA(native.widget), draw_canvas, nullptr, nullptr);
            break;
        case PrimitiveKind::Overlay:
            native.widget = gtk_overlay_new();
            native.surface = gtk_fixed_new();
            gtk_overlay_set_child(GTK_OVERLAY(native.widget), native.surface);
            break;
        }
        if (!native.widget) throw std::runtime_error("failed to create GTK4 widget");
        native.mount = static_cast<KeelGtkMount*>(g_object_new(keel_gtk_mount_get_type(), nullptr));
        g_object_ref_sink(native.mount);
        native.mount->repaint_boundary = node.repaint_boundary;
        gtk_widget_set_parent(native.widget, GTK_WIDGET(native.mount));
        g_object_set(G_OBJECT(native.widget), "accessible-role",
                     static_cast<int>(native_role(node.role)), nullptr);
        gtk_accessible_update_property(GTK_ACCESSIBLE(native.widget),
            GTK_ACCESSIBLE_PROPERTY_LABEL, node.name.empty() ? nullptr : node.name.c_str(), -1);
        native_nodes.emplace(id, std::move(native));
        native_apply_css(id);
    }

    void native_destroy_node(NodeId id) {
        const auto found = native_nodes.find(id);
        if (found == native_nodes.end()) return;
        auto& native = found->second;
        native_remove_paint_provider(native);
        GtkWidget* mount = GTK_WIDGET(native.mount);
        if (auto* parent = gtk_widget_get_parent(mount)) {
            gtk_fixed_remove(GTK_FIXED(parent), mount);
        }
        g_object_unref(mount);
        native_nodes.erase(found);
    }

    void native_clear_nodes() {
        std::vector<NodeId> ids;
        ids.reserve(native_nodes.size());
        for (const auto& [id, native] : native_nodes) {
            (void)native;
            ids.push_back(id);
        }
        for (const NodeId id : ids) native_destroy_node(id);
    }

    void native_apply_css(NodeId id) {
        const auto found = native_nodes.find(id);
        if (found == native_nodes.end() || !found->second.widget) return;
        const auto& desired = require(id).node.gtk_css_class;
        auto& applied = found->second.applied_css;
        if (desired == applied) return;
        if (!applied.empty()) gtk_widget_remove_css_class(found->second.widget, applied.c_str());
        if (!desired.empty()) gtk_widget_add_css_class(found->second.widget, desired.c_str());
        applied = desired;
    }

    TextMeasurement native_measure(GtkWidget* widget, const HostNode& node) {
        if (!widget) return node.text_measurement;
        std::string text = node.text;
        PangoLayout* layout = gtk_widget_create_pango_layout(widget, nullptr);
        PangoFontDescription* description = pango_font_description_new();
        pango_font_description_set_family(description, node.font_token == 4 ? "monospace" : "Sans");
        pango_font_description_set_size(
            description, static_cast<int>(std::lround(node.font_size * PANGO_SCALE)));
        if (node.font_token == 2 || node.font_token == 3) {
            pango_font_description_set_weight(description, PANGO_WEIGHT_SEMIBOLD);
        }
        pango_layout_set_font_description(layout, description);
        pango_layout_set_text(layout, text.data(), static_cast<int>(text.size()));
        const float available = std::max(0.0f, node.bounds.w - 2 * node.border_width);
        pango_layout_set_width(
            layout, available > 0 ? static_cast<int>(std::lround(available * PANGO_SCALE)) : -1);
        pango_layout_set_wrap(layout, PANGO_WRAP_WORD_CHAR);
        int width = 0, height = 0;
        pango_layout_get_pixel_size(layout, &width, &height);
        const int lines = pango_layout_get_line_count(layout);
        pango_font_description_free(description);
        g_object_unref(layout);
        return {static_cast<float>(width), static_cast<float>(height),
                static_cast<uint32_t>(std::max(0, lines))};
    }

    static void native_set_repaint_layer(KeelGtkMount& mount, bool enabled) {
        if (mount.repaint_boundary == enabled) return;
        mount.repaint_boundary = enabled;
        if (!enabled) g_clear_pointer(&mount.render_node, gsk_render_node_unref);
        gtk_widget_queue_draw(GTK_WIDGET(&mount));
    }

    static void native_remove_paint_provider(NativeNode& native) {
        if (!native.paint_provider) return;
        gtk_style_context_remove_provider_for_display(
            gtk_widget_get_display(native.widget), GTK_STYLE_PROVIDER(native.paint_provider));
        g_clear_object(&native.paint_provider);
    }

    void native_apply_paint(NativeNode& native, const HostNode& node) {
        const auto& paint = node.paint;
        if (paint.bg == 0 && paint.color == 0 && node.border_width == 0 &&
            paint.radius == 0 && paint.shadow == 0) {
            native_remove_paint_provider(native);
            return;
        }
        if (native.paint_class.empty()) {
            native.paint_class = "keel-paint-" +
                std::to_string(reinterpret_cast<std::uintptr_t>(native.widget));
            gtk_widget_add_css_class(native.widget, native.paint_class.c_str());
        }
        std::ostringstream css;
        css.imbue(std::locale::classic());
        css << '.' << native.paint_class << " {";
        if (paint.bg != 0) {
            css << "background-image:none;background-color:";
            write_css_rgba(css, paint.bg);
            css << ';';
        }
        if (paint.color != 0) {
            css << "color:";
            write_css_rgba(css, paint.color);
            css << ';';
        }
        if (node.border_width > 0) {
            css << "border:" << node.border_width << "px solid ";
            write_css_rgba(css, paint.border_color);
            css << ';';
        }
        if (paint.bg != 0 || node.border_width > 0 || paint.radius > 0) {
            css << "border-radius:" << paint.radius << "px;";
        }
        // ShadowToken uses the same offsets, radii, and opacity as AppKit.
        constexpr std::string_view shadows[] = {
            "", "0 1px 2px rgba(0,0,0,0.16)", "0 3px 5px rgba(0,0,0,0.22)",
            "0 6px 10px rgba(0,0,0,0.28)",
        };
        if (paint.shadow > 0 && paint.shadow < std::size(shadows)) {
            css << "box-shadow:" << shadows[paint.shadow] << ';';
        }
        css << '}';
        const std::string rules = css.str();
        GtkCssProvider* provider = gtk_css_provider_new();
#if GTK_CHECK_VERSION(4, 12, 0)
        gtk_css_provider_load_from_string(provider, rules.c_str());
#else
        gtk_css_provider_load_from_data(provider, rules.c_str(), rules.size());
#endif
        native_remove_paint_provider(native);
        native.paint_provider = provider;
        gtk_style_context_add_provider_for_display(
            gtk_widget_get_display(native.widget), GTK_STYLE_PROVIDER(provider),
            GTK_STYLE_PROVIDER_PRIORITY_APPLICATION + 1);
    }

    void native_apply_presented_composite(NodeId id, const Composite& composite) {
        GtkWidget* widget = GTK_WIDGET(native_nodes.at(id).mount);
        gtk_widget_set_opacity(widget, std::clamp(static_cast<double>(composite.opacity), 0.0, 1.0));

        auto* parent = GTK_FIXED(gtk_widget_get_parent(widget));
        const auto& bounds = require(id).node.bounds;
        // GtkFixed stores layout placement and the child transform in the same
        // slot. Compose both around the child's local origin.
        const float x = bounds.x + composite.tx;
        const float y = bounds.y + composite.ty;
        if (composite.a == 1 && composite.b == 0 && composite.c == 0 && composite.d == 1) {
            if (x == 0 && y == 0) gtk_fixed_set_child_transform(parent, widget, nullptr);
            else gtk_fixed_move(parent, widget, x, y);
            return;
        }

        graphene_matrix_t matrix;
        graphene_matrix_init_from_2d(&matrix, composite.a, composite.b, composite.c,
                                     composite.d, x, y);
        GskTransform* transform = gsk_transform_matrix(nullptr, &matrix);
        gtk_fixed_set_child_transform(parent, widget, transform);
        gsk_transform_unref(transform);
    }

    void native_sync_node(NodeId id) {
        auto& state = require(id);
        const auto found = native_nodes.find(id);
        if (found == native_nodes.end()) return;
        auto& native = found->second;
        GtkWidget* widget = native.widget;

        if (text_dirty.contains(id)) {
            if (state.node.primitive == PrimitiveKind::Text) {
                gtk_label_set_text(GTK_LABEL(widget), state.node.text.c_str());
            } else if (state.node.primitive == PrimitiveKind::Input) {
                gtk_editable_set_text(GTK_EDITABLE(widget), state.node.text.c_str());
            }
        }
        if (bounds_dirty.contains(id)) {
            const auto& bounds = state.node.bounds;
            gtk_widget_set_size_request(
                GTK_WIDGET(native.mount), pixel_extent(bounds.w), pixel_extent(bounds.h));
        }
        if (paint_dirty.contains(id)) native_apply_paint(native, state.node);

        if (text_dirty.contains(id) || bounds_dirty.contains(id)) {
            if (state.node.primitive == PrimitiveKind::Text ||
                state.node.primitive == PrimitiveKind::Input) {
                state.native_text_measurement = native_measure(widget, state.node);
            }
        }
        if (!composite_dirty.contains(id) && !bounds_dirty.contains(id)) return;
        const auto presented = state.presented_composite();
        native_apply_presented_composite(id, presented);
        if (state.node.primitive == PrimitiveKind::Scroll ||
            state.node.primitive == PrimitiveKind::VirtualList) {
            gtk_adjustment_set_value(gtk_scrolled_window_get_hadjustment(GTK_SCROLLED_WINDOW(widget)),
                                     presented.scroll_x);
            gtk_adjustment_set_value(gtk_scrolled_window_get_vadjustment(GTK_SCROLLED_WINDOW(widget)),
                                     presented.scroll_y);
        }
    }

    void native_sync_composites() {
        if (!native_initialized) return;
        for (const auto& [id, native] : native_nodes) {
            (void)native;
            native_apply_presented_composite(id, require(id).presented_composite());
        }
    }

    void native_sync_structure() {
        std::unordered_map<GtkWidget*, GtkWidget*> previous_siblings;
        const auto sync = [&](const auto& self, NodeId id, GtkWidget* surface) -> void {
            native_create_node(id);
            const auto& native = native_nodes.at(id);
            auto*& previous = previous_siblings[surface];
            GtkWidget* widget = GTK_WIDGET(native.mount);
            if (!gtk_widget_get_parent(widget)) {
                const auto& bounds = require(id).node.bounds;
                gtk_fixed_put(GTK_FIXED(surface), widget, bounds.x, bounds.y);
            }
            if (gtk_widget_get_prev_sibling(widget) != previous) {
                gtk_widget_insert_after(widget, surface, previous);
            }
            previous = widget;
            GtkWidget* child_surface = native.surface ? native.surface : surface;
            for (const NodeId child : require(id).node.children) self(self, child, child_surface);
        };
        if (root_id != ui::kNoNode) sync(sync, root_id, native_root_widget);
    }

    void native_clear_dirty() {
        text_dirty.clear();
        structural_dirty.clear();
        bounds_dirty.clear();
        paint_dirty.clear();
        composite_dirty.clear();
    }

    void native_sync_batch() {
        if (!native_initialized) return;
        if (!structural_dirty.empty()) native_sync_structure();

        std::unordered_set<NodeId> updates = text_dirty;
        updates.insert(bounds_dirty.begin(), bounds_dirty.end());
        updates.insert(paint_dirty.begin(), paint_dirty.end());
        updates.insert(composite_dirty.begin(), composite_dirty.end());
        for (const NodeId id : updates) native_sync_node(id);
        native_clear_dirty();
    }

    bool native_initialize(std::string* error) {
        if (native_initialized) return true;
        if (!gtk_init_check()) {
            if (error) *error = "gtk_init_check failed; no GTK display is available";
            return false;
        }
        native_window_widget = gtk_window_new();
        g_object_ref_sink(native_window_widget);
        gtk_window_set_title(GTK_WINDOW(native_window_widget), "Keel");
        gtk_window_set_default_size(
            GTK_WINDOW(native_window_widget), pixel_extent(view_size.w), pixel_extent(view_size.h));
        native_box_widget = gtk_box_new(GTK_ORIENTATION_VERTICAL, 0);
        native_root_widget = gtk_fixed_new();
        gtk_box_append(GTK_BOX(native_box_widget), native_root_widget);
        gtk_window_set_child(GTK_WINDOW(native_window_widget), native_box_widget);
        native_initialized = true;
        for (const auto& [id, state] : nodes) {
            (void)state;
            native_mark_created(id);
        }
        native_sync_batch();
        native_tick_id = gtk_widget_add_tick_callback(
            native_root_widget, frame_tick, this, nullptr);
        if (error) error->clear();
        return true;
    }

    void native_shutdown() {
        if (native_root_widget && native_tick_id != 0) {
            gtk_widget_remove_tick_callback(native_root_widget, native_tick_id);
        }
        native_tick_id = 0;
        last_tick_microseconds = 0;
        native_clear_nodes();
        native_clear_dirty();
        native_initialized = false;
        native_root_widget = nullptr;
        native_box_widget = nullptr;
        if (native_window_widget) {
            gtk_window_destroy(GTK_WINDOW(native_window_widget));
            g_object_unref(native_window_widget);
            native_window_widget = nullptr;
        }
    }
#endif
};

Gtk4NativeHost::Gtk4NativeHost(Viewport viewport) : impl_(std::make_unique<Impl>(viewport)) {}
Gtk4NativeHost::~Gtk4NativeHost() = default;
Gtk4NativeHost::Gtk4NativeHost(Gtk4NativeHost&&) noexcept = default;
Gtk4NativeHost& Gtk4NativeHost::operator=(Gtk4NativeHost&&) noexcept = default;

void Gtk4NativeHost::apply_mount_batch(const MountBatch& batch) {
    if (batch.bytes().empty()) return;
    impl_->apply_batch(batch);
}

void Gtk4NativeHost::set_linux_props(NodeId id, const LinuxProps& props) {
    auto& state = impl_->require(id);
    std::string next;
    if (!props.gtk_css_class.empty()) {
        auto sanitized = sanitize_gtk_css_class(props.gtk_css_class);
        if (!sanitized) throw std::invalid_argument("invalid GTK4 CSS class");
        next = std::move(*sanitized);
    }
    if (next == state.node.gtk_css_class) return;
    state.node.gtk_css_class = std::move(next);
    ++impl_->stats.css_updates;
#if defined(KEEL_HAVE_GTK4)
    impl_->native_apply_css(id);
#endif
}

const std::string& Gtk4NativeHost::gtk_css_class(NodeId id) const {
    return impl_->require(id).node.gtk_css_class;
}

void Gtk4NativeHost::resize(Viewport viewport) {
    if (!valid_viewport(viewport)) throw std::invalid_argument("invalid GTK4 host viewport");
    impl_->view_size = viewport;
#if defined(KEEL_HAVE_GTK4)
    if (impl_->native_initialized && impl_->native_window_widget) {
        gtk_window_set_default_size(GTK_WINDOW(impl_->native_window_widget),
                                    Impl::pixel_extent(viewport.w),
                                    Impl::pixel_extent(viewport.h));
    }
#endif
}

Viewport Gtk4NativeHost::viewport() const noexcept { return impl_->view_size; }
NodeId Gtk4NativeHost::root() const noexcept { return impl_->root_id; }
bool Gtk4NativeHost::contains(NodeId id) const noexcept { return impl_->nodes.contains(id); }
size_t Gtk4NativeHost::node_count() const noexcept { return impl_->nodes.size(); }

const HostNode& Gtk4NativeHost::node(NodeId id) const { return impl_->require(id).node; }

std::optional<HostNode> Gtk4NativeHost::find_node(NodeId id) const {
    const auto found = impl_->nodes.find(id);
    if (found == impl_->nodes.end()) return std::nullopt;
    return found->second.node;
}

std::vector<NodeId> Gtk4NativeHost::children(NodeId id) const {
    return impl_->require(id).node.children;
}

std::vector<NodeId> Gtk4NativeHost::preorder() const {
    std::vector<NodeId> result;
    const auto visit = [&](const auto& self, NodeId id) -> void {
        result.push_back(id);
        for (const NodeId child : impl_->require(id).node.children) self(self, child);
    };
    if (impl_->root_id != ui::kNoNode) visit(visit, impl_->root_id);
    return result;
}

const HostStats& Gtk4NativeHost::stats() const noexcept { return impl_->stats; }

AccessibilityNode Gtk4NativeHost::accessibility_tree() const {
    if (impl_->root_id == ui::kNoNode) return {};
    return impl_->accessibility(impl_->root_id);
}

std::string Gtk4NativeHost::accessibility_tree_json() const {
    if (impl_->root_id == ui::kNoNode) return "null";
    std::ostringstream out;
    out.imbue(std::locale::classic());
    const auto write = [&](const auto& self, const AccessibilityNode& node) -> void {
        out << "{\"node_id\":" << node.id << ",\"role\":";
        json_string(out, accessible_role_name(node.role));
        out << ",\"name\":";
        json_string(out, node.name);
        out << ",\"children\":[";
        for (size_t i = 0; i < node.children.size(); ++i) {
            if (i != 0) out << ',';
            self(self, node.children[i]);
        }
        out << "]}";
    };
    write(write, impl_->accessibility(impl_->root_id));
    return out.str();
}

TextMeasurement Gtk4NativeHost::measure_text(std::string_view text, uint32_t font_token,
                                             float font_size, float width) const {
    if (!std::isfinite(font_size) || font_size <= 0 || !std::isfinite(width) || width < 0) {
        throw std::invalid_argument("invalid GTK4 text measurement");
    }
    const auto shaped = impl_->text_cache->measure(text, font_token, font_size, width);
    return {
        shaped.w,
        shaped.h,
        static_cast<uint32_t>(std::min<size_t>(shaped.lines, std::numeric_limits<uint32_t>::max())),
    };
}

TextMeasurement Gtk4NativeHost::text_measurement(NodeId id) const {
    return impl_->require(id).node.text_measurement;
}

void Gtk4NativeHost::advance_frame_clock(std::chrono::nanoseconds elapsed) {
    impl_->advance_clock(elapsed.count());
}

void Gtk4NativeHost::step_frame_clock() {
    impl_->step_all_springs();
#if defined(KEEL_HAVE_GTK4)
    impl_->native_sync_composites();
#endif
}

Composite Gtk4NativeHost::presented_composite(NodeId id) const {
    return impl_->require(id).presented_composite();
}

bool Gtk4NativeHost::springs_animating() const noexcept {
    for (const auto& [id, state] : impl_->nodes) {
        (void)id;
        for (const auto& spring : state.springs) {
            if (spring.moving()) return true;
        }
    }
    return false;
}

std::optional<GskLayer> Gtk4NativeHost::gsk_layer(NodeId boundary) const {
    const auto found = impl_->layers.find(boundary);
    if (found == impl_->layers.end()) return std::nullopt;
    auto result = found->second;
    result.nodes = 0;
    for (const auto& [id, state] : impl_->nodes) {
        (void)id;
        if (state.node.repaint_layer == boundary) ++result.nodes;
    }
    return result;
}

std::vector<GskLayer> Gtk4NativeHost::gsk_layers() const {
    std::vector<GskLayer> result;
    result.reserve(impl_->layers.size());
    for (const auto& [boundary, layer] : impl_->layers) {
        (void)boundary;
        auto snapshot = layer;
        snapshot.nodes = 0;
        for (const auto& [id, state] : impl_->nodes) {
            (void)id;
            if (state.node.repaint_layer == layer.boundary) ++snapshot.nodes;
        }
        result.push_back(snapshot);
    }
    return result;
}

uint64_t Gtk4NativeHost::gsk_render_node_id(NodeId boundary) const {
    const auto found = impl_->layers.find(boundary);
    return found == impl_->layers.end() ? 0 : found->second.render_node_id;
}

void Gtk4NativeHost::reset() noexcept {
#if defined(KEEL_HAVE_GTK4)
    impl_->native_shutdown();
#endif
    impl_->nodes.clear();
    impl_->layers.clear();
    impl_->root_id = ui::kNoNode;
    impl_->stats = {};
    impl_->next_gsk_render_id = 1;
    impl_->pending_frame_ns = 0;
}

#if defined(KEEL_HAVE_GTK4)
bool Gtk4NativeHost::initialize_native(std::string* error) {
    return impl_->native_initialize(error);
}

void Gtk4NativeHost::shutdown_native() noexcept { impl_->native_shutdown(); }

void Gtk4NativeHost::present_native() {
    if (!impl_->native_initialized || !impl_->native_window_widget) {
        throw std::logic_error("GTK4 native host is not initialized");
    }
    gtk_window_present(GTK_WINDOW(impl_->native_window_widget));
}

bool Gtk4NativeHost::native_ready() const noexcept { return impl_->native_initialized; }

_GtkWidget* Gtk4NativeHost::native_window() const noexcept {
    return impl_->native_window_widget;
}

_GtkWidget* Gtk4NativeHost::native_root() const noexcept {
    return impl_->native_root_widget;
}

_GtkWidget* Gtk4NativeHost::native_widget(NodeId id) const noexcept {
    const auto found = impl_->native_nodes.find(id);
    return found == impl_->native_nodes.end() ? nullptr : found->second.widget;
}

_GskRenderNode* Gtk4NativeHost::native_render_node(NodeId boundary) const noexcept {
    const auto found = impl_->native_nodes.find(boundary);
    return found == impl_->native_nodes.end() ? nullptr : found->second.mount->render_node;
}

unsigned Gtk4NativeHost::native_accessible_role(NodeId id) const noexcept {
    const auto found = impl_->nodes.find(id);
    return found == impl_->nodes.end()
        ? static_cast<unsigned>(GTK_ACCESSIBLE_ROLE_NONE)
        : static_cast<unsigned>(Impl::native_role(found->second.node.role));
}

TextMeasurement Gtk4NativeHost::native_text_measurement(NodeId id) const {
    return impl_->require(id).native_text_measurement;
}
#endif

} // namespace keel::ui_host
