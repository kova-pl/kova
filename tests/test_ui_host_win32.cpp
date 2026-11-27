#include "keel/ui/paint_color.hpp"
#include "keel/ui/sim_window.hpp"
#include "keel/ui_host/win32_host.hpp"

#include <algorithm>
#include <array>
#include <cmath>
#include <cstdlib>
#include <iostream>
#include <set>
#include <source_location>
#include <string>
#include <string_view>
#include <vector>

#ifdef _WIN32
#include <windows.h>
#endif

namespace {

using namespace keel::ui;
using namespace keel::ui_host;
using namespace keel::view_backend;
using enum CodecId;

void check(bool condition, std::string_view message = "check failed",
           std::source_location at = std::source_location::current()) {
    if (condition) return;
    std::cerr << at.file_name() << ':' << at.line() << ": " << message << '\n';
    std::exit(EXIT_FAILURE);
}

bool approximately(float left, float right, float epsilon = 1e-4f) {
    return std::abs(left - right) <= epsilon;
}

bool same_rect(Rect left, Rect right) {
    return approximately(left.x, right.x) && approximately(left.y, right.y) &&
           approximately(left.w, right.w) && approximately(left.h, right.h);
}

Rect scaled_rect(Rect logical, uint32_t dpi) {
    const auto edge = [&](float value) {
        return std::round(value * static_cast<float>(dpi) /
                          static_cast<float>(kWin32BaseDpi));
    };
    const float left = edge(logical.x);
    const float top = edge(logical.y);
    const float right = edge(logical.x + logical.w);
    const float bottom = edge(logical.y + logical.h);
    return {left, top, right - left, bottom - top};
}

NodeSpec box(float width, float height) {
    NodeSpec node;
    node.style.width = width;
    node.style.height = height;
    return node;
}

std::vector<NodeId> children(const LayoutPipeline& layout, NodeId parent) {
    std::vector<NodeId> result;
    for (NodeId id = layout.node(parent).first_child; id != kNoNode;
         id = layout.node(id).next_sibling) {
        result.push_back(id);
    }
    return result;
}

void test_role_and_primitive_mapping() {
    struct RoleCase {
        Role role;
        std::string_view name;
        int32_t control_type;
        std::string_view control_name;
        uint8_t heading;
    };
    const std::array roles{
        RoleCase{Role::None, "None", 50033, "Pane", 0},
        RoleCase{Role::Group, "Group", 50026, "Group", 0},
        RoleCase{Role::Heading, "Heading", 50020, "Text", 1},
        RoleCase{Role::Text, "Text", 50020, "Text", 0},
        RoleCase{Role::Button, "Button", 50000, "Button", 0},
        RoleCase{Role::Link, "Link", 50005, "Hyperlink", 0},
        RoleCase{Role::Image, "Image", 50006, "Image", 0},
        RoleCase{Role::List, "List", 50008, "List", 0},
        RoleCase{Role::ListItem, "ListItem", 50007, "ListItem", 0},
        RoleCase{Role::Option, "Option", 50007, "ListItem", 0},
        RoleCase{Role::TextBox, "TextBox", 50004, "Edit", 0},
        RoleCase{Role::Dialog, "Dialog", 50032, "Window", 0},
        RoleCase{Role::Status, "Status", 50017, "StatusBar", 0},
    };
    for (const auto& expected : roles) {
        check(win32_role_name(expected.role) == expected.name,
              "portable role name diverged from SimWindow");
        const auto uia = win32_uia_role(expected.role);
        check(uia.control_type_id == expected.control_type,
              "incorrect UIA control type");
        check(uia.control_type == expected.control_name,
              "incorrect UIA control type name");
        check(uia.heading_level == expected.heading,
              "incorrect UIA heading level");
    }

    const std::array surfaces{
        std::pair{PrimitiveKind::View, Win32Surface::View},
        std::pair{PrimitiveKind::Text, Win32Surface::Text},
        std::pair{PrimitiveKind::Image, Win32Surface::Image},
        std::pair{PrimitiveKind::Scroll, Win32Surface::Scroll},
        std::pair{PrimitiveKind::VirtualList, Win32Surface::VirtualList},
        std::pair{PrimitiveKind::Input, Win32Surface::Input},
        std::pair{PrimitiveKind::Canvas, Win32Surface::Canvas},
        std::pair{PrimitiveKind::Overlay, Win32Surface::Overlay},
    };
    for (const auto& [primitive, expected] : surfaces) {
        check(win32_surface(primitive) == expected,
              "incorrect native primitive mapping");
        check(!win32_surface_name(expected).empty());
    }
    check(win32_surface_name(win32_surface(PrimitiveKind::Overlay)) == "Overlay");
}

void test_utf8_to_utf16() {
    const auto bmp = utf8_to_utf16("A\xE5\xAD\x97");
    check(bmp == u"A\u5b57");

    const auto supplementary = utf8_to_utf16("\xF0\x90\x90\x80");
    check(supplementary.size() == 2);
    check(supplementary[0] == u'\xD801' && supplementary[1] == u'\xDC00');

    const auto emoji = utf8_to_utf16("\xF0\x9F\x98\x80");
    check(emoji.size() == 2);
    check(emoji[0] == u'\xD83D' && emoji[1] == u'\xDE00');

    const auto truncated = utf8_to_utf16(std::string_view("\xF0\x90\x80", 3));
    check(truncated == u"\ufffd");

    const auto bad_continuation = utf8_to_utf16(std::string_view("\xE2\x28\xA1", 3));
    check(bad_continuation.size() == 3);
    check(bad_continuation[0] == u'\ufffd' &&
          bad_continuation[1] == u'(' &&
          bad_continuation[2] == u'\ufffd');

    const auto encoded_surrogate = utf8_to_utf16(std::string_view("\xED\xA0\x80", 3));
    check(encoded_surrogate == u"\ufffd");
}

KeelMountOp make_create(FrameArena& arena, NodeId id, NodeId parent, NodeId before,
                        uint32_t slot, PrimitiveKind primitive, Role role,
                        uint8_t boundary_flags, std::string_view name) {
    KeelMountOp op{};
    op.opcode = KEEL_MOUNT_CREATE_NODE;
    op.node_id = id;
    op.payload.create.placement = {parent, before};
    op.payload.create.structural_slot_id = slot;
    op.payload.create.primitive = static_cast<uint8_t>(primitive);
    op.payload.create.role = static_cast<uint8_t>(role);
    op.payload.create.boundary_flags = boundary_flags;
    op.payload.create.name = arena.copy_string(name);
    return op;
}

KeelMountOp make_bounds(NodeId id, Rect rect, float border_width = 0) {
    KeelMountOp op{};
    op.opcode = KEEL_MOUNT_SET_BOUNDS;
    op.node_id = id;
    op.payload.bounds = {rect, border_width};
    return op;
}

KeelMountOp make_paint(NodeId id, uint32_t bg, uint32_t backdrop = 0) {
    KeelMountOp op{};
    op.opcode = KEEL_MOUNT_SET_PAINT;
    op.node_id = id;
    op.payload.paint.bg = bg;
    op.payload.paint.backdrop = backdrop;
    op.payload.paint.radius = 6;
    return op;
}

KeelMountOp make_composite(NodeId id, float opacity) {
    KeelMountOp op{};
    op.opcode = KEEL_MOUNT_SET_COMPOSITE;
    op.node_id = id;
    op.payload.composite = {1, 0, 0, 1, 0, 0, opacity, 0, 0};
    return op;
}

void test_dispatch_all_ops_and_owned_text() {
    FrameArena arena(8192);
    arena.push(make_create(arena, 1, kNoNode, kNoNode, 10,
                           PrimitiveKind::View, Role::Group, 0, "Root"));
    arena.push(make_create(arena, 2, 1, kNoNode, 20,
                           PrimitiveKind::Text, Role::Text, 0, "ASCII name"));
    arena.push(make_create(arena, 3, 1, kNoNode, 30,
                           PrimitiveKind::View, Role::Group, 0, "Removed"));
    arena.push(make_bounds(2, {10, 20, 100, 50}, 2));
    arena.push(make_paint(2, 0xff112233,
                          static_cast<uint32_t>(WinBackdrop::Mica)));
    arena.push(make_composite(2, 0.8f));

    KeelMountOp text{};
    text.opcode = KEEL_MOUNT_SET_TEXT;
    text.node_id = 2;
    text.payload.text = {arena.copy_string("A\xF0\x90\x90\x80Z"), 7, 18};
    arena.push(text);

    KeelMountOp layer{};
    layer.opcode = KEEL_MOUNT_SET_REPAINT_LAYER;
    layer.node_id = 2;
    layer.payload.repaint_layer = 1;
    arena.push(layer);

    KeelMountOp move{};
    move.opcode = KEEL_MOUNT_MOVE_NODE;
    move.node_id = 3;
    move.payload.move = {1, 2};
    arena.push(move);

    KeelMountOp remove{};
    remove.opcode = KEEL_MOUNT_REMOVE_NODE;
    remove.node_id = 3;
    arena.push(remove);
    const auto sealed = arena.seal();
    std::vector<std::byte> bytes(sealed.bytes().begin(), sealed.bytes().end());

    Win32NativeHost host;
    host.apply(std::span<const std::byte>(bytes));
    // The adapter must own every decoded string, not point into the frame.
    std::fill(bytes.begin(), bytes.end(), std::byte{0x7f});

    const auto* root = host.node(1);
    const auto* text_node = host.node(2);
    check(root != nullptr && text_node != nullptr);
    check(host.node(3) == nullptr, "removed node was retained");
    check(root->children == std::vector<NodeId>{2});
    check(text_node->name == "ASCII name");
    check(text_node->name_utf16 == u"ASCII name");
    check(text_node->text == "A\xF0\x90\x90\x80Z");
    check(text_node->text_utf16.size() == 4);
    check(text_node->text_utf16[0] == u'A');
    check(text_node->text_utf16[1] == u'\xD801' &&
          text_node->text_utf16[2] == u'\xDC00');
    check(text_node->text_utf16[3] == u'Z');
    check(text_node->font_token == 7 && text_node->font_size == 18);
    check(text_node->bounds == Rect{10, 20, 100, 50});
    check(text_node->border_width == 2);
    check(approximately(text_node->composite.opacity, 0.8f));
    check(text_node->paint.bg == 0xff112233);
    check(text_node->repaint_layer && text_node->visual_id != 0);
    check(host.backdrop() == WinBackdrop::Mica);
    check(host.dwm_systembackdrop_type() == 2);
    check(host.last_frame().dirty_ops(DirtyTier::DIRTY_TREE) == 5);
    check(host.last_frame().dirty_ops(DirtyTier::DIRTY_LAYOUT) == 2);
    check(host.last_frame().dirty_ops(DirtyTier::DIRTY_PAINT) == 2);
    check(host.last_frame().dirty_ops(DirtyTier::DIRTY_COMPOSITE) == 1);
    check(host.last_frame().operations == 10);
    check(host.last_frame().visuals_added == 1);
    check(host.last_frame().text_updates == 1);
    check(host.last_frame().backdrop_changed);
    check(host.total_frames() == 1 && host.total_operations() == 10);

    check(host.visuals().size() == 1);
    check(host.visuals()[0].node_id == 2);
    check(host.visuals()[0].parent_visual_id == 0);
    check(host.visuals()[0].device_bounds == Rect{10, 20, 100, 50});
    check(host.visuals()[0].local_bounds == Rect{10, 20, 100, 50});
}

void test_all_primitives_dpi_and_accessibility() {
    struct PrimitiveCase {
        PrimitiveKind primitive;
        Role role;
        Win32Surface surface;
        std::string_view name;
        std::string_view text;
    };
    const std::array cases{
        PrimitiveCase{PrimitiveKind::View, Role::Group, Win32Surface::View,
                      "view", ""},
        PrimitiveCase{PrimitiveKind::Text, Role::Text, Win32Surface::Text,
                      "text", "Text \xE5\xAD\x97"},
        PrimitiveCase{PrimitiveKind::Image, Role::Image, Win32Surface::Image,
                      "image", ""},
        PrimitiveCase{PrimitiveKind::Scroll, Role::List, Win32Surface::Scroll,
                      "scroll", ""},
        PrimitiveCase{PrimitiveKind::VirtualList, Role::List,
                      Win32Surface::VirtualList, "virtual-list", ""},
        PrimitiveCase{PrimitiveKind::Input, Role::TextBox, Win32Surface::Input,
                      "input", "Input \xF0\x90\x90\x80"},
        PrimitiveCase{PrimitiveKind::Canvas, Role::Status, Win32Surface::Canvas,
                      "canvas", ""},
        PrimitiveCase{PrimitiveKind::Overlay, Role::Dialog, Win32Surface::Overlay,
                      "overlay", ""},
    };

    SimWindow sim({800, 600});
    NodeSpec root_spec;
    root_spec.role = Role::Group;
    root_spec.name = "Root";
    root_spec.style.width = 800;
    root_spec.style.height = 600;
    root_spec.style.direction = Direction::Row;
    root_spec.style.padding = Edges::all(10);
    root_spec.style.gap = 8;
    const auto root = sim.create_node(kNoNode, root_spec);

    std::array<NodeId, 8> ids{};
    for (size_t index = 0; index < cases.size(); ++index) {
        const auto& expected = cases[index];
        NodeSpec node = box(expected.primitive == PrimitiveKind::Overlay ? 40 : 85, 50);
        node.primitive = expected.primitive;
        node.role = expected.role;
        node.name = std::string(expected.name);
        node.text = std::string(expected.text);
        node.structural_slot_id = static_cast<uint32_t>(100 + index);
        node.style.repaint_boundary =
            expected.primitive == PrimitiveKind::View ||
            expected.primitive == PrimitiveKind::Image;
        if (expected.primitive == PrimitiveKind::Overlay) {
            node.style.overlay_x = 20;
            node.style.overlay_y = 100;
        }
        ids[index] = sim.create_node(root, std::move(node));
    }
    const auto batch = sim.commit();

    Win32NativeHost host;
    host.apply(batch);
    check(host.root() == root);
    check(host.root_ids() == std::vector<NodeId>{root});
    check(host.nodes().size() == 9);
    check(host.last_frame().dirty_ops(DirtyTier::DIRTY_TREE) != 0);
    check(host.last_frame().dirty_ops(DirtyTier::DIRTY_LAYOUT) != 0);
    check(host.last_frame().dirty_ops(DirtyTier::DIRTY_PAINT) != 0);
    check(host.last_frame().dirty_ops(DirtyTier::DIRTY_COMPOSITE) != 0);

    const auto verify = [&](NodeId id, const PrimitiveCase* expected) {
        const auto& live = sim.layout().node(id);
        const auto* received = host.node(id);
        check(received != nullptr, "SimWindow node missing from Win32 snapshot");
        check(received->primitive == live.primitive);
        check(received->role == live.role);
        check(received->name == live.name);
        check(received->text == live.text);
        check(received->bounds == live.bounds);
        check(same_rect(host.node(id)->physical_bounds, scaled_rect(live.bounds, 96)));
        if (expected != nullptr) {
            check(received->surface == expected->surface);
            check(received->uia == win32_uia_role(expected->role));
        }
    };
    verify(root, nullptr);
    for (size_t index = 0; index < cases.size(); ++index) {
        verify(ids[index], &cases[index]);
    }
    check(host.accessibility_tree_json() == sim.accessibility_tree_json(),
          "accessibility tree diverged from SimWindow");

    size_t expected_visuals = 0;
    std::set<uint32_t> visual_ids;
    for (const auto id : ids) {
        const auto& live = sim.layout().node(id);
        if ((live.boundary_flags & BOUNDARY_REPAINT_LAYER) != 0) {
            ++expected_visuals;
            check(host.node(id)->repaint_layer);
            check(host.node(id)->visual_id != 0);
            visual_ids.insert(host.node(id)->visual_id);
        }
    }
    check(host.visuals().size() == expected_visuals);
    check(visual_ids.size() == expected_visuals);
    for (const auto& visual : host.visuals()) {
        check(visual_ids.contains(visual.id));
        check(host.node(visual.node_id) != nullptr);
        check(host.node(visual.node_id)->visual_id == visual.id);
        check(same_rect(visual.device_bounds, host.node(visual.node_id)->physical_bounds));
    }

    host.set_dpi(144);
    check(host.dpi() == 144 && approximately(host.dpi_scale(), 1.5f));
    check(approximately(host.logical_to_physical(3.5f), 5.0f));
    check(approximately(host.physical_to_logical(150.0f), 100.0f));
    check(host.node(root)->bounds == sim.layout().node(root).bounds);
    check(host.node(root)->physical_bounds == Rect{0, 0, 1200, 900});
    for (const auto id : ids) {
        check(host.node(id)->bounds == sim.layout().node(id).bounds);
        check(same_rect(host.node(id)->physical_bounds,
                        scaled_rect(host.node(id)->world_bounds, 144)));
    }
    for (const auto& visual : host.visuals()) {
        check(same_rect(visual.device_bounds,
                        host.node(visual.node_id)->physical_bounds));
    }

    host.set_dpi(192);
    check(host.dpi() == 192 && approximately(host.dpi_scale(), 2.0f));
    check(host.node(root)->physical_bounds == Rect{0, 0, 1600, 1200});
    check(host.node(ids[0])->physical_bounds ==
          scaled_rect(host.node(ids[0])->world_bounds, 192));
    check(approximately(host.logical_to_physical(3.5f), 7.0f));

    auto root_style = sim.layout().node(root).style;
    root_style.paint.backdrop = static_cast<uint32_t>(WinBackdrop::Mica);
    sim.set_style(root, root_style);
    host.apply(sim.commit());
    check(host.backdrop() == WinBackdrop::Mica);
    check(host.dwm_systembackdrop_type() == 2);
    check(host.last_frame().backdrop_changed);

    root_style.paint.backdrop = static_cast<uint32_t>(WinBackdrop::MicaAlt);
    sim.set_style(root, root_style);
    host.apply(sim.commit());
    check(host.backdrop() == WinBackdrop::MicaAlt);
    check(host.dwm_systembackdrop_type() == 4);
    check(win_backdrop_name(host.backdrop()) == "MicaAlt");

    host.set_backdrop(WinBackdrop::Acrylic);
    check(host.backdrop() == WinBackdrop::Acrylic);
    check(host.dwm_systembackdrop_type() == 3);
}

void test_visual_hierarchy_and_removal() {
    SimWindow sim({400, 300});
    NodeSpec root_spec = box(400, 300);
    root_spec.role = Role::Group;
    root_spec.name = "Root";
    root_spec.style.repaint_boundary = true;
    const auto root = sim.create_node(kNoNode, root_spec);

    NodeSpec panel_spec = box(200, 100);
    panel_spec.role = Role::Group;
    panel_spec.name = "Panel";
    panel_spec.style.repaint_boundary = true;
    const auto panel = sim.create_node(root, panel_spec);
    NodeSpec inner_spec = box(50, 20);
    inner_spec.primitive = PrimitiveKind::Text;
    inner_spec.role = Role::Text;
    inner_spec.name = "Inner";
    inner_spec.text = "inside";
    const auto inner = sim.create_node(panel, inner_spec);
    Win32NativeHost host;
    host.apply(sim.commit());
    check(host.visuals().size() == 2);
    check(host.node(root)->visual_id != 0);
    check(host.node(panel)->visual_id != 0);
    check(host.node(inner)->visual_id == 0);

    const auto root_visual = std::find_if(
        host.visuals().begin(), host.visuals().end(),
        [&](const Win32CompositionVisual& visual) { return visual.node_id == root; });
    const auto panel_visual = std::find_if(
        host.visuals().begin(), host.visuals().end(),
        [&](const Win32CompositionVisual& visual) { return visual.node_id == panel; });
    check(root_visual != host.visuals().end());
    check(panel_visual != host.visuals().end());
    check(root_visual->parent_visual_id == 0);
    check(panel_visual->parent_visual_id == host.node(root)->visual_id);
    check(panel_visual->local_bounds.x ==
          host.node(panel)->physical_bounds.x -
              host.node(root)->physical_bounds.x);
    check(panel_visual->local_bounds.y ==
          host.node(panel)->physical_bounds.y -
              host.node(root)->physical_bounds.y);

    host.set_dpi(144);
    check(host.visuals().size() == 2);
    check(host.node(panel)->visual_id != 0);
    for (const auto& visual : host.visuals()) {
        check(same_rect(visual.device_bounds,
                        host.node(visual.node_id)->physical_bounds));
    }

    sim.remove_node(panel);
    host.apply(sim.commit());
    check(host.node(panel) == nullptr);
    check(host.node(inner) == nullptr);
    check(host.visuals().size() == 1);
    check(host.visuals()[0].node_id == root);
    check(host.last_frame().visuals_removed >= 1);
}

void test_keyed_reorder_and_removal() {
    SimWindow sim({300, 200});
    NodeSpec root_spec;
    root_spec.role = Role::Group;
    root_spec.name = "List";
    const auto root = sim.create_node(kNoNode, root_spec);

    std::array<NodeId, 4> rows{};
    const std::array names{"A", "B", "C", "D"};
    for (size_t index = 0; index < rows.size(); ++index) {
        NodeSpec row = box(300, 20);
        row.role = Role::Option;
        row.name = names[index];
        row.structural_slot_id = static_cast<uint32_t>(1000 + index);
        row.style.repaint_boundary = index == 1;
        rows[index] = sim.create_node(root, std::move(row));
    }
    NodeSpec detail = box(100, 20);
    detail.primitive = PrimitiveKind::Text;
    detail.role = Role::Text;
    detail.name = "B detail";
    detail.text = "detail";
    const auto detail_id = sim.create_node(rows[1], detail);

    Win32NativeHost host;
    host.apply(sim.commit());
    check(host.node(rows[1])->children == std::vector<NodeId>{detail_id});

    const std::vector<NodeId> order{rows[3], rows[1], rows[0], rows[2]};
    sim.reorder_children(root, order);
    auto batch = sim.commit();
    host.apply(batch);
    check(host.last_frame().dirty_ops(DirtyTier::DIRTY_TREE) > 0);
    check(host.node(root)->children == order);
    check(host.node(rows[1])->children == std::vector<NodeId>{detail_id});
    check(host.node(rows[1])->name == "B");
    check(host.accessibility_tree_json() == sim.accessibility_tree_json());

    sim.remove_node(rows[1]);
    batch = sim.commit();
    host.apply(batch);
    const std::vector<NodeId> remaining{rows[3], rows[0], rows[2]};
    check(host.node(root)->children == remaining);
    check(host.node(rows[1]) == nullptr);
    check(host.node(detail_id) == nullptr);
    check(host.last_frame().dirty_ops(DirtyTier::DIRTY_TREE) > 0);
    check(host.last_frame().visuals_removed >= 1);
    check(host.accessibility_tree_json() == sim.accessibility_tree_json());
    check(children(sim.layout(), root) == remaining);
}

void test_spring_and_host_animation() {
    Win32Spring spring{0, 0, 1, 220, 26};
    uint32_t steps = 0;
    while (!step_win32_spring(spring, kWin32FrameSeconds)) {
        ++steps;
        check(steps < 240, "spring did not settle in two seconds");
    }
    ++steps;
    check(steps <= 120, "spring missed the 120Hz one-second budget");
    check(spring.value == 1 && spring.velocity == 0);

    SimWindow sim({100, 100});
    NodeSpec root_spec;
    root_spec.role = Role::Group;
    const auto root = sim.create_node(kNoNode, root_spec);
    NodeSpec panel = box(100, 100);
    panel.style.repaint_boundary = true;
    const auto panel_id = sim.create_node(root, panel);
    Win32NativeHost host;
    host.apply(sim.commit());
    check(host.node(panel_id)->visual_id != 0);
    check(approximately(host.node(panel_id)->composite.opacity, 1.0f));

    host.animate(panel_id, PropertyId::Opacity, 0.25f);
    check(host.transitions().size() == 1);
    check(host.transitions()[0].spring.value == 1);
    check(host.transitions()[0].spring.target == 0.25f);
    const size_t active = host.step_animations(120);
    check(active == 0, "host spring remained active after one second");
    check(approximately(host.node(panel_id)->composite.opacity, 0.25f));
    check(host.transitions()[0].spring.settled());
    check(approximately(host.visuals()[0].opacity, 0.25f));

    host.animate(panel_id, PropertyId::Opacity, 1.0f);
    check(host.transitions()[0].spring.value == 0.25f);
    check(host.step_animations(120) == 0);
    check(approximately(host.node(panel_id)->composite.opacity, 1.0f));
    host.clear_animations();
    check(host.transitions().empty());
}

#ifdef _WIN32
void test_repaint_layer_pixels() {
    Win32NativeHost host({.width = 100, .height = 80});
    check(host.create_window(), "could not create Win32 render test window");
    host.set_dpi(kWin32BaseDpi);
    HWND window = static_cast<HWND>(host.native_window_handle());

    RECT client{};
    check(GetClientRect(window, &client) != 0);
    check(client.right >= 96 && client.bottom >= 72);
    BITMAPINFO info{};
    info.bmiHeader.biSize = sizeof(info.bmiHeader);
    info.bmiHeader.biWidth = client.right;
    info.bmiHeader.biHeight = -client.bottom;
    info.bmiHeader.biPlanes = 1;
    info.bmiHeader.biBitCount = 32;
    info.bmiHeader.biCompression = BI_RGB;
    void* bitmap_data = nullptr;
    HBITMAP bitmap = CreateDIBSection(nullptr, &info, DIB_RGB_COLORS, &bitmap_data, nullptr, 0);
    HDC dc = CreateCompatibleDC(nullptr);
    check(bitmap != nullptr && bitmap_data != nullptr && dc != nullptr);
    HGDIOBJ previous = SelectObject(dc, bitmap);
    check(previous != nullptr && previous != HGDI_ERROR);

    FrameArena arena(4096);
    const auto add_view = [&](NodeId id, NodeId parent, Rect bounds, uint32_t color,
                              uint8_t flags = 0) {
        arena.push(make_create(arena, id, parent, kNoNode, id,
                               PrimitiveKind::View, Role::Group, flags, ""));
        arena.push(make_bounds(id, bounds));
        auto paint = make_paint(id, color);
        paint.payload.paint.radius = 0;
        arena.push(paint);
    };
    add_view(1, kNoNode, {0, 0, 100, 80}, 0x0000ffff);
    add_view(2, 1, {10, 10, 20, 20}, 0xff0000ff, BOUNDARY_REPAINT_LAYER);
    add_view(3, 2, {0, 0, 10, 10}, 0x00ff00ff);
    add_view(4, 1, {72, 36, 12, 12}, 0x00ff0080);
    host.apply(arena.seal());

    const auto render = [&] {
        SendMessageW(window, WM_PRINTCLIENT, reinterpret_cast<WPARAM>(dc), PRF_CLIENT);
        GdiFlush();
    };
    const auto pixel = [&](int x, int y) {
        return static_cast<const uint32_t*>(bitmap_data)[y * client.right + x] & 0x00ffffffu;
    };
    const auto composite = [&](float opacity) {
        FrameArena update(1024);
        auto op = make_composite(2, opacity);
        op.payload.composite.tx = 32;
        op.payload.composite.ty = 24;
        update.push(op);
        host.apply(update.seal());
        render();
    };

    render();
    check(pixel(14, 14) == 0x00ff00, "child was not rendered at its original position");
    composite(0);
    check(host.visuals()[0].opacity == 0);
    check(pixel(14, 14) == 0x0000ff && pixel(46, 38) == 0x0000ff,
          "zero opacity left pixels at the original or translated position");
    composite(1);
    check(pixel(14, 14) == 0x0000ff && pixel(46, 38) == 0x00ff00,
          "translation did not move the repaint subtree");
    composite(128.0f / 255.0f);
    check(pixel(46, 38) == pixel(76, 40),
          "overlapping primitives did not blend as one group");

    SelectObject(dc, previous);
    DeleteDC(dc);
    DeleteObject(bitmap);
}
#endif

void test_empty_frames() {
    Win32NativeHost host;
    host.apply(MountBatch{});
    host.apply(std::span<const std::byte>{});
    check(host.total_frames() == 0 && host.total_operations() == 0);
    check(host.root() == kNoNode);
    check(host.accessibility_tree_json() == "null");
}

} // namespace

int main() {
    constexpr auto color = keel::ui::rgba8_from_rrggbbaa(0x1258b980);
    static_assert(color.r == 0x12 && color.g == 0x58 &&
                  color.b == 0xb9 && color.a == 0x80);
    test_role_and_primitive_mapping();
    test_utf8_to_utf16();
    test_dispatch_all_ops_and_owned_text();
    test_all_primitives_dpi_and_accessibility();
    test_visual_hierarchy_and_removal();
    test_keyed_reorder_and_removal();
    test_spring_and_host_animation();
    test_empty_frames();
#ifdef _WIN32
    test_repaint_layer_pixels();
#endif
    std::cout << "test_ui_host_win32: PASS\n";
    return EXIT_SUCCESS;
}
