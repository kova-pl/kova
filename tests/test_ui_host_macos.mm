#include "keel/ui/sim_window.hpp"
#include "keel/ui_host/macos_host.hpp"

#import <Cocoa/Cocoa.h>
#import <CoreText/CoreText.h>
#import <QuartzCore/QuartzCore.h>

#include <algorithm>
#include <cmath>
#include <cstdlib>
#include <iostream>
#include <source_location>
#include <thread>

namespace {

using namespace keel::ui;
using keel::ui_host::MacOsNativeHost;
using enum MountOpcode;
using enum PrimitiveKind;

void check(bool condition, std::string_view message = "check failed",
           std::source_location at = std::source_location::current()) {
    if (condition) return;
    std::cerr << at.file_name() << ':' << at.line() << ": " << message << '\n';
    std::exit(EXIT_FAILURE);
}

size_t count_ops(MountBatch batch, MountOpcode opcode) {
    size_t count = 0;
    for (uint32_t i = 0; i < batch.size(); ++i) {
        count += batch.op(i).opcode == static_cast<uint8_t>(opcode);
    }
    return count;
}

NSView* native(const MacOsNativeHost& host, NodeId id) {
    return (__bridge NSView*)host.native_view_of(id);
}

NodeId add(SimWindow& sim, NodeId parent, PrimitiveKind kind, Role role,
           std::string name, float width, float height, std::string text = {}) {
    NodeSpec spec;
    spec.primitive = kind;
    spec.role = role;
    spec.name = std::move(name);
    spec.text = std::move(text);
    spec.style.width = width;
    spec.style.height = height;
    return sim.create_node(parent, std::move(spec));
}

struct Workspace {
    SimWindow sim{{420, 360}, MacOsNativeHost::measure_text};
    MacOsNativeHost host;
    NodeId root = add(sim, kNoNode, View, Role::Group, "Workspace", -1, -1);
    NodeId header = add(sim, root, View, Role::Group, "Header", 370, 35);
    NodeId title = add(sim, header, Text, Role::Heading, "Heading", 160, 26, "Keel 日本語");
    NodeId button = add(sim, header, View, Role::Button, "Refresh", 80, 26);
    NodeId button_text = add(sim, button, Text, Role::Text, "Refresh label", 80, 26, "Refresh");
    NodeId image = add(sim, root, Image, Role::Image, "Preview", 76, 34);
    NodeId scroll = add(sim, root, Scroll, Role::Group, "Inspector", 220, 48);
    NodeId input = add(sim, scroll, Input, Role::TextBox, "Search", 180, 30, "調べる");
    NodeId link = add(sim, scroll, Text, Role::Link, "Help", 180, 50, "Help");
    NodeId list = add(sim, root, VirtualList, Role::List, "Recent files", 270, 72);
    NodeId first = add(sim, list, View, Role::ListItem, "Report 101", 254, 32);
    NodeId second = add(sim, list, View, Role::Option, "Report 202", 254, 32);
    NodeId third = add(sim, list, View, Role::ListItem, "Report 303", 254, 32);
    NodeId file_name = add(sim, second, Text, Role::Text, "Name", 200, 26, "Quarterly report");
    NodeId canvas = add(sim, root, Canvas, Role::None, "Plot", 140, 50);
    NodeId status = add(sim, root, Text, Role::Status, "Connection", 140, 24, "Connected");
    NodeId overlay = add(sim, root, Overlay, Role::Dialog, "Details", 130, 38);

