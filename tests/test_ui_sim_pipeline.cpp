#include "keel/ui/sim_window.hpp"

#include <algorithm>
#include <chrono>
#include <cstdlib>
#include <iomanip>
#include <iostream>
#include <new>
#include <source_location>
#include <sstream>
#if defined(_WIN32)
#include <malloc.h>
#endif

namespace {

thread_local bool count_allocations = false;
thread_local size_t observed_allocations = 0;

void observe_allocation() {
    if (count_allocations) ++observed_allocations;
}

void free_aligned(void* p) noexcept {
#if defined(_WIN32)
    _aligned_free(p);
#else
    std::free(p);
#endif
}

} // namespace

// Count ordinary and PMR heap allocations independently of the pipeline's
// frame storage counter. These replacements only affect this executable.
void* operator new(size_t size) {
    observe_allocation();
    if (auto* p = std::malloc(size == 0 ? 1 : size)) return p;
    throw std::bad_alloc();
}
void* operator new[](size_t size) { return ::operator new(size); }
void operator delete(void* p) noexcept { std::free(p); }
void operator delete[](void* p) noexcept { std::free(p); }
void operator delete(void* p, size_t) noexcept { std::free(p); }
void operator delete[](void* p, size_t) noexcept { std::free(p); }

void* operator new(size_t size, std::align_val_t alignment) {
    observe_allocation();
    const auto align = static_cast<size_t>(alignment);
    size = std::max(size, size_t{1});
#if defined(_WIN32)
    if (auto* p = _aligned_malloc(size, align)) return p;
#else
    void* p = nullptr;
    if (posix_memalign(&p, std::max(align, sizeof(void*)), size) == 0) return p;
#endif
    throw std::bad_alloc();
}
void* operator new[](size_t size, std::align_val_t alignment) { return ::operator new(size, alignment); }
void operator delete(void* p, std::align_val_t) noexcept { free_aligned(p); }
void operator delete[](void* p, std::align_val_t) noexcept { free_aligned(p); }
void operator delete(void* p, size_t, std::align_val_t) noexcept { free_aligned(p); }
void operator delete[](void* p, size_t, std::align_val_t) noexcept { free_aligned(p); }

