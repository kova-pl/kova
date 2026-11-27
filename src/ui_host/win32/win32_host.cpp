#include "keel/ui_host/win32_host.hpp"

#include <algorithm>
#include <cmath>
#include <functional>
#include <locale>
#include <sstream>
#include <stdexcept>
#include <utility>

namespace keel::ui_host {
namespace {

using keel::ui::kNoNode;
using keel::view_backend::BOUNDARY_REPAINT_LAYER;

constexpr std::string_view kRoleNames[] = {
    "None", "Group", "Heading", "Text", "Button", "Link", "Image", "List",
    "ListItem", "Option", "TextBox", "Dialog", "Status",
};

void require(bool condition, const char* message) {
    if (!condition) throw std::invalid_argument(message);
}

bool finite_rect(Rect rect) noexcept {
    return std::isfinite(rect.x) && std::isfinite(rect.y) &&
           std::isfinite(rect.w) && std::isfinite(rect.h);
}

bool finite_composite(const KeelMountComposite& composite) noexcept {
    return std::isfinite(composite.a) && std::isfinite(composite.b) &&
           std::isfinite(composite.c) && std::isfinite(composite.d) &&
           std::isfinite(composite.tx) && std::isfinite(composite.ty) &&
           std::isfinite(composite.opacity) && std::isfinite(composite.scroll_x) &&
           std::isfinite(composite.scroll_y);
}

bool finite_paint(const KeelMountPaint& paint) noexcept {
    return std::isfinite(paint.radius) && paint.radius >= 0;
}

WinBackdrop checked_backdrop(uint32_t value) {
    require(value <= static_cast<uint32_t>(WinBackdrop::MicaAlt), "unknown WinBackdrop value");
    return static_cast<WinBackdrop>(value);
}

struct Utf8Scalar {
    uint32_t value;
    size_t bytes;
};

Utf8Scalar decode_scalar(std::string_view input) noexcept {
    const auto lead = static_cast<uint8_t>(input.front());
    if (lead < 0x80) return {lead, 1};
    constexpr Utf8Scalar replacement{0xfffd, 1};
    if (lead < 0xc2 || lead > 0xf4) return replacement;
    const size_t length = lead < 0xe0 ? 2 : lead < 0xf0 ? 3 : 4;
    if (input.size() < length) return replacement;
    uint32_t scalar = lead & (0x7fu >> length);
    for (size_t index = 1; index < length; ++index) {
        const auto byte = static_cast<uint8_t>(input[index]);
        if ((byte & 0xc0) != 0x80) return replacement;
        scalar = (scalar << 6) | (byte & 0x3f);
    }
    constexpr uint32_t minimum[] = {0, 0x80, 0x800, 0x10000};
    if (scalar < minimum[length - 1] || scalar > 0x10ffff ||
        (scalar >= 0xd800 && scalar <= 0xdfff)) {
        return replacement;
    }
    return {scalar, length};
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

DirtyTier dirty_tier_for(uint8_t opcode) {
    using enum keel::ui::MountOpcode;
    switch (static_cast<keel::ui::MountOpcode>(opcode)) {
    case CreateNode:
    case RemoveNode:
    case MoveNode:
        return DirtyTier::DIRTY_TREE;
    case SetBounds:
    case SetText:
        return DirtyTier::DIRTY_LAYOUT;
    case SetPaint:
    case SetRepaintLayer:
        return DirtyTier::DIRTY_PAINT;
    case SetComposite:
        return DirtyTier::DIRTY_COMPOSITE;
    }
    throw std::invalid_argument("unknown MountBatch opcode");
}

} // namespace

Win32Surface win32_surface(PrimitiveKind primitive) noexcept {
    switch (primitive) {
    case PrimitiveKind::View: return Win32Surface::View;
    case PrimitiveKind::Text: return Win32Surface::Text;
    case PrimitiveKind::Image: return Win32Surface::Image;
    case PrimitiveKind::Scroll: return Win32Surface::Scroll;
    case PrimitiveKind::VirtualList: return Win32Surface::VirtualList;
    case PrimitiveKind::Input: return Win32Surface::Input;
    case PrimitiveKind::Canvas: return Win32Surface::Canvas;
    case PrimitiveKind::Overlay: return Win32Surface::Overlay;
    }
    return Win32Surface::View;
}

std::string_view win32_surface_name(Win32Surface surface) noexcept {
    switch (surface) {
    case Win32Surface::View: return "View";
    case Win32Surface::Text: return "Text";
    case Win32Surface::Image: return "Image";
    case Win32Surface::Scroll: return "Scroll";
    case Win32Surface::VirtualList: return "VirtualList";
    case Win32Surface::Input: return "Input";
    case Win32Surface::Canvas: return "Canvas";
    case Win32Surface::Overlay: return "Overlay";
    }
    return "Unknown";
}

std::string_view win32_role_name(Role role) noexcept {
    const auto index = static_cast<size_t>(role);
    return index < std::size(kRoleNames) ? kRoleNames[index] : kRoleNames[0];
}

Win32UiaRole win32_uia_role(Role role) noexcept {
    switch (role) {
    case Role::None: return {50033, "Pane", 0};
    case Role::Group: return {50026, "Group", 0};
    case Role::Heading: return {50020, "Text", 1};
    case Role::Text: return {50020, "Text", 0};
    case Role::Button: return {50000, "Button", 0};
    case Role::Link: return {50005, "Hyperlink", 0};
    case Role::Image: return {50006, "Image", 0};
    case Role::List: return {50008, "List", 0};
    case Role::ListItem: return {50007, "ListItem", 0};
    case Role::Option: return {50007, "ListItem", 0};
    case Role::TextBox: return {50004, "Edit", 0};
    case Role::Dialog: return {50032, "Window", 0};
    case Role::Status: return {50017, "StatusBar", 0};
    }
    return {50033, "Pane", 0};
}

std::u16string utf8_to_utf16(std::string_view utf8) {
    std::u16string output;
    output.reserve(utf8.size());
    while (!utf8.empty()) {
        const auto scalar = decode_scalar(utf8);
        utf8.remove_prefix(std::min(scalar.bytes, utf8.size()));
        if (scalar.value <= 0xffff) {
            output.push_back(static_cast<char16_t>(scalar.value));
            continue;
        }
        const uint32_t offset = scalar.value - 0x10000;
        output.push_back(static_cast<char16_t>(0xd800 + (offset >> 10)));
        output.push_back(static_cast<char16_t>(0xdc00 + (offset & 0x3ff)));
    }
    return output;
}

bool step_win32_spring(Win32Spring& spring, float seconds) noexcept {
    if (spring.settled(0)) return true;
    if (!(seconds > 0) || !std::isfinite(seconds)) return false;
    const float force = -spring.stiffness * (spring.value - spring.target) -
                        spring.damping * spring.velocity;
    spring.velocity += force * seconds;
    spring.value += spring.velocity * seconds;
    constexpr float epsilon = 1e-4f;
    if (std::abs(spring.value - spring.target) <= epsilon &&
        std::abs(spring.velocity) <= epsilon) {
        spring.value = spring.target;
        spring.velocity = 0;
        return true;
    }
    return false;
}

struct Win32NativeHost::Impl {
    explicit Impl(Win32HostOptions value)
        : options(std::move(value)),
          dpi(options.dpi),
          backdrop(options.backdrop) {
        require(dpi >= 48 && dpi <= 960, "invalid Win32 DPI");
    }

