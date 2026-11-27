#include "keel/ui/paint_color.hpp"
#include "keel/ui/sim_window.hpp"
#include "keel/ui_host/gtk4_host.hpp"

#include <algorithm>
#include <array>
#include <chrono>
#include <cmath>
#include <cstdlib>
#include <iostream>
#include <source_location>
#include <span>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

#if defined(KEEL_HAVE_GTK4)
#include <gtk/gtk.h>
#endif

namespace {

using namespace keel::ui;
using namespace keel::ui_host;
using namespace keel::view_backend;
using enum CodecId;
using enum DirtyTier;
using enum MountOpcode;
using enum PrimitiveKind;

void check(bool condition, std::string_view message = "check failed",
           std::source_location at = std::source_location::current()) {
    if (condition) return;
    std::cerr << at.file_name() << ':' << at.line() << ": " << message << '\n';
    std::exit(EXIT_FAILURE);
}

bool close(float left, float right, float epsilon = 0.0001f) {
    return std::abs(left - right) <= epsilon;
}

std::vector<NodeId> children(const LayoutPipeline& layout, NodeId parent) {
    std::vector<NodeId> result;
    for (NodeId id = layout.node(parent).first_child; id != kNoNode;
         id = layout.node(id).next_sibling) {
        result.push_back(id);
    }
    return result;
}

void check_tree_parity(const Gtk4NativeHost& host, const LayoutPipeline& layout, NodeId id) {
    const auto& expected = layout.node(id);
    const auto& actual = host.node(id);
    check(actual.id == id, "host node ID mismatch");
    check(actual.parent == expected.parent, "host parent mismatch");
    check(actual.primitive == expected.primitive, "host primitive mismatch");
    check(actual.role == expected.role, "host role mismatch");
    check(actual.name == expected.name, "host accessible name mismatch");
    check(actual.text == expected.text, "host text mismatch");
    check(actual.bounds == expected.bounds, "host bounds mismatch");
    check(actual.border_width == expected.style.border_width, "host border width mismatch");
    check(actual.boundary_flags == expected.boundary_flags, "host boundary flags mismatch");
    check(actual.repaint_boundary ==
              ((expected.boundary_flags & BOUNDARY_REPAINT_LAYER) != 0),
          "host repaint boundary mismatch");
    const auto expected_children = children(layout, id);
    check(actual.children == expected_children, "host child order mismatch");
    for (const NodeId child : expected_children) check_tree_parity(host, layout, child);
}

NodeSpec box(float width, float height, Role role = Role::None, std::string name = {}) {
    NodeSpec spec;
    spec.style.width = width;
    spec.style.height = height;
    spec.role = role;
    spec.name = std::move(name);
    return spec;
}

NodeSpec primitive_box(PrimitiveKind primitive, float width, float height,
                       Role role = Role::None, std::string name = {}) {
    NodeSpec spec = box(width, height, role, std::move(name));
    spec.primitive = primitive;
    return spec;
}

constexpr std::array<Role, 13> all_roles{
    Role::None, Role::Group, Role::Heading, Role::Text, Role::Button, Role::Link,
    Role::Image, Role::List, Role::ListItem, Role::Option, Role::TextBox, Role::Dialog,
    Role::Status,
};

#if defined(KEEL_HAVE_GTK4)
template <class Predicate>
bool render_tree_contains(GskRenderNode* node, const Predicate& matches) {
    if (!node) return false;
    if (matches(node)) return true;
    switch (gsk_render_node_get_node_type(node)) {
    case GSK_CONTAINER_NODE:
        for (guint i = 0; i < gsk_container_node_get_n_children(node); ++i) {
            if (render_tree_contains(gsk_container_node_get_child(node, i), matches)) return true;
        }
        return false;
    case GSK_TRANSFORM_NODE:
        return render_tree_contains(gsk_transform_node_get_child(node), matches);
    case GSK_ROUNDED_CLIP_NODE:
        return render_tree_contains(gsk_rounded_clip_node_get_child(node), matches);
    case GSK_CLIP_NODE:
        return render_tree_contains(gsk_clip_node_get_child(node), matches);
    case GSK_OPACITY_NODE:
        return render_tree_contains(gsk_opacity_node_get_child(node), matches);
    default:
        return false;
    }
}

void check_native_paint_and_repaint_layer(Gtk4NativeHost& host, NodeId view) {
    host.present_native();
    GtkWidget* widget = host.native_widget(view);
    GtkWidget* mount = gtk_widget_get_parent(widget);
    const auto snapshot_view = [&] {
        gtk_test_widget_wait_for_draw(mount);
        GtkSnapshot* snapshot = gtk_snapshot_new();
        gtk_widget_snapshot_child(gtk_widget_get_parent(mount), mount, snapshot);
        return gtk_snapshot_free_to_node(snapshot);
    };
    const auto has_color = [](GskRenderNode* contents, const GdkRGBA& expected) {
        return render_tree_contains(contents, [&](GskRenderNode* node) {
            if (gsk_render_node_get_node_type(node) != GSK_COLOR_NODE) return false;
            const auto& color = *gsk_color_node_get_color(node);
            return close(color.red, expected.red) && close(color.green, expected.green) &&
                   close(color.blue, expected.blue) && close(color.alpha, expected.alpha);
        });
    };
    const auto set_paint = [&](uint32_t bg, bool set_bounds) {
        FrameArena batch(1024);
        if (set_bounds) {
            KeelMountOp bounds{};
            bounds.opcode = KEEL_MOUNT_SET_BOUNDS;
            bounds.node_id = view;
            bounds.payload.bounds = {host.node(view).bounds, 2};
            batch.push(bounds);
        }
        KeelMountOp paint{};
        paint.opcode = KEEL_MOUNT_SET_PAINT;
        paint.node_id = view;
        paint.payload.paint = {.bg = bg, .color = 0, .border_color = 0xe7c44bff,
                               .shadow = 2, .backdrop = 0, .radius = 9};
        batch.push(paint);
        host.apply(batch.seal());
    };
    const auto set_boundary = [&](bool enabled) {
        FrameArena batch(1024);
        KeelMountOp op{};
        op.opcode = KEEL_MOUNT_SET_REPAINT_LAYER;
        op.node_id = view;
        op.payload.repaint_layer = enabled;
        batch.push(op);
        host.apply(batch.seal());
    };

    const GdkRGBA initial_color{0x12 / 255.0f, 0x58 / 255.0f, 0xb9 / 255.0f, 0x80 / 255.0f};
    const GdkRGBA updated_color{0xd2 / 255.0f, 0x5c / 255.0f, 0x16 / 255.0f, 1};
    auto* before = snapshot_view();
    check(!has_color(before, updated_color), "view already had the updated background");
    if (before) gsk_render_node_unref(before);

    set_paint(0xd25c16ff, true);
    auto* painted = snapshot_view();
    check(has_color(painted, updated_color), "GTK CSS did not render the updated background");
    check(render_tree_contains(painted, [](GskRenderNode* node) {
        return gsk_render_node_get_node_type(node) == GSK_BORDER_NODE &&
               close(gsk_border_node_get_widths(node)[0], 2) &&
               close(gsk_border_node_get_outline(node)->corner[0].width, 9);
    }), "GTK CSS did not render the requested border and radius");
    check(render_tree_contains(painted, [](GskRenderNode* node) {
        return gsk_render_node_get_node_type(node) == GSK_OUTSET_SHADOW_NODE;
    }), "GTK CSS did not render the box shadow");
    gsk_render_node_unref(painted);

    set_boundary(true);
    auto* snapshot = snapshot_view();
    auto* retained = host.native_render_node(view);
    check(retained && render_tree_contains(snapshot, [&](GskRenderNode* node) {
        return node == retained;
    }), "the retained repaint node was absent from the emitted GTK snapshot");
    gsk_render_node_unref(snapshot);

    set_paint(0x1258b980, false);
    snapshot = snapshot_view();
    retained = host.native_render_node(view);
    check(retained && has_color(retained, initial_color) && !has_color(retained, updated_color) &&
              render_tree_contains(snapshot, [&](GskRenderNode* node) { return node == retained; }),
          "SetPaint did not update the attached repaint snapshot");
    gsk_render_node_unref(snapshot);

    set_boundary(false);
    check(host.native_render_node(view) == nullptr &&
              gtk_widget_get_parent(widget) == mount && host.native_widget(view) == widget,
          "disabling the layer did not clear its snapshot while preserving the widget");
    snapshot = snapshot_view();
    check(has_color(snapshot, initial_color), "paint disappeared when disabling the layer");
    gsk_render_node_unref(snapshot);
}
#endif

void test_all_primitives_and_parity() {
    SimWindow sim({800, 1200});
    NodeSpec root_spec;
    root_spec.role = Role::Group;
    root_spec.name = "native root";
    const NodeId root = sim.create_node(kNoNode, std::move(root_spec));

    const NodeId view = sim.create_node(
        root, primitive_box(View, 320, 72, Role::Group, "toolbar"));
    auto text_spec = primitive_box(Text, 220, 44, Role::Heading, "heading");
    text_spec.text = "Orders 世界";
    const NodeId text = sim.create_node(root, std::move(text_spec));
    const NodeId image = sim.create_node(
        root, primitive_box(Image, 64, 64, Role::Image, "orders icon"));
    const NodeId scroll = sim.create_node(
        root, primitive_box(Scroll, 260, 120, Role::List, "orders list"));
    const NodeId virtual_list = sim.create_node(
        root, primitive_box(VirtualList, 260, 120, Role::List, "virtual orders"));
    auto input_spec = primitive_box(Input, 240, 36, Role::TextBox, "filter");
    input_spec.text = "paid";
    const NodeId input = sim.create_node(root, std::move(input_spec));
    auto canvas_spec = primitive_box(Canvas, 120, 90, Role::None, "sparkline");
    canvas_spec.style.repaint_boundary = true;
    const NodeId canvas = sim.create_node(root, std::move(canvas_spec));
    auto overlay_spec = primitive_box(Overlay, 160, 100, Role::Dialog, "dialog");
    overlay_spec.style.overlay_x = 32;
    overlay_spec.style.overlay_y = 24;
    const NodeId overlay = sim.create_node(root, std::move(overlay_spec));
    (void)sim.commit();

    Gtk4NativeHost host({800, 1200});
#if defined(KEEL_HAVE_GTK4)
    std::string native_error;
    const bool native_started = host.initialize_native(&native_error);
#endif
    host.apply_mount_batch(sim.last_batch());
    check(host.root() == root, "host root mismatch");
    check(host.node_count() == 9, "host node count mismatch");
    check_tree_parity(host, sim.layout(), root);
    check(host.accessibility_tree_json() == sim.accessibility_tree_json(),
          "accessibility tree parity");

    std::array<bool, 8> seen{};
    for (const NodeId id : host.preorder()) {
        const auto primitive = host.node(id).primitive;
        const auto index = static_cast<size_t>(primitive);
        check(index < seen.size(), "unknown primitive in host replay");
        seen[index] = true;
        check(accessible_role_name(accessible_role_for(host.node(id).role)) ==
                  accessible_role_name(static_cast<AccessibleRole>(host.node(id).role)),
              "accessibility role mapping mismatch");
    }
    check(std::all_of(seen.begin(), seen.end(), [](bool value) { return value; }),
          "host did not materialize all eight primitives");
    check(host.node(text).text_measurement.width > 0 &&
              host.node(text).text_measurement.height > 0,
          "portable Pango mirror measurement is empty");
    check(host.node(input).text_measurement.width > 0,
          "input text measurement is empty");
    check(host.node(image).primitive == Image && host.node(scroll).primitive == Scroll &&
              host.node(virtual_list).primitive == VirtualList &&
              host.node(canvas).primitive == Canvas && host.node(overlay).primitive == Overlay,
          "not all primitive IDs replayed");

    host.set_linux_props(view, {"  order-toolbar \t"});
    check(host.gtk_css_class(view) == "order-toolbar", "CSS class was not trimmed");
    LinuxProps owned_props{"accent-card"};
    host.set_linux_props(view, owned_props);
    std::fill(owned_props.gtk_css_class.begin(), owned_props.gtk_css_class.end(), 'x');
    check(host.gtk_css_class(view) == "accent-card", "LinuxProps string must be owned");
    host.set_linux_props(view, {"secondary-panel"});
    check(host.gtk_css_class(view) == "secondary-panel", "CSS class replacement failed");
    bool rejected = false;
    try {
        host.set_linux_props(view, {"bad class; color: red"});
    } catch (const std::invalid_argument&) {
        rejected = true;
    }
    check(rejected && host.gtk_css_class(view) == "secondary-panel",
          "unsafe CSS class was accepted or mutated");
    host.set_linux_props(view, {});
    check(host.gtk_css_class(view).empty(), "empty LinuxProps did not clear the class");
    host.set_linux_props(view, {"order-toolbar"});
    check(host.stats().css_updates == 5, "CSS update accounting");

    auto probe_spec = primitive_box(Text, 100, 20, Role::Status, "probe");
    probe_spec.text = "owned";
    const NodeId probe = sim.create_node(root, std::move(probe_spec));
    (void)sim.commit();
    host.apply_mount_batch(sim.last_batch());
    sim.set_text(probe, "changed after mount");
    (void)sim.commit();
    host.apply_mount_batch(sim.last_batch());
    (void)sim.commit();
    check(host.node(probe).text == "changed after mount",
          "host text retained a MountBatch pointer");
    check(host.node(root).name == "native root",
          "host accessible name retained a MountBatch pointer");
    check(host.accessibility_tree_json() == sim.accessibility_tree_json(),
          "accessibility parity after text mutation");

    for (const Role role : all_roles) {
        const auto mapped = accessible_role_for(role);
        check(accessible_role_name(mapped) == accessible_role_name(static_cast<AccessibleRole>(role)),
              "role table order changed");
        check(!atspi_role_name(mapped).empty(), "missing AT-SPI role name");
    }
    check(primitive_name(View) == "View" && primitive_name(Overlay) == "Overlay",
          "primitive labels");
    check(!sanitize_gtk_css_class("9starts-with-digit") &&
              !sanitize_gtk_css_class("not valid") &&
              !sanitize_gtk_css_class(std::string(65, 'a')),
          "CSS sanitizer accepted an unsafe identifier");
    check(sanitize_gtk_css_class(" _valid-class_9 ") == std::string("_valid-class_9"),
          "CSS sanitizer rejected a valid identifier");

#if defined(KEEL_HAVE_GTK4)
    if (native_started) {
        check(host.native_ready(), "native GTK4 host did not become ready");
        check(host.native_window() != nullptr && host.native_root() != nullptr,
              "native window/root missing");
        check(GTK_IS_BOX(gtk_widget_get_first_child(host.native_window())),
              "native window must contain a GtkBox");
        check(GTK_IS_FIXED(host.native_root()), "native root must be a GtkFixed");
        check(GTK_IS_FIXED(host.native_widget(view)), "View must map to GtkFixed");
        check(GTK_IS_LABEL(host.native_widget(text)), "Text must map to GtkLabel");
        check(GTK_IS_PICTURE(host.native_widget(image)), "Image must map to GtkPicture");
        check(GTK_IS_SCROLLED_WINDOW(host.native_widget(scroll)),
              "Scroll must map to GtkScrolledWindow");
        check(GTK_IS_SCROLLED_WINDOW(host.native_widget(virtual_list)),
              "VirtualList must map to GtkScrolledWindow");
        check(GTK_IS_ENTRY(host.native_widget(input)), "Input must map to GtkEntry");
        check(GTK_IS_DRAWING_AREA(host.native_widget(canvas)),
              "Canvas must map to GtkDrawingArea");
        check(GTK_IS_OVERLAY(host.native_widget(overlay)), "Overlay must map to GtkOverlay");
        check(host.native_accessible_role(text) == GTK_ACCESSIBLE_ROLE_HEADING,
              "GTK accessible heading role mismatch");
        check(host.native_accessible_role(overlay) == GTK_ACCESSIBLE_ROLE_DIALOG,
              "GTK accessible dialog role mismatch");
        check(gtk_accessible_get_accessible_role(GTK_ACCESSIBLE(host.native_widget(text))) ==
                  GTK_ACCESSIBLE_ROLE_HEADING,
              "GTK widget accessible role was not applied");
        check(gtk_accessible_get_accessible_role(GTK_ACCESSIBLE(host.native_widget(canvas))) ==
                  GTK_ACCESSIBLE_ROLE_NONE,
              "GTK widget role-none parity");
        check(host.native_text_measurement(text).width > 0,
              "Pango native text measurement is empty");
        check(gtk_widget_has_css_class(host.native_widget(view), "order-toolbar"),
              "LinuxProps CSS class was not applied");
        host.set_linux_props(view, {"secondary-panel"});
        check(!gtk_widget_has_css_class(host.native_widget(view), "order-toolbar") &&
                  gtk_widget_has_css_class(host.native_widget(view), "secondary-panel"),
              "LinuxProps CSS replacement did not update the GTK widget");
        host.set_linux_props(view, {"order-toolbar"});
        auto* entry = GTK_EDITABLE(host.native_widget(input));
        gtk_editable_set_text(entry, "live user input");
        gtk_editable_set_position(entry, 5);
        int parent_changes = 0;
        auto* entry_mount = gtk_widget_get_parent(GTK_WIDGET(entry));
        const auto handler = g_signal_connect(entry_mount, "notify::parent", G_CALLBACK(+[](
            GObject*, GParamSpec*, gpointer count) { ++*static_cast<int*>(count); }),
            &parent_changes);

        FrameArena paint_batch(1024);
        KeelMountOp paint{};
        paint.opcode = KEEL_MOUNT_SET_PAINT;
        paint.node_id = view;
        paint.payload.paint.bg = 0x1258b980;
        paint_batch.push(paint);
        host.apply(paint_batch.seal());

        FrameArena bounds_batch(1024);
        KeelMountOp bounds{};
        bounds.opcode = KEEL_MOUNT_SET_BOUNDS;
        bounds.node_id = input;
        bounds.payload.bounds = {{12, 26, 260, 36}, 0};
        bounds_batch.push(bounds);
        host.apply(bounds_batch.seal());

        auto* parent = GTK_FIXED(gtk_widget_get_parent(entry_mount));
        auto* placement = gtk_fixed_get_child_transform(parent, entry_mount);
        float x = 0, y = 0;
        gsk_transform_to_translate(placement, &x, &y);
        check(close(x, 12) && close(y, 26), "bounds update did not move the GtkEntry");
        check(std::string_view(gtk_editable_get_text(entry)) == "live user input" &&
                  gtk_editable_get_position(entry) == 5 && parent_changes == 0,
              "paint or bounds update disturbed the live GtkEntry");
        g_signal_handler_disconnect(entry_mount, handler);

        FrameArena text_batch(1024);
        KeelMountOp set_text{};
        set_text.opcode = KEEL_MOUNT_SET_TEXT;
        set_text.node_id = input;
        set_text.payload.text = {text_batch.copy_string("from model"), 0, 14};
        text_batch.push(set_text);
        host.apply(text_batch.seal());
        check(std::string_view(gtk_editable_get_text(entry)) == "from model",
              "SetText did not update the GtkEntry");
        const auto update_composite = [&](NodeId id, const Composite& composite) {
            FrameArena batch(1024);
            KeelMountOp op{};
            op.opcode = KEEL_MOUNT_SET_COMPOSITE;
            op.node_id = id;
            op.payload.composite = composite;
            batch.push(op);
            host.apply(batch.seal());
        };

        const auto check_transform = [&](const Composite& expected) {
            graphene_matrix_t matrix;
            auto* transform = gtk_fixed_get_child_transform(parent, entry_mount);
            gsk_transform_to_matrix(transform, &matrix);
            double a = 0, b = 0, c = 0, d = 0, tx = 0, ty = 0;
            check(graphene_matrix_to_2d(&matrix, &a, &b, &c, &d, &tx, &ty),
                  "GtkEntry child transform was not affine");
            check(close(a, expected.a) && close(b, expected.b) &&
                      close(c, expected.c) && close(d, expected.d) &&
                      close(tx, 12 + expected.tx) && close(ty, 26 + expected.ty),
                  "GtkEntry child transform did not match the presented composite");
        };
        const auto initial = host.presented_composite(input);
        check_transform(initial);
        const Composite target{1.5f, 0.25f, -0.5f, 0.75f, 30, 15, 1, 0, 0};
        update_composite(input, target);
        check_transform(host.presented_composite(input));
        host.advance_frame_clock(std::chrono::milliseconds(100));
        const auto animated = host.presented_composite(input);
        check(animated.tx > initial.tx && animated.tx < target.tx,
              "GtkEntry translation spring did not advance");
        check_transform(animated);
        host.step_frame_clock();
        check_transform(host.presented_composite(input));

        const Composite identity{1, 0, 0, 1, 0, 0, 1, 0, 0};
        update_composite(input, identity);
        host.advance_frame_clock(std::chrono::seconds(3));
        check_transform(identity);
        auto* root_mount = gtk_widget_get_parent(host.native_widget(root));
        update_composite(root, target);
        host.advance_frame_clock(std::chrono::seconds(3));
        check(gtk_fixed_get_child_transform(GTK_FIXED(host.native_root()), root_mount) != nullptr,
              "root transform was not applied");
        update_composite(root, identity);
        host.advance_frame_clock(std::chrono::seconds(3));
        check(gtk_fixed_get_child_transform(GTK_FIXED(host.native_root()), root_mount) == nullptr,
              "identity transform was not cleared");
        check_native_paint_and_repaint_layer(host, view);
        host.shutdown_native();
    } else {
        std::cout << "GTK4 native widgets skipped: " << native_error << '\n';
    }
#endif
}

void test_owned_batch_memory() {
    FrameArena arena(4096);
    KeelMountOp create{};
    create.opcode = KEEL_MOUNT_CREATE_NODE;
    create.node_id = 41;
    create.payload.create = {
        {kNoNode, kNoNode}, 7, static_cast<uint8_t>(Text), static_cast<uint8_t>(Role::Heading),
        0, 0, arena.copy_string("owned accessible name"),
    };
    arena.push(create);

    KeelMountOp bounds{};
    bounds.opcode = KEEL_MOUNT_SET_BOUNDS;
    bounds.node_id = 41;
    bounds.payload.bounds = {{0, 0, 180, 40}, 0};
    arena.push(bounds);

    KeelMountOp text{};
    text.opcode = KEEL_MOUNT_SET_TEXT;
    text.node_id = 41;
    text.payload.text = {arena.copy_string("owned text payload"), 2, 18};
    arena.push(text);

    KeelMountOp composite{};
    composite.opcode = KEEL_MOUNT_SET_COMPOSITE;
    composite.node_id = 41;
    composite.payload.composite = {1, 0, 0, 1, 0, 0, 0.75f, 0, 0};
    arena.push(composite);

    Gtk4NativeHost host;
    host.apply_mount_batch(arena.seal());
    check(host.node(41).name == "owned accessible name", "CreateNode name was borrowed");
    check(host.node(41).text == "owned text payload", "SetText payload was borrowed");
    arena.reset();
    (void)arena.copy_string(std::string(512, 'Z'));
    host.apply_mount_batch(arena.seal());
    check(host.node(41).name == "owned accessible name",
          "CreateNode string changed after arena reuse");
    check(host.node(41).text == "owned text payload",
          "SetText string changed after arena reuse");
    check(close(host.node(41).composite.opacity, 0.75f), "first composite did not snap");
    check(close(host.presented_composite(41).opacity, 0.75f),
          "presented composite did not snap on mount");
}

void test_dirty_tiers_and_repaint_isolation() {
    SimWindow sim({800, 600});
    NodeSpec root_spec;
    root_spec.name = "root";
    root_spec.style.repaint_boundary = true;
    const NodeId root = sim.create_node(kNoNode, std::move(root_spec));
    NodeSpec panel_spec = box(320, 220, Role::Group, "panel");
    panel_spec.style.repaint_boundary = true;
    panel_spec.style.paint.bg = 0xff202020;
    const NodeId panel = sim.create_node(root, std::move(panel_spec));
    auto first_spec = primitive_box(Text, 120, 28, Role::Text, "first");
    first_spec.text = "alpha";
    const NodeId first = sim.create_node(panel, std::move(first_spec));
    auto second_spec = primitive_box(Text, 120, 28, Role::Text, "second");
    second_spec.text = "beta";
    const NodeId second = sim.create_node(panel, std::move(second_spec));
    (void)sim.commit();

    Gtk4NativeHost host({800, 600});
    host.apply_mount_batch(sim.last_batch());
    const auto initial_root_layer = host.gsk_layer(root);
    const auto initial_panel_layer = host.gsk_layer(panel);
    check(initial_root_layer && initial_panel_layer, "repaint layers were not created");
    check(host.node(first).repaint_layer == panel && host.node(second).repaint_layer == panel,
          "descendants escaped the nearest repaint boundary");
    check(initial_panel_layer->nodes == 3, "panel layer node accounting");

    auto counts = [&](DirtyTier tier) {
        return host.stats().dirty_ops[static_cast<size_t>(tier)];
    };
    const auto base_tree = counts(DIRTY_TREE);
    const auto base_layout = counts(DIRTY_LAYOUT);
    const auto base_paint = counts(DIRTY_PAINT);
    const auto base_composite = counts(DIRTY_COMPOSITE);
    const auto base_gsk_reuses = host.stats().gsk_reuses;

    auto style = sim.layout().node(first).style;
    style.composite.opacity = 0.4f;
    sim.set_style(first, style);
    auto batch = sim.commit();
    check(batch.size() == 1 && batch.op(0).opcode == KEEL_MOUNT_SET_COMPOSITE,
          "composite tier must emit SetComposite");
    host.apply_mount_batch(batch);
    check(counts(DIRTY_COMPOSITE) == base_composite + 1, "composite tier accounting");
    check(host.gsk_layer(panel)->generation == initial_panel_layer->generation &&
              host.gsk_layer(root)->generation == initial_root_layer->generation,
          "composite update rebuilt a GSK layer");
    check(host.stats().gsk_reuses > base_gsk_reuses, "composite update did not reuse GSK content");
    check(close(host.presented_composite(first).opacity, 1.0f),
          "composite update should start from mounted state");

    style.paint.bg = 0xffff0000;
    sim.set_style(first, style);
    batch = sim.commit();
    check(batch.size() == 1 && batch.op(0).opcode == KEEL_MOUNT_SET_PAINT,
          "paint tier must emit SetPaint");
    host.apply_mount_batch(batch);
    check(counts(DIRTY_PAINT) == base_paint + 1, "paint tier accounting");
    const auto painted_root = host.gsk_layer(root);
    const auto painted_panel = host.gsk_layer(panel);
    check(painted_panel->generation == initial_panel_layer->generation + 1,
          "panel GSK layer was not invalidated");
    check(painted_root->generation == initial_root_layer->generation,
          "child paint leaked into the parent repaint layer");

    sim.set_text(first, "alpha revised");
    batch = sim.commit();
    check(batch.size() == 1 && batch.op(0).opcode == KEEL_MOUNT_SET_TEXT,
          "layout tier must emit SetText");
    host.apply_mount_batch(batch);
    check(counts(DIRTY_LAYOUT) == base_layout + 1, "layout tier accounting");
    check(host.gsk_layer(panel)->generation == painted_panel->generation + 1,
          "text layout did not invalidate its repaint layer");

    std::vector<NodeId> order{second, first};
    sim.reorder_children(panel, order);
    batch = sim.commit();
    host.apply_mount_batch(batch);
    check(counts(DIRTY_TREE) > base_tree, "tree tier accounting");
    check(host.children(panel) == order && children(sim.layout(), panel) == order,
          "keyed/tree order parity");
    check(host.gsk_layer(panel)->generation > painted_panel->generation + 1,
          "tree reorder did not invalidate paint");

    sim.remove_node(second);
    batch = sim.commit();
    host.apply_mount_batch(batch);
    check(!host.contains(second) && host.children(panel) == std::vector<NodeId>{first},
          "node removal parity");
    check(host.gsk_layer(panel)->nodes == 2, "removed subtree was not dropped from the layer");

    style = sim.layout().node(panel).style;
    style.repaint_boundary = false;
    sim.set_style(panel, style);
    batch = sim.commit();
    host.apply_mount_batch(batch);
    check(!host.gsk_layer(panel), "disabled repaint boundary still owns a layer");
    check(host.node(first).repaint_layer == root,
          "descendants did not return to the inherited repaint layer");

    style.repaint_boundary = true;
    sim.set_style(panel, style);
    batch = sim.commit();
    host.apply_mount_batch(batch);
    const auto restored = host.gsk_layer(panel);
    check(restored && restored->render_node_id > initial_panel_layer->render_node_id,
          "re-enabled repaint boundary did not get a new GSK node");
    check(host.accessibility_tree_json() == sim.accessibility_tree_json(),
          "accessibility parity after layer/tree changes");
}

ViewNode hir_text_node(uint32_t slot) {
    ViewNode node;
    node.structural_slot_id = slot;
    node.primitive = Text;
    node.props = {{PropertyId::Text, DIRTY_LAYOUT, {GermanString24, 0, "row"}}};
    return node;
}

ChildBinding hir_each(uint32_t template_id, uint32_t slot, uint32_t signal) {
    ChildBinding binding;
    binding.kind = ChildKind::Each;
    binding.index = template_id;
    binding.structural_slot_id = slot;
    binding.expression = {{ExprOp::ReadSignal, {}, signal}};
    return binding;
}

void test_keyed_hir_reorder_and_removal() {
    SimWindow sim({400, 300});
    const SignalId count = sim.create_signal({U32, 3, {}});
    std::vector<uint64_t> keys{11, 22, 33};

    ViewHirUnit unit;
    unit.view_id = 91;
    unit.field_imports = {{1, 0, SignalHandle8, 8, 0, 8}};
    ViewNode root;
    root.structural_slot_id = 1;
    root.children = {hir_each(2, 10, 0)};
    unit.templates = {{0, {root}}, {2, {hir_text_node(20)}}};

    HirHostBindings bindings;
    bindings.resolve_signal = [&](const FieldImport& field) {
        check(field.field_id == 0);
        return count;
    };
    bindings.item_keys = [&](HirLocation location, uint32_t expected) {
        check(location.view_id == 91 && location.structural_slot_id == 10);
        check(expected == keys.size());
        return keys;
    };
    bindings.accessibility = [](HirLocation location) -> Accessibility {
        if (location.item_keys.empty()) return {Role::Group, "keyed root"};
        return {Role::Option, "key " + std::to_string(location.item_keys.back())};
    };
    sim.mount_view_hir(unit, std::move(bindings));

    Gtk4NativeHost host;
    host.apply_mount_batch(sim.last_batch());
    const NodeId root_id = sim.layout().root();
    auto remount_order = children(sim.layout(), root_id);
    check(remount_order.size() == 3, "initial keyed mount count");
    check(host.children(root_id) == remount_order, "initial keyed host order");
    for (size_t index = 0; index < remount_order.size(); ++index) {
        check(host.node(remount_order[index]).name == "key " + std::to_string(keys[index]),
              "keyed accessibility name");
    }
    check(host.accessibility_tree_json() == sim.accessibility_tree_json(),
          "keyed accessibility parity");

    const NodeId removed = remount_order[2];
    keys = {33, 11, 22};
    sim.refresh_hir_children(root_id, 10);
    auto batch = sim.commit();
    host.apply_mount_batch(batch);
    const auto reordered = children(sim.layout(), root_id);
    check(reordered.size() == 3 && host.children(root_id) == reordered,
          "keyed reorder host order");
    check(reordered[0] == removed && host.node(reordered[0]).name == "key 33",
          "keyed retained identity was not preserved");
    check(host.accessibility_tree_json() == sim.accessibility_tree_json(),
          "keyed reorder accessibility parity");

    keys = {22, 44, 11};
    sim.refresh_hir_children(root_id, 10);
    batch = sim.commit();
    host.apply_mount_batch(batch);
    const auto updated = children(sim.layout(), root_id);
    check(updated.size() == 3 && host.children(root_id) == updated,
          "keyed removal host order");
    check(!host.contains(removed), "keyed removal retained an obsolete node");
    check(host.node(updated[1]).name == "key 44", "keyed insertion accessibility name");
    check(host.accessibility_tree_json() == sim.accessibility_tree_json(),
          "keyed removal accessibility parity");
}

void test_spring_clock() {
    SimWindow sim({200, 100});
    const NodeId root = sim.create_node(kNoNode, box(200, 100, Role::Group, "root"));
    const NodeId child = sim.create_node(root, box(100, 40, Role::Group, "child"));
    (void)sim.commit();
    const auto initial = sim.last_batch();

    Gtk4NativeHost left;
    Gtk4NativeHost right;
    left.apply_mount_batch(initial);
    right.apply_mount_batch(initial);

    auto style = sim.layout().node(child).style;
    style.composite.opacity = 0.2f;
    style.composite.tx = 16;
    sim.set_style(child, style);
    const auto animated = sim.commit();
    left.apply_mount_batch(animated);
    right.apply_mount_batch(animated);
    check(close(left.node(child).composite.opacity, 0.2f), "target opacity mismatch");
    check(close(left.presented_composite(child).opacity, 1.0f),
          "presented opacity should animate from the previous value");
    check(left.springs_animating() && right.springs_animating(), "springs are not active");

    left.advance_frame_clock(std::chrono::seconds(1));
    right.advance_frame_clock(std::chrono::milliseconds(500));
    right.advance_frame_clock(std::chrono::milliseconds(500));
    const auto left_presented = left.presented_composite(child);
    const auto right_presented = right.presented_composite(child);
    check(close(left_presented.opacity, right_presented.opacity) &&
              close(left_presented.tx, right_presented.tx),
          "spring stepping depended on elapsed-time chunking");
    check(left.stats().frame_steps == right.stats().frame_steps,
          "120 Hz frame counts diverged");

    for (int step = 0; step < 600; ++step) left.step_frame_clock();
    check(!left.springs_animating(), "springs did not settle");
    check(close(left.presented_composite(child).opacity, 0.2f) &&
              close(left.presented_composite(child).tx, 16.0f),
          "springs did not converge to the target");
    check(left.stats().frame_steps > 600, "frame stepping was not counted");
}

void test_invalid_operations() {
    Gtk4NativeHost host;
    bool rejected = false;
    try {
        host.set_linux_props(99, {"valid"});
    } catch (const std::out_of_range&) {
        rejected = true;
    }
    check(rejected, "LinuxProps accepted a missing node");

    rejected = false;
    try {
        Gtk4NativeHost invalid({-1, 10});
        (void)invalid;
    } catch (const std::invalid_argument&) {
        rejected = true;
    }
    check(rejected, "negative viewport was accepted");

    host.apply_mount_batch(MountBatch{});
    check(host.node_count() == 0 && host.root() == kNoNode, "empty batch mutated the host");
}

} // namespace

int main() {
    constexpr auto color = keel::ui::rgba8_from_rrggbbaa(0x1258b980);
    static_assert(color.r == 0x12 && color.g == 0x58 &&
                  color.b == 0xb9 && color.a == 0x80);
    constexpr size_t test_count = 6;
    test_all_primitives_and_parity();
    test_owned_batch_memory();
    test_dirty_tiers_and_repaint_isolation();
    test_keyed_hir_reorder_and_removal();
    test_spring_clock();
    test_invalid_operations();
    std::cout << "100% PASS (" << test_count << '/' << test_count << " tests)\n";
}