namespace {

using namespace keel::ui;
using namespace keel::view_backend;
using enum CodecId;
using enum DirtyTier;
using enum MountOpcode;

void check(bool condition, std::string_view message = "check failed",
           std::source_location at = std::source_location::current()) {
    if (condition) return;
    std::cerr << at.file_name() << ':' << at.line() << ": " << message << '\n';
    std::exit(EXIT_FAILURE);
}

size_t count_ops(const MountBatch& batch, MountOpcode opcode) {
    size_t count = 0;
    for (uint32_t i = 0; i < batch.size(); ++i) {
        if (batch.op(i).opcode == static_cast<uint8_t>(opcode)) ++count;
    }
    return count;
}

std::vector<NodeId> children(const LayoutPipeline& layout, NodeId parent) {
    std::vector<NodeId> result;
    for (NodeId id = layout.node(parent).first_child; id != kNoNode; id = layout.node(id).next_sibling) {
        result.push_back(id);
    }
    return result;
}

NodeSpec box(float w, float h) {
    NodeSpec n;
    n.style.width = w;
    n.style.height = h;
    return n;
}

NodeSpec text(std::string name) {
    NodeSpec n;
    n.primitive = PrimitiveKind::Text;
    n.text = std::move(name);
    return n;
}

Literal f32(float f) { return {F32, std::bit_cast<uint32_t>(f), {}}; }

ExprInstruction constant(CodecId codec, uint64_t bits) { return {ExprOp::Literal, {codec, bits, {}}, 0}; }

void test_mount_abi() {
    FrameArena arena(256);
    std::string source = "GermanString24 text beyond inline capacity";
    KeelMountOp create{}, set_text{};
    create.opcode = KEEL_MOUNT_CREATE_NODE;
    create.node_id = 1;
    create.payload.create = {{0, 0}, 73, 1, 3, 0, 0, arena.copy_string("Accessible name")};
    arena.push(create);
    set_text.opcode = KEEL_MOUNT_SET_TEXT;
    set_text.node_id = 1;
    set_text.payload.text = {arena.copy_string(source), 4, 12};
    arena.push(set_text);
    source.assign("source overwritten before sealing");
    const auto batch = arena.seal();

    // Hand the bytes to an independent reader starting at an unaligned address.
    std::vector<std::byte> owned{std::byte{}};
    owned.insert(owned.end(), batch.bytes().begin(), batch.bytes().end());
    check(arena.seal().size() == 0);
    const MountBatch received{std::span<const std::byte>(owned).subspan(1)};
    check(received.header().magic == KEEL_MOUNT_MAGIC && received.size() == 2);
    check(received.op(0).payload.create.structural_slot_id == 73);
    check(received.string(received.op(0).payload.create.name) == "Accessible name");
    check(received.string(received.op(1).payload.text.text) == "GermanString24 text beyond inline capacity");
    try {
        (void)received.string({1, 2});
        check(false, "out-of-range string was accepted");
    } catch (const std::out_of_range&) {
    }
}

void test_dirty_tiers() {
    LayoutPipeline pipeline({1024, 768});
    const auto root = pipeline.create_node(kNoNode, {});
    auto panel_spec = box(220, 150);
    panel_spec.style.repaint_boundary = true;
    const auto panel = pipeline.create_node(root, panel_spec);
    const auto neighbor = pipeline.create_node(root, panel_spec);
    const auto a = pipeline.create_node(panel, text("A"));
    const auto b = pipeline.create_node(panel, text("B"));
    const auto c = pipeline.create_node(panel, text("C"));
    const auto d = pipeline.create_node(panel, text("D"));
    const auto mounted = pipeline.commit();
    check(count_ops(mounted, CreateNode) == 7);
    check(count_ops(mounted, SetRepaintLayer) == 2);
    check(pipeline.node(panel).boundary_flags == (BOUNDARY_RELAYOUT_RIGID | BOUNDARY_REPAINT_LAYER));

    auto style = pipeline.node(a).style;
    style.composite.opacity = 0.5f;
    pipeline.set_style(a, style);
    auto batch = pipeline.commit();
    check(batch.size() == 1 && count_ops(batch, SetComposite) == 1);
    check(pipeline.trace().composite_ops == 1);
    check(pipeline.trace().relayout_nodes == 0 && pipeline.trace().repaint_layers == 0);

    style.paint.bg = 0xff00ffaa;
    pipeline.set_style(a, style);
    batch = pipeline.commit();
    check(batch.size() == 1 && count_ops(batch, SetPaint) == 1);
    check(batch.op(0).payload.paint.bg == style.paint.bg);
    check(pipeline.trace().relayout_nodes == 0 && pipeline.trace().repaint_layers == 1);
    check(pipeline.trace().composite_ops == 0);

    const auto cached = pipeline.node(a).bounds;
    pipeline.set_text(a, "text still on a single line");
    batch = pipeline.commit();
    check(batch.size() == 1 && count_ops(batch, SetText) == 1);
    check(pipeline.node(a).bounds == cached);
    check(pipeline.trace().relayout_nodes == 5);
    check(pipeline.visited_in_last_layout(panel) && pipeline.visited_in_last_layout(a));
    check(!pipeline.visited_in_last_layout(neighbor) && !pipeline.visited_in_last_layout(root));

    const std::vector<NodeId> order{c, a, d, b};
    pipeline.reorder_children(panel, order);
    batch = pipeline.commit();
    check(count_ops(batch, MoveNode) == 2, "four children with LIS length two require two moves");
    check(children(pipeline, panel) == order);
    check(pipeline.node(c).bounds.y == 0 && pipeline.node(c).hitbox.z_index == 0);
    check(pipeline.node(b).hitbox.z_index == 3);
    check(pipeline.trace().relayout_nodes == 5);
    check(!pipeline.visited_in_last_layout(neighbor) && !pipeline.visited_in_last_layout(root));

    auto root_style = pipeline.node(root).style;
    root_style.width = 900;
    pipeline.set_style(root, root_style);
    batch = pipeline.commit();
    check(count_ops(batch, SetBounds) == 1);
    check(pipeline.node(root).bounds.w == 900);
    check(pipeline.trace().relayout_nodes == 7);
    check(pipeline.visited_in_last_layout(root) && pipeline.visited_in_last_layout(neighbor));

    panel_spec.style.height += 20;
    pipeline.set_style(panel, panel_spec.style);
    (void)pipeline.commit();
    check(pipeline.node(neighbor).bounds.y == 170, "changing a boundary's own size reflows its parent");
    check(pipeline.visited_in_last_layout(root) && pipeline.visited_in_last_layout(neighbor));
}

void test_flex_layout() {
    LayoutPipeline pipeline({300, 90});
    NodeSpec root_spec;
    root_spec.style.direction = Direction::Row;
    root_spec.style.align = Align::Center;
    root_spec.style.padding = Edges::all(10);
    root_spec.style.gap = 10;
    const auto root = pipeline.create_node(kNoNode, root_spec);
    auto fixed = box(40, 20);
    fixed.style.margin = Edges::all(5);
    const auto a = pipeline.create_node(root, fixed);
    auto flex = box(-1, 20);
    flex.style.flex = 1;
    flex.style.min_width = 20;
    flex.style.max_width = 45;
    const auto b = pipeline.create_node(root, flex);
    flex.style.flex = 2;
    flex.style.max_width = -1;
    const auto c = pipeline.create_node(root, flex);
    auto overlay = box(15, 15);
    overlay.primitive = PrimitiveKind::Overlay;
    overlay.style.overlay_x = 100;
    overlay.style.overlay_y = 2;
    const auto layer = pipeline.create_node(root, overlay, a);
    (void)pipeline.commit();

    check(pipeline.node(a).bounds == Rect{15, 35, 40, 20});
    check(pipeline.node(b).bounds == Rect{70, 35, 45, 20});
    check(pipeline.node(c).bounds == Rect{125, 35, 165, 20});
    check(pipeline.node(layer).bounds == Rect{110, 12, 15, 15});
    check(pipeline.node(layer).hitbox.z_index == 3);
    check(pipeline.node(b).boundary_flags & BOUNDARY_RELAYOUT_RIGID);
    check(!pipeline.has_layout_overflow() && !pipeline.has_overlapping_hitboxes());
}

void test_flex_intrinsic_cross_relayout() {
    constexpr std::string_view wrapped = "abcdefghijklmnopqrst";
    for (const bool nested : {false, true}) {
        LayoutPipeline pipeline({50, 100});
        NodeSpec row;
        row.style.direction = Direction::Row;
        row.style.align = Align::Center;
        const auto root = pipeline.create_node(kNoNode, row);
        (void)pipeline.create_node(root, box(15, 20));
        auto label = text("short");
        label.style.font_size = 10;
        auto flex = nested ? NodeSpec{} : label;
        flex.style.flex = 1;
        flex.boundary_flags = BOUNDARY_RELAYOUT_RIGID; // Legacy ViewHIR flag.
        const auto flex_child = pipeline.create_node(root, flex);
        const auto leaf = nested ? pipeline.create_node(flex_child, label) : flex_child;
        (void)pipeline.commit();
        check(pipeline.node(flex_child).bounds == Rect{15, 44, 35, 12});
        check(!(pipeline.node(flex_child).boundary_flags & BOUNDARY_RELAYOUT_RIGID));

        pipeline.set_text(leaf, wrapped);
        (void)pipeline.commit();
        check(pipeline.node(flex_child).bounds == Rect{15, 32, 35, 36});
        check(pipeline.visited_in_last_layout(root));

        auto style = pipeline.node(leaf).style;
        style.font_size = 5;
        pipeline.set_style(leaf, style);
        (void)pipeline.commit();
        check(pipeline.node(flex_child).bounds == Rect{15, 44, 35, 12});
        check(pipeline.visited_in_last_layout(root));

        row.style.align = Align::Stretch;
        pipeline.set_style(root, row.style);
        (void)pipeline.commit();
        check(pipeline.node(flex_child).bounds == Rect{15, 0, 35, 100});
        check(pipeline.node(flex_child).boundary_flags & BOUNDARY_RELAYOUT_RIGID);
        pipeline.set_text(leaf, "short");
        (void)pipeline.commit();
        check(!pipeline.visited_in_last_layout(root) && pipeline.visited_in_last_layout(flex_child));
    }

    LayoutPipeline pipeline({35, 100});
    const auto root = pipeline.create_node(kNoNode, {});
    NodeSpec row;
    row.style.direction = Direction::Row;
    const auto container = pipeline.create_node(root, row);
    auto label = text("short");
    label.style.flex = 1;
    label.style.font_size = 10;
    const auto leaf = pipeline.create_node(container, label);
    (void)pipeline.commit();
    check(pipeline.node(leaf).bounds.h == 12);
    pipeline.set_text(leaf, wrapped);
    (void)pipeline.commit();
    check(pipeline.node(leaf).bounds.h == 36, "stretch must follow its parent's intrinsic height");
    check(pipeline.visited_in_last_layout(root));
}

void test_text_cache() {
    ShapedTextCache cache(2);
    const auto a = cache.measure("alpha", 0, 14, 80.06f);
    (void)cache.measure("beta", 0, 14, 80.06f);
    check(cache.measure("alpha", 0, 14, 80.19f) == a);
    (void)cache.measure("gamma", 0, 14, 80.06f);
    check(cache.measure("alpha", 0, 14, 80.19f) == a);
    (void)cache.measure("beta", 0, 14, 80.06f);
    check(cache.size() == 2 && cache.capacity() == 2);
    check(cache.cache_hits() == 2 && cache.cache_misses() == 4, "beta must be the least recent entry");
    (void)cache.measure("beta", 0, 14, 80.25f);
    (void)cache.measure("beta", 4, 14, 80.25f);
    (void)cache.measure("beta", 4, 16, 80.25f);
    check(cache.size() == 2 && cache.cache_misses() == 7);

    LayoutPipeline pipeline({80.01f, 90});
    const auto root = pipeline.create_node(kNoNode, {});
    (void)pipeline.create_node(root, text("A long string with UTF-8 字 and a newline.\nIt wraps."));
    (void)pipeline.commit();
    const auto misses = pipeline.text_cache().cache_misses();
    const auto hits = pipeline.text_cache().cache_hits();
    for (size_t i = 0; i < 25; ++i) {
        pipeline.resize({i % 2 ? 80.01f : 80.21f, 90});
        (void)pipeline.commit();
    }
    check(pipeline.text_cache().cache_hits() > hits);
    check(pipeline.text_cache().cache_misses() == misses, "stable width bucket must hit on every layout");
}

void test_text_run() {
    ShapedTextCache cache(1);
    std::string source;
    for (size_t i = 0; i < 400; ++i) source += "a漢é𐐀b\n";
    const auto content = TextFingerprint::of(source);
    auto small = cache.shape(source, content, 0, 10, 20.01f);
    auto large = cache.shape(source, content, 0, 10, 20.24f);
    check(cache.cache_misses() == 1 && cache.cache_hits() == 1);
    (void)cache.measure("eviction", 0, 10, 20);
    check(small.bounds() == large.bounds() && small.bounds() == ShapedText{20, 9612, 801});

    const auto read = [](ShapedTextRun& run, std::span<ShapedGlyph> buffer) {
        std::vector<ShapedGlyph> output;
        while (!run.done()) {
            const auto count = run.read(buffer);
            output.insert(output.end(), buffer.begin(), buffer.begin() + count);
        }
        return output;
    };
    std::array<ShapedGlyph, 3> small_buffer{};
    std::array<ShapedGlyph, 41> large_buffer{};
    const auto glyphs = read(small, small_buffer);
    check(glyphs == read(large, large_buffer) && glyphs.size() == 2000);
    check(glyphs[1] == ShapedGlyph{0x6f22, 1, 3, 5, 0, 5});
    check(glyphs[3] == ShapedGlyph{0x10400, 6, 4, 15, 0, 5});
    check(glyphs[4] == ShapedGlyph{'b', 10, 1, 0, 12, 5});
    check(glyphs[5] == ShapedGlyph{'a', 12, 1, 0, 24, 5});
    check(glyphs.back().byte_offset + glyphs.back().byte_length == source.size() - 1);
}

void test_sim_events_and_invariants() {
    SimWindow sim({320, 240});
    const auto root = sim.create_node(kNoNode, {});
    NodeId selected = kNoNode;
    for (int i = 1000; i <= 1005; ++i) {
        auto row = box(300, 24);
        row.role = Role::Option;
        row.name = "Order #" + std::to_string(i);
        row.style.repaint_boundary = true;
        selected = sim.create_node(root, std::move(row));
    }
    const auto background = sim.create_signal({U32, 0, {}});
    sim.bind_signal(selected, PropertyId::Bg, background);
    sim.on(selected, EventKind::Click, [&](SimWindow& window, const SimEvent& event) {
        check(event.node_id == selected);
        const auto old = window.layout().node(selected).style.paint.bg;
        window.set_signal(background, {U32, old ^ 0x123456ff, {}});
    });
    (void)sim.commit();
    sim.clear_trace();
    check(!sim.click_by_role(Role::Option, "Order #1006") && sim.last_commit_mount_ops() == 0);
    check(sim.click_by_role(Role::Option, "Order #1005"));
    check(sim.last_commit_mount_ops() == 1 && sim.last_commit_relayout_nodes() == 0);
    check(sim.last_commit_repaint_layers() == 1 && sim.frame_heap_allocs() == 0);
    check(sim.last_batch().op(0).payload.paint.bg == 0x123456ff);
    check(!sim.has_layout_overflow() && !sim.has_overlapping_hitboxes());
    check(sim.accessibility_tree_json().find("\"role\":\"Option\",\"name\":\"Order #1005\"") != std::string::npos);
    check(sim.click_by_role(Role::Option, "Order #1005"));
    check(sim.last_batch().op(0).payload.paint.bg == 0);

    auto overflow = sim.layout().node(selected).style;
    overflow.width = 400;
    sim.set_style(selected, overflow);
    (void)sim.commit();
    check(sim.has_layout_overflow(), "oversized child must report layout overflow");
    overflow.width = 300;
    sim.set_style(selected, overflow);
    auto overlap = box(30, 30);
    overlap.primitive = PrimitiveKind::Overlay;
    const auto overlay = sim.create_node(root, overlap);
    (void)sim.commit();
    check(!sim.has_layout_overflow() && sim.has_overlapping_hitboxes());
    sim.remove_node(overlay);
    (void)sim.commit();
    check(!sim.has_overlapping_hitboxes(), "retiring overlap must clear the invariant");

    auto scroll_spec = box(300, 50);
    scroll_spec.primitive = PrimitiveKind::Scroll;
    const auto scroll = sim.create_node(root, scroll_spec);
    auto input_spec = box(300, 50);
    input_spec.primitive = PrimitiveKind::Input;
    input_spec.role = Role::TextBox;
    const auto first = sim.create_node(scroll, input_spec);
    const auto second = sim.create_node(scroll, input_spec);
    (void)sim.commit();
    check(sim.layout().node(scroll).boundary_flags & BOUNDARY_REPAINT_LAYER);
    check(sim.layout().node(first).hitbox.rect.h == 50 && sim.layout().node(second).hitbox.rect.h == 0);
    bool scrolled = false;
    sim.on(scroll, EventKind::Scroll, [&](SimWindow&, const SimEvent& event) {
        scrolled = event.dx == 0 && event.dy == 50;
    });
    sim.scroll_node(scroll, 0, 50);
    check(scrolled && sim.last_commit_mount_ops() == 1 && sim.last_commit_composite_ops() == 1);
    check(sim.last_commit_relayout_nodes() == 0 && sim.last_commit_repaint_layers() == 0);
    check(sim.layout().node(first).hitbox.rect.h == 0 && sim.layout().node(second).hitbox.rect.h == 50);
    check(!sim.has_layout_overflow() && !sim.has_overlapping_hitboxes());

    std::string received;
    sim.on(second, EventKind::Input, [&](SimWindow&, const SimEvent& event) { received = event.text; });
    sim.input_text(second, "a new value");
    const auto batch = sim.last_batch();
    check(received == "a new value" && batch.size() == 1 && count_ops(batch, SetText) == 1);
    check(batch.string(batch.op(0).payload.text.text) == received);
}

ViewNode hir_node(uint32_t slot, PrimitiveKind kind = PrimitiveKind::View) {
    ViewNode n;
    n.structural_slot_id = slot;
    n.primitive = kind;
    return n;
}

ChildBinding child(uint32_t index) {
    ChildBinding binding;
    binding.index = index;
    return binding;
}

void test_view_hir_and_trace() {
    SimWindow sim({300, 200});
    const auto count = sim.create_signal({U32, 3, {}});
    const auto label = sim.create_signal({I64, 1005, {}});
    std::vector<uint64_t> keys{11, 22, 33};

    ViewHirUnit unit;
    unit.view_id = 42;
    unit.field_imports = {{1, 0, SignalHandle8, 8, 0, 8}, {1, 1, SignalHandle8, 8, 8, 8}};
    unit.callback_imports.push_back({73, 1, CallbackRole::EventVoid, false, "select"});
    auto root = hir_node(10);
    auto each = child(20);
    each.kind = ChildKind::Each;
    each.structural_slot_id = 15;
    each.expression = {{ExprOp::ReadSignal, {}, 0}};
    auto when = child(30);
    when.kind = ChildKind::When;
    when.structural_slot_id = 16;
    when.expression = {constant(Bool, 1)};
    root.children = {each, when};
    auto row = hir_node(21, PrimitiveKind::Text);
    row.boundary_flags = BOUNDARY_REPAINT_LAYER;
    row.props = {{PropertyId::Bg, DIRTY_PAINT, {U32, 1, {}}}};
    row.platform_bags = {{PLATFORM_SIM, {{PropertyId::Bg, DIRTY_PAINT, {U32, 2, {}}}}}};
    row.rx_bindings = {{PropertyId::Text, DIRTY_LAYOUT,
                        {{ExprOp::ReadSignal, {}, 1}, {ExprOp::ToString, {}, 0}}}};
    row.event_bindings = {{331, 0}};
    unit.templates = {{0, {root}}, {20, {row}}, {30, {hir_node(31)}}};

    try {
        sim.mount_view_hir(unit);
        check(false, "unbound HIR dependencies were accepted");
    } catch (const std::invalid_argument&) {
        check(sim.layout().root() == kNoNode);
    }

    HirHostBindings host;
    host.resolve_signal = [&](const FieldImport& field) { return field.field_id == 0 ? count : label; };
    host.item_keys = [&](HirLocation location, uint32_t size) {
        check(location.view_id == 42 && location.structural_slot_id == 15 && size == keys.size());
        return keys;
    };
    host.accessibility = [](HirLocation location) -> Accessibility {
        if (location.item_keys.empty()) return {};
        return {Role::Option, "key " + std::to_string(location.item_keys.back())};
    };
    host.event_ids[0] = 331;
    host.dispatch_event = [](SimWindow& window, const CallbackImport& callback, const SimEvent& event) {
        check(callback.callback_id == 73);
        window.set_property(event.node_id, PropertyId::Bg, {U32, 3, {}});
    };
    sim.mount_view_hir(unit, std::move(host));
    const auto root_id = sim.layout().root();
    const auto ids = children(sim.layout(), root_id);
    check(ids.size() == 4 && sim.layout().node(ids[0]).text == "1005");
    check(sim.layout().node(ids[0]).style.paint.bg == 2);
    check(sim.click_by_role(Role::Option, "key 11") && sim.last_commit_mount_ops() == 1);
    check(sim.layout().node(ids[0]).style.paint.bg == 3);

    keys = {33, 11, 22};
    sim.refresh_hir_children(root_id, 15);
    auto batch = sim.commit();
    check(count_ops(batch, MoveNode) == 1);
    check(children(sim.layout(), root_id) == std::vector<NodeId>{ids[2], ids[0], ids[1], ids[3]});
    check(sim.layout().node(ids[0]).style.paint.bg == 3, "keyed moves preserve retained state");

    keys = {22, 44, 11, 55};
    sim.set_signal(count, {U32, keys.size(), {}});
    batch = sim.commit();
    check(count_ops(batch, MoveNode) == 1);
    check(count_ops(batch, RemoveNode) == 1 && count_ops(batch, CreateNode) == 2);
    const auto updated = children(sim.layout(), root_id);
    check(updated.size() == 5 && updated[0] == ids[1] && updated[2] == ids[0] && updated[4] == ids[3]);
    check(!sim.layout().contains(ids[2]) && sim.layout().node(updated[1]).name == "key 44");

    sim.set_signal(label, {I64, 1006, {}});
    batch = sim.commit();
    check(batch.size() == 4 && count_ops(batch, SetText) == 4, "removed rows must unsubscribe");
    std::ostringstream first, second;
    write_trace(first, sim);
    write_trace(second, sim);
    check(first.str() == second.str() && first.str().find("\"text\":\"1006\"") != std::string::npos);
}

void test_signal_retries_failed_each_plan() {
    SimWindow sim({300, 200});
    const auto count = sim.create_signal({U32, 3, {}});
    std::vector<uint64_t> keys{11, 22, 33};
    std::vector<uint32_t> requested_counts;

    ViewHirUnit unit;
    unit.field_imports = {{1, 0, SignalHandle8, 8, 0, 8}};
    auto root = hir_node(1);
    auto each = child(1);
    each.kind = ChildKind::Each;
    each.structural_slot_id = 3;
    each.expression = {{ExprOp::ReadSignal, {}, 0}};
    auto when = child(2);
    when.kind = ChildKind::When;
    when.structural_slot_id = 4;
    when.expression = {each.expression.front(), constant(U32, 4), {ExprOp::Equal, {}, 0}};
    root.children = {child(1), when, each};
    root.rx_bindings = {{PropertyId::Bg, DIRTY_PAINT, each.expression},
                        {PropertyId::Color, DIRTY_PAINT, each.expression}};
    auto count_label = hir_node(2, PrimitiveKind::Text);
    count_label.rx_bindings = {{PropertyId::Text, DIRTY_LAYOUT,
                                {{ExprOp::ReadSignal, {}, 0}, {ExprOp::ToString, {}, 0}}}};
    unit.templates = {{0, {root, count_label}}, {1, {count_label}}, {2, {hir_node(5)}}};

    HirHostBindings host;
    host.resolve_signal = [count](const FieldImport&) { return count; };
    host.item_keys = [&](HirLocation, uint32_t requested) {
        requested_counts.push_back(requested);
        return keys;
    };
    sim.mount_view_hir(unit, std::move(host));
    const auto root_id = sim.layout().root();
    const auto initial = children(sim.layout(), root_id);
    check(initial.size() == 4);

    try {
        sim.set_signal(count, {U32, 4, {}});
        check(false, "an Each key count mismatch must reject the signal update");
    } catch (const std::invalid_argument& error) {
        check(std::string_view(error.what()) == "HIR Each key count mismatch");
    }
    check(children(sim.layout(), root_id) == initial);
    check(sim.layout().node(root_id).style.paint.bg == 3 && sim.layout().node(root_id).style.paint.color == 3);
    for (const auto id : initial) check(sim.layout().node(id).text == "3");
    check(sim.commit().size() == 0, "failed planning must leave no mount operations");

    keys.push_back(44);
    sim.set_signal(count, {U32, 4, {}});
    const auto batch = sim.commit();
    const auto updated = children(sim.layout(), root_id);
    check(requested_counts == std::vector<uint32_t>{3, 4, 4});
    check(updated.size() == 6 && updated.front() == initial.front());
    check(sim.layout().node(updated[1]).structural_slot_id == 5);
    check(std::equal(initial.begin() + 1, initial.end(), updated.begin() + 2));
    check(count_ops(batch, CreateNode) == 2 && count_ops(batch, SetText) == 5);
    check(sim.layout().node(root_id).style.paint.bg == 4 && sim.layout().node(root_id).style.paint.color == 4);
    check(sim.layout().node(updated.front()).text == "4");
    for (size_t i = 2; i < updated.size(); ++i) check(sim.layout().node(updated[i]).text == "4");

    keys.pop_back();
    sim.set_signal(count, {U32, 3, {}});
    check(count_ops(sim.commit(), RemoveNode) == 2);
    check(children(sim.layout(), root_id) == initial);
    for (const auto id : initial) check(sim.layout().node(id).text == "3");
}

void test_release_gate() {
    using Clock = std::chrono::steady_clock;
    constexpr size_t samples = 1001;
    SimWindow sim({4000, 4000});
    const auto paint = sim.create_signal({U32, 0, {}});
    const auto text_signal = sim.create_signal({I64, 1000, {}});
    ViewHirUnit unit;
    unit.field_imports = {{1, 0, SignalHandle8, 8, 0, 8}, {1, 1, SignalHandle8, 8, 8, 8}};
    unit.style_constants = {
        {{{PropertyId::Height, DIRTY_LAYOUT, f32(160)},
          {PropertyId::Direction, DIRTY_LAYOUT, {EnumTag32, 0, {}}}}},
        {{{PropertyId::Width, DIRTY_LAYOUT, f32(100)},
          {PropertyId::Height, DIRTY_LAYOUT, f32(160)}}},
    };
    auto& nodes = unit.templates.emplace_back().nodes;
    nodes.reserve(10000);
    nodes.push_back(hir_node(1));
    const auto add = [&](uint32_t parent, PrimitiveKind kind) {
        const auto index = static_cast<uint32_t>(nodes.size());
        nodes[parent].children.push_back(child(index));
        nodes.push_back(hir_node(index + 1, kind));
        return index;
    };
    NodeId target = kNoNode;
    for (size_t row = 0; row < 25; ++row) {
        const auto row_index = add(0, PrimitiveKind::View);
        nodes[row_index].style_idx = 0;
        for (size_t col = 0; col < 40; ++col) {
            const auto panel = add(row_index, PrimitiveKind::View);
            nodes[panel].style_idx = 1;
            nodes[panel].boundary_flags = BOUNDARY_RELAYOUT_RIGID | BOUNDARY_REPAINT_LAYER;
            const size_t leaf_count = row * 40 + col < 974 ? 9 : 8;
            for (size_t i = 0; i < leaf_count; ++i) {
                const auto label = add(panel, PrimitiveKind::Text);
                nodes[label].props = {{PropertyId::Text, DIRTY_LAYOUT, {GermanString24, 0, "1000"}}};
                if (row == 12 && col == 20 && i == 4) {
                    target = label + 1;
                    nodes[label].rx_bindings = {
                        {PropertyId::Bg, DIRTY_PAINT, {{ExprOp::ReadSignal, {}, 0}}},
                        {PropertyId::Text, DIRTY_LAYOUT,
                         {{ExprOp::ReadSignal, {}, 1}, {ExprOp::ToString, {}, 0}}},
                    };
                }
            }
        }
    }
    check(nodes.size() == 10000 && target != kNoNode);
    HirHostBindings host;
    host.resolve_signal = [&](const FieldImport& field) { return field.field_id == 0 ? paint : text_signal; };
    sim.mount_view_hir(unit, std::move(host));
    check(sim.last_commit_relayout_nodes() == 10000);
    check(!sim.has_layout_overflow(), "dashboard layout overflow");
    check(!sim.has_overlapping_hitboxes(), "dashboard sibling hitboxes overlap");

    const auto run = [&](DirtyTier tier, SignalId signal, MountOpcode opcode) {
        std::array<double, samples> latencies{};
        for (size_t i = 0; i < samples + 64; ++i) {
            sim.set_signal(signal, {tier == DIRTY_LAYOUT ? I64 : U32, 1001 + i % 2, {}});
            observed_allocations = 0;
            count_allocations = true;
            const auto start = Clock::now();
            const auto batch = sim.commit();
            const auto elapsed = Clock::now() - start;
            count_allocations = false;
            check(observed_allocations == 0 && sim.frame_heap_allocs() == 0, "frame allocated on the heap");
            check(batch.size() == 1 && sim.last_commit_mount_ops() == 1);
            check(batch.op(0).node_id == target && count_ops(batch, opcode) == 1);
            check(sim.last_commit_relayout_nodes() == (tier == DIRTY_LAYOUT ? 10 : 0));
            if (i >= 64) latencies[i - 64] = std::chrono::duration<double, std::micro>(elapsed).count();
        }
        const auto median = latencies.begin() + samples / 2;
        std::nth_element(latencies.begin(), median, latencies.end());
        return *median;
    };
    const double paint_us = run(DIRTY_PAINT, paint, SetPaint);
    const double layout_us = run(DIRTY_LAYOUT, text_signal, SetText);
    std::cout << std::fixed << std::setprecision(3)
              << "10,000-node median commit (1,001 samples): paint " << paint_us
              << " us, layout " << layout_us << " us\n";
#ifdef NDEBUG
    check(paint_us <= 150.0 && layout_us <= 150.0, "RFC-0004 release latency gate exceeded");
#endif
}

} // namespace

int main() {
    test_mount_abi();
    test_dirty_tiers();
    test_flex_layout();
    test_flex_intrinsic_cross_relayout();
    test_text_cache();
    test_text_run();
    test_sim_events_and_invariants();
    test_view_hir_and_trace();
    test_signal_retries_failed_each_plan();
    test_release_gate();
}