    Win32HostOptions options;
    uint32_t dpi;
    WinBackdrop backdrop;
    WinBackdrop configured_backdrop;
    std::unordered_map<NodeId, Win32ContractNode> nodes;
    std::vector<NodeId> roots;
    std::unordered_map<NodeId, uint32_t> visual_ids;
    std::vector<Win32CompositionVisual> visuals;
    std::vector<Win32Transition> transitions;
    Win32FrameStats frame;
    uint64_t frames = 0;
    uint64_t operations = 0;
    uint32_t next_visual_id = 1;

    Win32ContractNode& require_node(NodeId id) {
        const auto found = nodes.find(id);
        if (found == nodes.end()) throw std::out_of_range("unknown Win32 host node");
        return found->second;
    }

    const Win32ContractNode& require_node(NodeId id) const {
        const auto found = nodes.find(id);
        if (found == nodes.end()) throw std::out_of_range("unknown Win32 host node");
        return found->second;
    }

    void insert_child(NodeId parent, NodeId child, NodeId before) {
        std::vector<NodeId>* order = nullptr;
        if (parent == kNoNode) {
            require(before == kNoNode, "a root node cannot have a sibling anchor");
            order = &roots;
        } else {
            order = &require_node(parent).children;
        }
        const auto anchor = before == kNoNode
                                ? order->end()
                                : std::find(order->begin(), order->end(), before);
        require(before == kNoNode || anchor != order->end(), "unknown Win32 sibling anchor");
        if (anchor != order->end()) {
            const auto& anchor_node = require_node(*anchor);
            require(anchor_node.parent == parent, "Win32 sibling anchor has another parent");
        }
        order->insert(anchor, child);
    }

