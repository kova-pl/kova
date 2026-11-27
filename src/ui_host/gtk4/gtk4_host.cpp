#include "keel/ui_host/gtk4_host.hpp"

#include <algorithm>
#include <array>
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
    };

    explicit Impl(Viewport initial) : view_size(initial) {
        if (!valid_viewport(initial)) throw std::invalid_argument("invalid GTK4 host viewport");
        text_cache = std::make_unique<ui::ShapedTextCache>(512);
    }

    Viewport view_size;
    NodeId root_id = ui::kNoNode;
    std::unordered_map<NodeId, NodeState> nodes;
    std::map<NodeId, GskLayer> layers;
    HostStats stats;
    uint64_t next_gsk_render_id = 1;
    int64_t pending_frame_ns = 0;
    mutable std::unique_ptr<ui::ShapedTextCache> text_cache;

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
        state.node.border_width = bounds.border_width;
        ++state.node.paint_revision;
        update_text_shape(state);
        invalidate_effective_layer(op.node_id);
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
        ++stats.texts;
    }

    void apply_set_paint(const KeelMountOp& op) {
        const auto& paint = op.payload.paint;
        if (!valid_paint(paint)) throw std::invalid_argument("invalid GTK4 host paint");
        auto& state = require(op.node_id);
        state.node.paint = paint;
        ++state.node.paint_revision;
        invalidate_effective_layer(op.node_id);
        ++stats.paints;
    }

    void apply_set_repaint_layer(const KeelMountOp& op) {
        if (op.payload.repaint_layer > 1) {
            throw std::invalid_argument("invalid GTK4 repaint layer flag");
        }
        if (op.payload.repaint_layer != 0) enable_repaint_layer(op.node_id);
        else disable_repaint_layer(op.node_id);
        ++stats.repaint_layers;
    }

    void apply_set_composite(const KeelMountOp& op) {
        const auto& composite = op.payload.composite;
        if (!valid_composite(composite)) throw std::invalid_argument("invalid GTK4 host composite");
        auto& state = require(op.node_id);
        set_composite(state, composite);
        if (state.node.repaint_layer != ui::kNoNode) ++stats.gsk_reuses;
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
}

const std::string& Gtk4NativeHost::gtk_css_class(NodeId id) const {
    return impl_->require(id).node.gtk_css_class;
}

void Gtk4NativeHost::resize(Viewport viewport) {
    if (!valid_viewport(viewport)) throw std::invalid_argument("invalid GTK4 host viewport");
    impl_->view_size = viewport;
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
    if (elapsed.count() < 0) throw std::invalid_argument("negative GTK4 frame interval");
    impl_->pending_frame_ns += elapsed.count();
    while (impl_->pending_frame_ns >= kFrameNanoseconds) {
        impl_->pending_frame_ns -= kFrameNanoseconds;
        impl_->step_all_springs();
    }
}

void Gtk4NativeHost::step_frame_clock() { impl_->step_all_springs(); }

Composite Gtk4NativeHost::presented_composite(NodeId id) const {
    const auto& state = impl_->require(id);
    std::array<float, 9> fields{};
    for (size_t i = 0; i < fields.size(); ++i) fields[i] = state.springs[i].value;
    return composite_from_fields(fields);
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
    impl_->nodes.clear();
    impl_->layers.clear();
    impl_->root_id = ui::kNoNode;
    impl_->stats = {};
    impl_->next_gsk_render_id = 1;
    impl_->pending_frame_ns = 0;
}

} // namespace keel::ui_host