    Workspace() {
        auto style = sim.layout().node(root).style;
        style.padding = Edges::all(10);
        style.gap = 5;
        sim.set_style(root, style);

        style = sim.layout().node(header).style;
        style.direction = Direction::Row;
        style.gap = 4;
        style.paint.backdrop = 1; // MacBackdrop.HeaderView
        sim.set_style(header, style);

        style = sim.layout().node(canvas).style;
        style.repaint_boundary = true;
        sim.set_style(canvas, style);

        style = sim.layout().node(overlay).style;
        style.overlay_x = 250;
        style.overlay_y = 90;
        sim.set_style(overlay, style);

        // A later in-flow child still belongs below the overlay.
        add(sim, root, View, Role::None, "", 90, 10);
        host.apply(sim.commit());
    }
};

NSString* expected_role(Role role) {
    NSString* roles[] = {
        @"", NSAccessibilityGroupRole, @"AXHeading", NSAccessibilityStaticTextRole,
        NSAccessibilityButtonRole, NSAccessibilityLinkRole, NSAccessibilityImageRole,
        NSAccessibilityListRole, NSAccessibilityRowRole, NSAccessibilityRowRole,
        NSAccessibilityTextFieldRole, NSAccessibilityGroupRole, NSAccessibilityStaticTextRole,
    };
    return roles[static_cast<size_t>(role)];
}

size_t check_subtree(const Workspace& ws, NodeId id, NSView* parent) {
    const auto& retained = ws.sim.layout().node(id);
    NSView* view = native(ws.host, id);
    const auto bounds = retained.bounds;
    check(view.superview == parent && parent.isFlipped, retained.name);
    check(ws.host.bounds_of(id) == bounds, retained.name);
    check(NSEqualRects(view.frame, NSMakeRect(bounds.x, bounds.y, bounds.w, bounds.h)), retained.name);
    check(ws.host.accessibility_role_of(id) == expected_role(retained.role).UTF8String, retained.name);
    check(view.isAccessibilityElement == (retained.role != Role::None), retained.name);
    NSString* name = [[NSString alloc] initWithBytes:retained.name.data()
                                              length:retained.name.size()
                                            encoding:NSUTF8StringEncoding];
    check([view.accessibilityLabel isEqualToString:name], retained.name);
    if (retained.role == Role::Dialog) {
        check([view.accessibilitySubrole isEqualToString:NSAccessibilityDialogSubrole]);
    }

    NSView* content = view;
    if (retained.primitive == Scroll || retained.primitive == VirtualList) {
        check([view isKindOfClass:NSScrollView.class]);
        content = ((NSScrollView*)view).documentView;
    }
    NSMutableArray<NSView*>* expected = [NSMutableArray array];
    NSMutableArray<NSView*>* overlays = [NSMutableArray array];
    if (ws.host.has_visual_effect_backdrop(id)) {
        check([content.subviews.firstObject isKindOfClass:NSVisualEffectView.class]);
        [expected addObject:content.subviews.firstObject];
    }
    size_t count = 1;
    for (auto child = retained.first_child; child != kNoNode;
         child = ws.sim.layout().node(child).next_sibling) {
        const bool overlay = ws.sim.layout().node(child).primitive == Overlay;
        [(overlay ? overlays : expected) addObject:native(ws.host, child)];
        count += check_subtree(ws, child, content);
    }
    [expected addObjectsFromArray:overlays];
    // Controls such as NSImageView can also host private AppKit subviews.
    NSMutableArray<NSView*>* mounted = [NSMutableArray array];
    for (NSView* child in content.subviews) {
        if ([expected containsObject:child]) [mounted addObject:child];
    }
    check([mounted isEqualToArray:expected], "native subview order follows layout paint order");
    return count;
}

void check_parity(const Workspace& ws) {
    @autoreleasepool {
        NSView* container = (__bridge NSView*)ws.host.native_view();
        check(container.subviews.count == 1);
        const auto checked = check_subtree(ws, ws.root, container);
        check(checked == ws.host.node_count(), "every retained node has one native view");
    }
}

void settled_layout(const MacOsNativeHost& host) {
    @autoreleasepool {
        NSView* view = (__bridge NSView*)host.native_view();
        [view updateConstraintsForSubtreeIfNeeded];
        [view layoutSubtreeIfNeeded];
        [CATransaction flush];
    }
}

struct LayoutFlag {
    void* view;
    bool layout;
    bool constraints;
    bool operator==(const LayoutFlag&) const = default;
};

using LayoutFlags = std::vector<LayoutFlag>;

void collect_layout_flags(NSView* view, LayoutFlags& flags) {
    flags.push_back({(__bridge void*)view, view.needsLayout, view.needsUpdateConstraints});
    for (NSView* child in view.subviews) collect_layout_flags(child, flags);
}

LayoutFlags layout_flags(NSView* view) {
    // AppKit can leave private detached control subviews pending constraints.
    LayoutFlags flags;
    @autoreleasepool {
        collect_layout_flags(view, flags);
    }
    return flags;
}

void check_composite(CALayer* layer, const Composite& c) {
    const auto expected = CGAffineTransformMake(c.a, c.b, c.c, c.d, c.tx, c.ty);
    check(CATransform3DEqualToTransform(layer.transform, CATransform3DMakeAffineTransform(expected)));
    check(layer.opacity == c.opacity);
    check(layer.animationKeys.count == 0, "implicit Core Animation actions are disabled");
}

void check_rgba(CGColorRef color, const std::array<int, 4>& expected) {
    check(color != nullptr && CGColorGetNumberOfComponents(color) == expected.size());
    const CGFloat* components = CGColorGetComponents(color);
    for (size_t i = 0; i < expected.size(); ++i) {
        check(std::abs(components[i] - expected[i] / 255.0) < 0.000001);
    }
}

void test_native_mount_and_parity() {
    Workspace ws;
    check(ws.host.node_count() == 18);
    check_parity(ws);

    auto* label = (NSTextField*)native(ws.host, ws.title);
    check([label isKindOfClass:NSTextField.class] && !label.editable);
    check([label.stringValue isEqualToString:@"Keel 日本語"]);
    check(ws.host.text_of(ws.title) == "Keel 日本語" && ws.host.text_of(ws.input) == "調べる");
    auto* input = (NSTextField*)native(ws.host, ws.input);
    check([input isKindOfClass:NSTextField.class] && input.editable && input.selectable);
    check(input.acceptsFirstResponder, "editable control can acquire the AppKit field editor");
    check([native(ws.host, ws.image) isKindOfClass:NSImageView.class]);
    for (NodeId node : {ws.canvas, ws.overlay}) {
        NSView* custom = native(ws.host, node);
        check(custom.class != NSView.class && custom.isFlipped);
    }

    check(ws.host.has_visual_effect_backdrop(ws.header));
    auto* backdrop = (NSVisualEffectView*)native(ws.host, ws.header).subviews.firstObject;
    check(backdrop.material == NSVisualEffectMaterialHeaderView);
    check(!backdrop.isAccessibilityElement);
    check([backdrop hitTest:NSMakePoint(5, 5)] == nil);
    check(NSEqualRects(backdrop.frame, native(ws.host, ws.header).bounds));
    for (NodeId id : {ws.canvas, ws.scroll, ws.list}) {
        NSView* view = native(ws.host, id);
        check((ws.sim.layout().node(id).boundary_flags & BOUNDARY_REPAINT_LAYER) != 0);
        check(ws.host.layer_backed(id) && view.wantsLayer && view.layer != nil);
        check(view.layerContentsRedrawPolicy == NSViewLayerContentsRedrawOnSetNeedsDisplay);
    }
    check(native(ws.host, ws.scroll).layer != native(ws.host, ws.input).layer,
          "scroll boundary and its text field have separate backing layers");
    auto* list = (NSScrollView*)native(ws.host, ws.list);
    check(list.documentView.frame.size.height == 96 && list.contentView.bounds.size.height == 72);
}

void test_core_text_cache() {
    constexpr float font_size = 17;
    constexpr float unbounded = std::numeric_limits<float>::infinity();
    constexpr std::string_view text = "office Café 漢字";
    NSAttributedString* attributed = [[NSAttributedString alloc]
        initWithString:@"office Café 漢字"
            attributes:@{NSFontAttributeName : [NSFont systemFontOfSize:font_size]}];
    CTLineRef line = CTLineCreateWithAttributedString((__bridge CFAttributedStringRef)attributed);
    CGFloat ascent, descent, leading;
    const auto width = CTLineGetTypographicBounds(line, &ascent, &descent, &leading);
    check(CTLineGetGlyphCount(line) > 0 && width > 0);
    CFRelease(line);

    const ShapedText expected{static_cast<float>(width), static_cast<float>(ascent + descent + leading), 1};
    ShapedText engine_result;
    std::thread engine([&] {
        engine_result = MacOsNativeHost::measure_text(text, 0, font_size, unbounded);
    });
    engine.join();
    check(engine_result == expected, "CoreText metrics are available off the AppKit thread");
    check(MacOsNativeHost::measure_text("", 0, font_size, 40) == ShapedText{});
    check(MacOsNativeHost::measure_text("one\r\n二\n", 0, font_size, unbounded).lines == 3);
    check(MacOsNativeHost::measure_text("🦀", 0, font_size, 0).lines == 1);

    ShapedTextCache cache(4, MacOsNativeHost::measure_text);
    check(cache.measure(text, 0, font_size, unbounded) == expected);
    check(cache.measure(text, 0, font_size, unbounded) == expected && cache.cache_hits() == 1);
    const auto wrapped = cache.measure(text, 0, font_size, 45.01f);
    check(wrapped.lines > 1 && wrapped.w <= 45 && wrapped.h > expected.h);
    check(cache.measure(text, 0, font_size, 45.24f) == wrapped);
    check(cache.cache_hits() == 2 && cache.cache_misses() == 2);
    ShapedTextCache fallback;
    const auto fingerprint = TextFingerprint::of(text);
    auto native_cursor = cache.shape(text, fingerprint, 0, font_size, unbounded);
    auto fallback_cursor = fallback.shape(text, fingerprint, 0, font_size, unbounded);
    check(native_cursor.bounds() == fallback_cursor.bounds() && native_cursor.bounds() != expected);
    std::array<ShapedGlyph, 32> native_glyphs{}, fallback_glyphs{};
    check(native_cursor.read(native_glyphs) == fallback_cursor.read(fallback_glyphs));
    check(native_cursor.done() && fallback_cursor.done() && native_glyphs == fallback_glyphs);
    check(cache.measure(text, 0, font_size, unbounded) == expected, "cursor metrics use a distinct key");

    LayoutPipeline pipeline({300, 120}, 4, MacOsNativeHost::measure_text);
    const auto root = pipeline.create_node(kNoNode, {});
    NodeSpec spec;
    spec.primitive = Text;
    spec.text = text;
    spec.style.font_size = font_size;
    const auto label = pipeline.create_node(root, spec);
    (void)pipeline.commit();
    check(pipeline.node(label).bounds.h == expected.h);
    check(pipeline.text_cache().cache_hits() > 0, "native measurements reused during layout");
}

void test_dirty_updates_and_teardown() {
    __weak NSView* removed_row = nil;
    __weak NSView* removed_child = nil;
    __weak NSView* host_view = nil;
    __weak CALayer* removed_layer = nil;
    __weak NSTextField* editable = nil;
    @autoreleasepool {
        Workspace ws;
        host_view = (__bridge NSView*)ws.host.native_view();
        editable = (NSTextField*)native(ws.host, ws.input);
        settled_layout(ws.host);
        const auto initial_layout = layout_flags(host_view);

        auto button = ws.sim.layout().node(ws.button).style;
        button.composite = {1, 0.12f, -0.25f, 0.8f, 16, 12, 0.45f, 0, 0};
        auto input = ws.sim.layout().node(ws.input).style;
        input.composite = {1, 0, 0, 1, 3, 5, 0.74f, 0, 0};
        ws.sim.set_style(ws.button, button);
        ws.sim.set_style(ws.input, input);
        auto batch = ws.sim.commit();
        check(batch.size() == 2 && count_ops(batch, SetComposite) == 2);
        check(ws.sim.last_commit_relayout_nodes() == 0 && ws.sim.last_commit_repaint_layers() == 0);
        ws.host.apply(batch);
        check_composite(native(ws.host, ws.button).layer, button.composite);
        check_composite(native(ws.host, ws.input).layer, input.composite);
        check(layout_flags(host_view) == initial_layout, "composite invalidated AppKit layout");

        ws.sim.scroll_node(ws.scroll, 0, 24);
        batch = ws.sim.last_batch();
        check(batch.size() == 1 && count_ops(batch, SetComposite) == 1);
        ws.host.apply(batch);
        auto* scroll = (NSScrollView*)native(ws.host, ws.scroll);
        check(NSEqualPoints(scroll.contentView.bounds.origin, NSMakePoint(0, 24)));
        check(ws.host.bounds_of(ws.input) == ws.sim.layout().node(ws.input).bounds);
        check_composite(native(ws.host, ws.input).layer, input.composite);
        check(layout_flags(host_view) == initial_layout, "scroll invalidated AppKit layout");

        auto canvas = ws.sim.layout().node(ws.canvas).style;
        canvas.paint = {.bg = 0x1258b980, .border_color = 0xfedcbaee, .shadow = 2, .radius = 8.5f};
        ws.sim.set_style(ws.canvas, canvas);
        batch = ws.sim.commit();
        check(batch.size() == 1 && count_ops(batch, SetPaint) == 1);
        ws.host.apply(batch);
        CALayer* painted = native(ws.host, ws.canvas).layer;
        check_rgba(painted.backgroundColor, {0x12, 0x58, 0xb9, 0x80});
        check_rgba(painted.borderColor, {0xfe, 0xdc, 0xba, 0xee});
        check(painted.cornerRadius == 8.5 && painted.shadowOpacity == 0.22f);
        check(layout_flags(host_view) == initial_layout, "layer paint invalidated AppKit layout");

        canvas.repaint_boundary = false;
        ws.sim.set_style(ws.canvas, canvas);
        batch = ws.sim.commit();
        check(batch.size() == 1 && count_ops(batch, SetRepaintLayer) == 1);
        ws.host.apply(batch);
        check(native(ws.host, ws.canvas).layer == painted && ws.host.layer_backed(ws.canvas));
        check(native(ws.host, ws.canvas).layerContentsRedrawPolicy != NSViewLayerContentsRedrawOnSetNeedsDisplay);

        // Apply a copied, unaligned batch and overwrite its bytes immediately.
        const std::string updated = "検索 Montréal 🦀";
        ws.sim.set_text(ws.input, updated);
        ws.sim.set_text(ws.title, "Updated title");
        batch = ws.sim.commit();
        check(batch.size() == 2 && count_ops(batch, SetText) == 2);
        std::vector<std::byte> wire(batch.bytes().size() + 1);
        std::ranges::copy(batch.bytes(), wire.begin() + 1);
        ws.host.apply(MountBatch{std::span{wire}.subspan(1)});
        std::ranges::fill(wire, std::byte{0});
        check(ws.host.text_of(ws.input) == updated);
        check([editable.stringValue isEqualToString:@"検索 Montréal 🦀"]);
        check(ws.host.text_of(ws.title) == "Updated title");

        button.width = 94;
        button.border_width = 2;
        ws.sim.set_style(ws.button, button);
        batch = ws.sim.commit();
        check(count_ops(batch, SetBounds) > 0);
        ws.host.apply(batch);
        check(native(ws.host, ws.button).layer.borderWidth == 2);
        check_composite(native(ws.host, ws.button).layer, button.composite);

        NSView* stable = native(ws.host, ws.third);
        ws.sim.reorder_children(ws.list, std::array{ws.third, ws.first, ws.second});
        batch = ws.sim.commit();
        check(count_ops(batch, MoveNode) == 1);
        ws.host.apply(batch);
        auto* list = (NSScrollView*)native(ws.host, ws.list);
        @autoreleasepool {
            check(list.documentView.subviews.firstObject == stable && native(ws.host, ws.third) == stable);
        }
        check_parity(ws);

        @autoreleasepool {
            removed_row = native(ws.host, ws.second);
            removed_layer = removed_row.layer;
            removed_child = native(ws.host, ws.file_name);
            ws.sim.remove_node(ws.second);
            batch = ws.sim.commit();
            check(count_ops(batch, RemoveNode) == 1);
            ws.host.apply(batch);
            check(list.documentView.subviews.count == 2);
            check_parity(ws);
            [CATransaction flush];
        }
        check(removed_row == nil && removed_child == nil && removed_layer == nil,
              "removed native subtree and backing layer must be released");
        check(ws.host.node_count() == 16 && ws.host.text_of(ws.input) == updated);
    }
    check(host_view == nil && editable == nil, "destroying the host releases the native hierarchy");
}

void test_spring_120hz() {
    Workspace ws;
    constexpr double dt = 1.0 / 120;
    ws.host.set_spring(ws.canvas, MacOsNativeHost::Spring{});
    CALayer* layer = native(ws.host, ws.canvas).layer;
    const auto bounds = ws.host.bounds_of(ws.canvas);
    auto style = ws.sim.layout().node(ws.canvas).style;
    const auto initial = style.composite;
    style.composite = {1.1f, 0.1f, 0, 0.9f, 64, 40, 0.4f, 0, 0};
    ws.sim.set_style(ws.canvas, style);
    auto batch = ws.sim.commit();
    check(batch.size() == 1 && count_ops(batch, SetComposite) == 1);
    settled_layout(ws.host);
    NSView* view = (__bridge NSView*)ws.host.native_view();
    const auto initial_layout = layout_flags(view);
    ws.host.apply(batch);
    check_composite(layer, initial);
    check(ws.host.step_animations(0));

    double last_x = 0;
    float last_opacity = 1;
    int frames = 0;
    bool running;
    do {
        running = ws.host.step_animations(dt);
        const double x = layer.affineTransform.tx;
        const float opacity = layer.opacity;
        check(x > last_x && x <= style.composite.tx);
        check(opacity <= last_opacity && opacity >= style.composite.opacity);
        check(x - last_x < 6, "120 Hz updates are incremental");
        last_x = x;
        last_opacity = opacity;
        ++frames;
        check(layout_flags(view) == initial_layout, "spring step invalidated AppKit layout");
    } while (running && frames < 120);
    check(!running && frames > 20 && frames < 120);
    check(ws.host.bounds_of(ws.canvas) == bounds);
    check_composite(layer, style.composite);

    style.composite.tx = 80;
    ws.sim.set_style(ws.canvas, style);
    ws.host.apply(ws.sim.commit());
    check(ws.host.step_animations(dt));
    const auto before_retarget = layer.transform;
    style.composite.tx = 12;
    ws.sim.set_style(ws.canvas, style);
    ws.host.apply(ws.sim.commit());
    check(CATransform3DEqualToTransform(before_retarget, layer.transform));
    ws.host.set_spring(ws.canvas, std::nullopt);
    check_composite(layer, style.composite);
    check(!ws.host.step_animations(dt));

    ws.host.set_spring(ws.canvas, MacOsNativeHost::Spring{});
    style.composite.opacity = 1;
    ws.sim.set_style(ws.canvas, style);
    ws.host.apply(ws.sim.commit());
    check(ws.host.step_animations(dt));
    ws.sim.remove_node(ws.canvas);
    ws.host.apply(ws.sim.commit());
    check(!ws.host.step_animations(dt), "removal retires running animations");
}

} // namespace

int main() {
    @autoreleasepool {
        test_native_mount_and_parity();
        std::cout << "PASS native mount and layout/accessibility parity\n";
        test_core_text_cache();
        std::cout << "PASS CoreText measurement and cache\n";
        test_dirty_updates_and_teardown();
        std::cout << "PASS dirty updates, keyed reorder, and teardown\n";
        test_spring_120hz();
        std::cout << "PASS 120 Hz spring animation\n";
        std::cout << "4/4 macOS native host contracts passed\n";
    }
}