    std::vector<NodeId> erase_subtree(NodeId id) {
        std::vector<NodeId> removed;
        const auto found = nodes.find(id);
        if (found == nodes.end()) throw std::out_of_range("unknown Win32 host node");
        std::function<void(NodeId)> collect = [&](NodeId current) {
            auto it = nodes.find(current);
            if (it == nodes.end()) return;
            const auto children = it->second.children;
            for (const auto child : children) collect(child);
            removed.push_back(current);
        };
        collect(id);

        const NodeId parent = found->second.parent;
        std::vector<NodeId>& order = parent == kNoNode ? roots : require_node(parent).children;
        const auto position = std::find(order.begin(), order.end(), id);
        if (position != order.end()) order.erase(position);
        for (const auto removed_id : removed) {
            nodes.erase(removed_id);
            visual_ids.erase(removed_id);
        }
        std::erase_if(transitions, [&](const Win32Transition& transition) {
            return std::find(removed.begin(), removed.end(), transition.node_id) != removed.end();
        });
        return removed;
    }

    void reorder_child(NodeId parent, NodeId id, NodeId before) {
        auto& order = require_node(parent).children;
        const auto current = std::find(order.begin(), order.end(), id);
        require(current != order.end(), "moved node is not a child of its parent");
        require(before != id, "a node cannot precede itself");
        const auto anchor = before == kNoNode
                                ? order.end()
                                : std::find(order.begin(), order.end(), before);
        require(before == kNoNode || anchor != order.end(), "unknown Win32 sibling anchor");
        const bool same_position = (current + 1 == order.end() && before == kNoNode) ||
                                   (current + 1 != order.end() && current + 1 == anchor);
        if (same_position) return;
        const NodeId moved = *current;
        order.erase(current);
        const auto next_anchor = before == kNoNode
                                     ? order.end()
                                     : std::find(order.begin(), order.end(), before);
        order.insert(next_anchor, moved);
    }

    [[nodiscard]] float scale() const noexcept {
        return static_cast<float>(dpi) / static_cast<float>(kWin32BaseDpi);
    }

    [[nodiscard]] float physical_edge(float logical) const noexcept {
        return std::round(logical * scale());
    }

    [[nodiscard]] Rect physical_rect(Rect logical) const noexcept {
        const float left = physical_edge(logical.x);
        const float top = physical_edge(logical.y);
        const float right = physical_edge(logical.x + logical.w);
        const float bottom = physical_edge(logical.y + logical.h);
        return {left, top, std::max(0.0f, right - left), std::max(0.0f, bottom - top)};
    }

    void recompute_geometry() {
        std::function<void(NodeId, float, float)> visit = [&](NodeId id, float parent_x, float parent_y) {
            auto& node = require_node(id);
            node.world_bounds = {parent_x + node.bounds.x, parent_y + node.bounds.y,
                                 node.bounds.w, node.bounds.h};
            node.physical_bounds = physical_rect(node.world_bounds);
            const float next_x = node.world_bounds.x;
            const float next_y = node.world_bounds.y;
            for (const auto child : node.children) visit(child, next_x, next_y);
        };
        for (const auto root_id : roots) visit(root_id, 0, 0);
    }

    void rebuild_visuals(bool count_changes) {
        for (auto it = visual_ids.begin(); it != visual_ids.end();) {
            const auto node = nodes.find(it->first);
            if (node == nodes.end() || !node->second.repaint_layer) {
                if (count_changes) ++frame.visuals_removed;
                it = visual_ids.erase(it);
            } else {
                ++it;
            }
        }
        for (auto& [id, node] : nodes) {
            (void)id;
            node.visual_id = 0;
        }

        std::vector<Win32CompositionVisual> next;
        const auto ensure_visual = [&](NodeId id) {
            auto found = visual_ids.find(id);
            if (found != visual_ids.end()) return found->second;
            const uint32_t visual = next_visual_id++;
            visual_ids.emplace(id, visual);
            if (count_changes) ++frame.visuals_added;
            return visual;
        };
        std::function<void(NodeId, uint32_t, float, float)> visit =
            [&](NodeId id, uint32_t parent_visual, float parent_visual_x, float parent_visual_y) {
                auto& node = require_node(id);
                uint32_t nearest_visual = parent_visual;
                float nearest_x = parent_visual_x;
                float nearest_y = parent_visual_y;
                if (node.repaint_layer) {
                    const uint32_t visual = ensure_visual(id);
                    node.visual_id = visual;
                    const Rect physical = node.physical_bounds;
                    const float parent_device_x = physical_edge(parent_visual_x);
                    const float parent_device_y = physical_edge(parent_visual_y);
                    next.push_back({visual, id, parent_visual,
                                    {physical.x - parent_device_x, physical.y - parent_device_y,
                                     physical.w, physical.h},
                                    physical, node.composite.opacity});
                    nearest_visual = visual;
                    nearest_x = node.world_bounds.x;
                    nearest_y = node.world_bounds.y;
                }
                for (const auto child : node.children) {
                    visit(child, nearest_visual, nearest_x, nearest_y);
                }
            };
        for (const auto root_id : roots) visit(root_id, 0, 0, 0);
        visuals = std::move(next);
    }

    [[nodiscard]] WinBackdrop requested_backdrop() const {
        std::function<const Win32ContractNode*(NodeId)> find =
            [&](NodeId id) -> const Win32ContractNode* {
                const auto found = nodes.find(id);
                if (found == nodes.end()) return nullptr;
                if (found->second.paint.backdrop != 0) return &found->second;
                for (const auto child : found->second.children) {
                    if (const auto* match = find(child)) return match;
                }
                return nullptr;
            };
        for (const auto root_id : roots) {
            if (const auto* match = find(root_id)) {
                return static_cast<WinBackdrop>(match->paint.backdrop);
            }
        }
        return configured_backdrop;
    }

    void finish_frame() {
        recompute_geometry();
        rebuild_visuals(true);
        const auto next_backdrop = requested_backdrop();
        frame.backdrop_changed = next_backdrop != backdrop;
        backdrop = next_backdrop;
        ++frames;
        operations += frame.operations;
        sync_native_frame();
    }

    void sync_native_frame() {
#ifdef _WIN32
        // The Win32 binding commits DWM, DirectComposition, and D2D here.
#endif
    }

    [[nodiscard]] float property_value(const Win32ContractNode& node, PropertyId property) const {
        switch (property) {
        case PropertyId::Opacity: return node.composite.opacity;
        case PropertyId::ScrollX: return node.composite.scroll_x;
        case PropertyId::ScrollY: return node.composite.scroll_y;
        default: throw std::invalid_argument("property is not compositor-animated");
        }
    }

    void set_property_value(Win32ContractNode& node, PropertyId property, float value) {
        switch (property) {
        case PropertyId::Opacity: node.composite.opacity = value; break;
        case PropertyId::ScrollX: node.composite.scroll_x = value; break;
        case PropertyId::ScrollY: node.composite.scroll_y = value; break;
        default: throw std::invalid_argument("property is not compositor-animated");
        }
    }

    void apply_op(const keel::ui::MountBatch& batch, const KeelMountOp& op) {
        const auto opcode = static_cast<keel::ui::MountOpcode>(op.opcode);
        const auto tier = dirty_tier_for(op.opcode);
        ++frame.operations;
        ++frame.dirty_tier_ops[static_cast<size_t>(tier)];
        switch (opcode) {
        case keel::ui::MountOpcode::CreateNode: {
            const auto& create = op.payload.create;
            require(op.node_id != kNoNode && !nodes.contains(op.node_id),
                    "invalid or duplicate Win32 node ID");
            require(create.primitive <= static_cast<uint8_t>(PrimitiveKind::Overlay),
                    "unknown Win32 primitive");
            require(create.role <= static_cast<uint8_t>(Role::Status), "unknown Win32 role");
            require((create.boundary_flags & ~uint8_t{0x03}) == 0,
                    "unknown Win32 boundary flags");
            require(create.placement.parent == kNoNode || nodes.contains(create.placement.parent),
                    "unknown Win32 parent node");
            require(create.placement.parent != kNoNode || create.placement.before == kNoNode,
                    "root nodes cannot have a sibling anchor");
            std::string name = std::string(batch.string(create.name));
            Win32ContractNode node;
            node.id = op.node_id;
            node.parent = create.placement.parent;
            node.structural_slot_id = create.structural_slot_id;
            node.boundary_flags = create.boundary_flags;
            node.repaint_layer = (create.boundary_flags & BOUNDARY_REPAINT_LAYER) != 0;
            node.primitive = static_cast<PrimitiveKind>(create.primitive);
            node.role = static_cast<Role>(create.role);
            node.surface = win32_surface(node.primitive);
            node.uia = win32_uia_role(node.role);
            node.name = std::move(name);
            node.name_utf16 = utf8_to_utf16(node.name);
            auto [inserted, added] = nodes.emplace(op.node_id, std::move(node));
            require(added, "duplicate Win32 node ID");
            try {
                insert_child(create.placement.parent, op.node_id, create.placement.before);
            } catch (...) {
                nodes.erase(inserted);
                throw;
            }
            break;
        }
        case keel::ui::MountOpcode::RemoveNode:
            (void)erase_subtree(op.node_id);
            break;
        case keel::ui::MountOpcode::MoveNode: {
            const auto& move = op.payload.move;
            auto& node = require_node(op.node_id);
            require(move.parent != kNoNode && node.parent == move.parent,
                    "Win32 MoveNode reparents a node");
            reorder_child(move.parent, op.node_id, move.before);
            break;
        }
        case keel::ui::MountOpcode::SetComposite: {
            auto& node = require_node(op.node_id);
            require(finite_composite(op.payload.composite), "invalid Win32 composite");
            node.composite = op.payload.composite;
            std::erase_if(transitions, [&](const Win32Transition& transition) {
                return transition.node_id == op.node_id;
            });
            break;
        }
        case keel::ui::MountOpcode::SetPaint: {
            auto& node = require_node(op.node_id);
            require(finite_paint(op.payload.paint), "invalid Win32 paint");
            (void)checked_backdrop(op.payload.paint.backdrop);
            node.paint = op.payload.paint;
            break;
        }
        case keel::ui::MountOpcode::SetBounds:
            require(finite_rect(op.payload.bounds.rect) &&
                        op.payload.bounds.rect.w >= 0 && op.payload.bounds.rect.h >= 0 &&
                        std::isfinite(op.payload.bounds.border_width) &&
                        op.payload.bounds.border_width >= 0,
                    "invalid Win32 bounds");
            require_node(op.node_id).bounds = op.payload.bounds.rect;
            break;
        case keel::ui::MountOpcode::SetText: {
            auto& node = require_node(op.node_id);
            const std::string text(batch.string(op.payload.text.text));
            require(std::isfinite(op.payload.text.font_size) && op.payload.text.font_size > 0,
                    "invalid Win32 text");
            node.text = text;
            node.text_utf16 = utf8_to_utf16(node.text);
            node.font_token = op.payload.text.font_token;
            node.font_size = op.payload.text.font_size;
            ++frame.text_updates;
            break;
        }
        case keel::ui::MountOpcode::SetRepaintLayer:
            require(op.payload.repaint_layer <= 1, "invalid Win32 repaint layer flag");
            require_node(op.node_id).repaint_layer = op.payload.repaint_layer != 0;
            break;
        }
    }

    void apply_owned(const keel::ui::MountBatch& batch) {
        frame = {};
        for (uint32_t index = 0; index < batch.size(); ++index) {
            apply_op(batch, batch.op(index));
        }
        finish_frame();
    }
};

Win32NativeHost::Win32NativeHost(Win32HostOptions options)
    : impl_(std::make_unique<Impl>(std::move(options))) {}

Win32NativeHost::~Win32NativeHost() = default;
Win32NativeHost::Win32NativeHost(Win32NativeHost&&) noexcept = default;
Win32NativeHost& Win32NativeHost::operator=(Win32NativeHost&&) noexcept = default;

void Win32NativeHost::apply(const keel::ui::MountBatch& batch) {
    if (batch.bytes().empty()) return;
    impl_->apply_owned(batch);
}

void Win32NativeHost::apply(std::span<const std::byte> bytes) {
    apply(keel::ui::MountBatch{bytes});
}

void Win32NativeHost::reset() {
    impl_->nodes.clear();
    impl_->roots.clear();
    impl_->visual_ids.clear();
    impl_->visuals.clear();
    impl_->transitions.clear();
    impl_->frame = {};
    impl_->frames = 0;
    impl_->operations = 0;
    impl_->next_visual_id = 1;
    impl_->backdrop = impl_->configured_backdrop;
    impl_->sync_native_frame();
}

void Win32NativeHost::set_dpi(uint32_t dpi) {
    require(dpi >= 48 && dpi <= 960, "invalid Win32 DPI");
    if (impl_->dpi == dpi) return;
    impl_->dpi = dpi;
    impl_->recompute_geometry();
    impl_->rebuild_visuals(false);
    impl_->sync_native_frame();
}

uint32_t Win32NativeHost::dpi() const noexcept { return impl_->dpi; }

float Win32NativeHost::dpi_scale() const noexcept { return impl_->scale(); }

float Win32NativeHost::logical_to_physical(float logical) const noexcept {
    return impl_->physical_edge(logical);
}

float Win32NativeHost::physical_to_logical(float physical) const noexcept {
    return physical / impl_->scale();
}

void Win32NativeHost::set_backdrop(WinBackdrop backdrop) {
    (void)checked_backdrop(static_cast<uint32_t>(backdrop));
    impl_->configured_backdrop = backdrop;
    impl_->backdrop = backdrop;
    impl_->sync_native_frame();
}

WinBackdrop Win32NativeHost::backdrop() const noexcept { return impl_->backdrop; }

int32_t Win32NativeHost::dwm_systembackdrop_type() const noexcept {
    return dwm_system_backdrop_type(impl_->backdrop);
}

NodeId Win32NativeHost::root() const noexcept {
    return impl_->roots.empty() ? kNoNode : impl_->roots.front();
}

std::vector<NodeId> Win32NativeHost::root_ids() const { return impl_->roots; }

const Win32ContractNode* Win32NativeHost::node(NodeId id) const noexcept {
    const auto found = impl_->nodes.find(id);
    return found == impl_->nodes.end() ? nullptr : &found->second;
}

std::vector<Win32ContractNode> Win32NativeHost::nodes() const {
    std::vector<Win32ContractNode> result;
    result.reserve(impl_->nodes.size());
    std::function<void(NodeId)> visit = [&](NodeId id) {
        const auto found = impl_->nodes.find(id);
        if (found == impl_->nodes.end()) return;
        result.push_back(found->second);
        for (const auto child : found->second.children) visit(child);
    };
    for (const auto root_id : impl_->roots) visit(root_id);
    return result;
}

std::span<const Win32CompositionVisual> Win32NativeHost::visuals() const noexcept {
    return impl_->visuals;
}

std::string Win32NativeHost::accessibility_tree_json() const {
    if (impl_->roots.empty()) return "null";
    std::ostringstream out;
    out.imbue(std::locale::classic());
    std::function<void(NodeId)> visit = [&](NodeId id) {
        const auto& node = impl_->require_node(id);
        out << "{\"node_id\":" << id << ",\"role\":";
        json_string(out, win32_role_name(node.role));
        out << ",\"name\":";
        json_string(out, node.name);
        out << ",\"children\":[";
        for (size_t index = 0; index < node.children.size(); ++index) {
            if (index != 0) out << ',';
            visit(node.children[index]);
        }
        out << "]}";
    };
    if (impl_->roots.size() == 1) {
        visit(impl_->roots.front());
    } else {
        out << '[';
        for (size_t index = 0; index < impl_->roots.size(); ++index) {
            if (index != 0) out << ',';
            visit(impl_->roots[index]);
        }
        out << ']';
    }
    return out.str();
}

void Win32NativeHost::animate(NodeId node_id, PropertyId property, float target) {
    require(std::isfinite(target), "invalid Win32 spring target");
    auto& node = impl_->require_node(node_id);
    const float current = impl_->property_value(node, property);
    const auto found = std::find_if(impl_->transitions.begin(), impl_->transitions.end(),
                                    [&](const Win32Transition& transition) {
                                        return transition.node_id == node_id &&
                                               transition.property == property;
                                    });
    if (found != impl_->transitions.end()) {
        found->spring.set_target(target);
        return;
    }
    impl_->transitions.push_back({node_id, property,
                                  Win32Spring{current, 0, target, 220, 26}});
}

size_t Win32NativeHost::step_animations(uint32_t steps) {
    if (impl_->transitions.empty()) return 0;
    for (uint32_t step = 0; step < steps; ++step) {
        for (auto& transition : impl_->transitions) {
            if (step_win32_spring(transition.spring)) continue;
            auto found = impl_->nodes.find(transition.node_id);
            if (found != impl_->nodes.end()) {
                impl_->set_property_value(found->second, transition.property,
                                          transition.spring.value);
            }
        }
    }
    impl_->rebuild_visuals(false);
    impl_->sync_native_frame();
    return static_cast<size_t>(std::count_if(
        impl_->transitions.begin(), impl_->transitions.end(),
        [](const Win32Transition& transition) { return !transition.spring.settled(); }));
}

std::vector<Win32Transition> Win32NativeHost::transitions() const {
    return impl_->transitions;
}

void Win32NativeHost::clear_animations() noexcept { impl_->transitions.clear(); }

const Win32FrameStats& Win32NativeHost::last_frame() const noexcept { return impl_->frame; }

uint64_t Win32NativeHost::total_frames() const noexcept { return impl_->frames; }

uint64_t Win32NativeHost::total_operations() const noexcept { return impl_->operations; }

bool Win32NativeHost::create_window() { return false; }

void Win32NativeHost::close_window() noexcept {}

bool Win32NativeHost::window_created() const noexcept { return false; }

void* Win32NativeHost::native_window_handle() const noexcept { return nullptr; }

bool Win32NativeHost::show_window(int) noexcept { return false; }

int Win32NativeHost::pump_messages(bool) { return 0; }

bool Win32NativeHost::dwm_backdrop_applied() const noexcept { return false; }

void Win32NativeHost::invalidate() {}

} // namespace keel::ui_host
