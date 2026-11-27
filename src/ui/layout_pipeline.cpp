#include "keel/ui/layout_pipeline.hpp"

#include <algorithm>
#include <cmath>
#include <tuple>

namespace keel::ui {
namespace {

using enum DirtyTier;
using enum MountOpcode;

constexpr float infinity = std::numeric_limits<float>::infinity();
constexpr uint8_t bit(DirtyTier tier) { return uint8_t{1} << static_cast<unsigned>(tier); }
constexpr uint8_t layout_bits = bit(DIRTY_LAYOUT) | bit(DIRTY_TREE);

bool scrolls(PrimitiveKind kind) {
    return kind == PrimitiveKind::Scroll || kind == PrimitiveKind::VirtualList;
}

bool has_text(PrimitiveKind kind) {
    return kind == PrimitiveKind::Text || kind == PrimitiveKind::Input;
}

bool sized_by_parent(const NodeSpec& spec) {
    return spec.style.sized_by_parent || scrolls(spec.primitive) || spec.primitive == PrimitiveKind::Overlay;
}

bool same_external_size(const Style& a, const Style& b) {
    return std::tie(a.width, a.height, a.min_width, a.min_height, a.max_width, a.max_height,
                    a.flex, a.sized_by_parent, a.margin, a.overlay_x, a.overlay_y) ==
           std::tie(b.width, b.height, b.min_width, b.min_height, b.max_width, b.max_height,
                    b.flex, b.sized_by_parent, b.margin, b.overlay_x, b.overlay_y);
}

void validate_viewport(Viewport v) {
    if (!std::isfinite(v.w) || !std::isfinite(v.h) || v.w < 0 || v.h < 0) {
        throw std::invalid_argument("invalid UI viewport");
    }
}


float limit(float size, float min, float max) {
    min = std::max(0.0f, min);
    return std::clamp(size, min, max < 0 ? infinity : std::max(min, max));
}

Viewport clamp_size(const Style& s, Viewport size) {
    return {limit(size.w, s.min_width, s.max_width), limit(size.h, s.min_height, s.max_height)};
}

Rect inset(Rect box, const Style& s) {
    return {box.x + s.padding.left + s.border_width, box.y + s.padding.top + s.border_width,
            std::max(0.0f, box.w - s.padding.left - s.padding.right - 2 * s.border_width),
            std::max(0.0f, box.h - s.padding.top - s.padding.bottom - 2 * s.border_width)};
}

struct Axis {
    bool row;
    float main(Viewport v) const { return row ? v.w : v.h; }
    float cross(Viewport v) const { return row ? v.h : v.w; }
    Viewport size(float main, float cross) const {
        return row ? Viewport{main, cross} : Viewport{cross, main};
    }
    Rect rect(float main, float cross, float extent, float cross_extent) const {
        return row ? Rect{main, cross, extent, cross_extent} : Rect{cross, main, cross_extent, extent};
    }
    float leading(Edges e) const { return row ? e.left : e.top; }
    float trailing(Edges e) const { return row ? e.right : e.bottom; }
    float cross_leading(Edges e) const { return row ? e.top : e.left; }
    float cross_trailing(Edges e) const { return row ? e.bottom : e.right; }
    float margin(Edges e) const { return leading(e) + trailing(e); }
    float cross_margin(Edges e) const { return cross_leading(e) + cross_trailing(e); }
};

Rect intersection(Rect a, Rect b) {
    const float x = std::max(a.x, b.x), y = std::max(a.y, b.y);
    return {x, y, std::max(0.0f, std::min(a.x + a.w, b.x + b.w) - x),
                  std::max(0.0f, std::min(a.y + a.h, b.y + b.h) - y)};
}

float edge_tolerance(float a, float b) {
    // World transforms and clipping round the same shared edge independently.
    constexpr float rounding = 2 * std::numeric_limits<float>::epsilon();
    return std::max(0.0001f, rounding * std::max(std::abs(a), std::abs(b)));
}

bool separated(float low, float high) {
    return high - low > edge_tolerance(low, high);
}

bool outside(Rect child, Rect parent) {
    return separated(child.x, parent.x) || separated(child.y, parent.y) ||
           separated(parent.x + parent.w, child.x + child.w) ||
           separated(parent.y + parent.h, child.y + child.h);
}

Composite multiply(const Composite& a, const Composite& b) {
    return {a.a * b.a + a.c * b.b, a.b * b.a + a.d * b.b,
            a.a * b.c + a.c * b.d, a.b * b.c + a.d * b.d,
            a.a * b.tx + a.c * b.ty + a.tx, a.b * b.tx + a.d * b.ty + a.ty, 1, 0, 0};
}

Rect transformed(Viewport v, const Composite& m) {
    const float x1 = m.a * v.w, x2 = m.c * v.h, y1 = m.b * v.w, y2 = m.d * v.h;
    const auto [min_x, max_x] = std::minmax({0.0f, x1, x2, x1 + x2});
    const auto [min_y, max_y] = std::minmax({0.0f, y1, y2, y1 + y2});
    return {m.tx + min_x, m.ty + min_y, max_x - min_x, max_y - min_y};
}

constexpr Composite identity{1, 0, 0, 1, 0, 0, 1, 0, 0};

uint32_t width_bucket(float width) {
    // Quarter-pixel buckets, rounded down to fit the narrowest width in the bucket.
    constexpr uint32_t unbounded = std::numeric_limits<uint32_t>::max();
    if (!std::isfinite(width)) return unbounded;
    return static_cast<uint32_t>(std::clamp(double{width} * 4, 0.0, double{unbounded - 1}));
}

float bucket_width(uint32_t bucket) {
    return bucket == UINT32_MAX ? infinity : bucket / 4.0f;
}

float glyph_advance(uint32_t font_token, float font_size) {
    return font_size * (font_token == 4 ? 0.6f : 0.5f);
}

struct Utf8Scalar {
    uint32_t value;
    uint8_t bytes;
};

Utf8Scalar decode_scalar(std::string_view input) {
    const auto lead = static_cast<uint8_t>(input.front());
    if (lead < 0x80) return {lead, 1};
    constexpr Utf8Scalar replacement{0xfffd, 1};
    if (lead < 0xc2 || lead > 0xf4) return replacement;
    const uint8_t length = lead < 0xe0 ? 2 : lead < 0xf0 ? 3 : 4;
    if (input.size() < length) return replacement;
    uint32_t scalar = lead & (0x7fu >> length);
    for (uint8_t i = 1; i < length; ++i) {
        const auto byte = static_cast<uint8_t>(input[i]);
        if ((byte & 0xc0) != 0x80) return replacement;
        scalar = (scalar << 6) | (byte & 0x3f);
    }
    constexpr uint32_t minimum[] = {0, 0x80, 0x800, 0x10000};
    if (scalar < minimum[length - 1] || scalar > 0x10ffff ||
        (scalar >= 0xd800 && scalar <= 0xdfff)) return replacement;
    return {scalar, length};
}

} // namespace

bool ShapedTextRun::next(ShapedGlyph& glyph) noexcept {
    while (!done()) {
        const size_t origin = offset_;
        const auto scalar = decode_scalar(text_.substr(offset_));
        offset_ += scalar.bytes;
        if (scalar.value == '\n') {
            ++line_;
            x_ = 0;
            continue;
        }
        const float advance = scalar.value == '\t' ? 4 * advance_ : advance_;
        if (x_ > 0 && x_ + advance > width_) {
            ++line_;
            x_ = 0;
        }
        glyph = {scalar.value, origin, scalar.bytes, x_, static_cast<float>(line_) * line_height_, advance};
        x_ += advance;
        return true;
    }
    return false;
}

size_t ShapedTextRun::read(std::span<ShapedGlyph> output) noexcept {
    size_t count = 0;
    while (count < output.size() && next(output[count])) ++count;
    return count;
}

void LayoutPipeline::validate_style(const Style& s) {
    const float numbers[] = {
        s.width, s.height, s.min_width, s.min_height, s.max_width, s.max_height, s.flex,
        s.gap, s.border_width, s.padding.top, s.padding.right, s.padding.bottom,
        s.padding.left, s.margin.top, s.margin.right, s.margin.bottom, s.margin.left,
        s.overlay_x, s.overlay_y, s.font_size, s.composite.a, s.composite.b, s.composite.c,
        s.composite.d, s.composite.tx, s.composite.ty, s.composite.opacity,
        s.composite.scroll_x, s.composite.scroll_y, s.paint.radius,
    };
    if (!std::all_of(std::begin(numbers), std::end(numbers), [](float n) { return std::isfinite(n); }) ||
        s.font_size <= 0 || s.flex < 0 || s.border_width < 0 ||
        s.padding.top < 0 || s.padding.right < 0 || s.padding.bottom < 0 || s.padding.left < 0) {
        throw std::invalid_argument("invalid UI style");
    }
}

TextFingerprint TextFingerprint::of(std::string_view text) noexcept {
    uint64_t hash = 14695981039346656037ull;
    for (const unsigned char byte : text) {
        hash = (hash ^ byte) * 1099511628211ull;
    }
    return {hash, text.size()};
}

ShapedTextCache::ShapedTextCache(size_t capacity, TextMeasure measure)
    : entries_(capacity), buckets_(std::max(size_t{1}, capacity) * 2, none), measure_(measure) {}

size_t ShapedTextCache::bucket(const Key& k) const noexcept {
    uint64_t hash = k.content.hash;
    for (uint64_t part : {uint64_t{k.content.length}, uint64_t{k.font_token},
                          uint64_t{std::bit_cast<uint32_t>(k.font_size)}, uint64_t{k.width_bucket}}) {
        hash = (hash ^ part) * 1099511628211ull;
    }
    return (hash ^ k.native) % buckets_.size();
}

void ShapedTextCache::promote(size_t index) noexcept {
    if (index == newest_) return;
    Entry& e = entries_[index];
    if (e.newer != none) entries_[e.newer].older = e.older;
    if (e.older != none) entries_[e.older].newer = e.newer;
    if (index == oldest_) oldest_ = e.newer;
    e.newer = none;
    e.older = newest_;
    if (newest_ != none) entries_[newest_].newer = index;
    newest_ = index;
    if (oldest_ == none) oldest_ = index;
}

ShapedText ShapedTextCache::measure(std::string_view text, uint32_t font, float size, float width) {
    return measure(text, TextFingerprint::of(text), font, size, width);
}

ShapedText ShapedTextCache::measure(std::string_view text, TextFingerprint content,
                                   uint32_t font, float size, float width) {
    return measure_impl(text, content, font, size, width, measure_);
}

ShapedText ShapedTextCache::measure_impl(std::string_view text, TextFingerprint content,
                                        uint32_t font, float size, float width,
                                        TextMeasure measure) {
    const Key key{content, font, size, width_bucket(width), measure != nullptr};
    const auto bucket_id = bucket(key);
    for (size_t i = buckets_[bucket_id]; i != none; i = entries_[i].bucket_next) {
        if (entries_[i].key == key) {
            ++hits_;
            promote(i);
            return entries_[i].shape;
        }
    }
    ++misses_;
    const float constraint = bucket_width(key.width_bucket);
    ShapedText shape{};
    if (measure) {
        shape = measure(text, font, size, constraint);
    } else if (!text.empty()) {
        ShapedTextRun run(text, glyph_advance(font, size), size * 1.2f, constraint);
        ShapedGlyph glyph{};
        while (run.next(glyph)) shape.w = std::max(shape.w, glyph.x + glyph.advance);
        shape.lines = run.line_ + 1;
        shape.h = static_cast<float>(shape.lines) * run.line_height_;
    }
    if (entries_.empty()) return shape;

    size_t index = size_;
    if (size_ < entries_.size()) {
        ++size_;
    } else {
        index = oldest_;
        size_t* link = &buckets_[bucket(entries_[index].key)];
        while (*link != index) link = &entries_[*link].bucket_next;
        *link = entries_[index].bucket_next;
    }
    Entry& entry = entries_[index];
    entry.key = key;
    entry.shape = shape;
    entry.bucket_next = buckets_[bucket_id];
    buckets_[bucket_id] = index;
    promote(index);
    return shape;
}

ShapedTextRun ShapedTextCache::shape(std::string_view text, TextFingerprint content,
                                    uint32_t font, float size, float width) {
    ShapedTextRun run(text, glyph_advance(font, size), size * 1.2f, bucket_width(width_bucket(width)));
    run.bounds_ = measure_impl(text, content, font, size, width, nullptr);
    return run;
}

void* LayoutPipeline::FrameMemory::do_allocate(size_t bytes, size_t alignment) {
    auto* result = std::pmr::new_delete_resource()->allocate(bytes, alignment);
    ++allocations;
    return result;
}

void LayoutPipeline::FrameMemory::do_deallocate(void* p, size_t bytes, size_t alignment) {
    std::pmr::new_delete_resource()->deallocate(p, bytes, alignment);
}

LayoutPipeline::LayoutPipeline(Viewport viewport, size_t cache_capacity, TextMeasure measure)
    : viewport_(viewport),
      dirty_{std::pmr::vector<NodeId>{&frame_memory_}, std::pmr::vector<NodeId>{&frame_memory_},
             std::pmr::vector<NodeId>{&frame_memory_}, std::pmr::vector<NodeId>{&frame_memory_}},
      text_cache_(cache_capacity, measure) {
    validate_viewport(viewport);
}

LayoutPipeline::Node& LayoutPipeline::require_node(NodeId id) {
    auto& n = get(id);
    if (n.removed) throw std::out_of_range("removed UI node");
    return n;
}

const RetainedNode& LayoutPipeline::node(NodeId id) const {
    const auto& n = get(id);
    if (n.removed) throw std::out_of_range("removed UI node");
    return n;
}

bool LayoutPipeline::contains(NodeId id) const {
    const auto found = nodes_.find(id);
    return found != nodes_.end() && !found->second.removed;
}

void LayoutPipeline::reserve_frame(size_t nodes, size_t strings, size_t tree_changes) {
    // A node can emit at most five property ops. Tree ops are budgeted separately.
    constexpr size_t max_bytes = UINT32_MAX;
    constexpr size_t header = sizeof(KeelMountBatchHeader), op = sizeof(KeelMountOp);
    if (strings > max_bytes - header || nodes > (max_bytes - header - strings) / (5 * op) ||
        tree_changes > (max_bytes - header - strings - nodes * 5 * op) / op) {
        throw std::length_error("UI frame exceeds MountBatch ABI");
    }
    const auto bytes = header + (nodes * 5 + tree_changes) * op + strings;
    if (bytes > arena_.capacity()) arena_.reserve(std::max(bytes, std::min(max_bytes, arena_.capacity() * 2)));
    const auto reserve = [](auto& v, size_t count) {
        if (count > v.capacity()) v.reserve(std::max(count, v.capacity() * 2));
    };
    for (auto& queue : dirty_) reserve(queue, nodes);
    for (auto* v : {&retired_, &prepaint_, &overlap_, &overlap_scratch_}) reserve(*v, nodes);
    reserve(tree_changes_, tree_changes);
}

NodeId LayoutPipeline::create_node(NodeId parent, NodeSpec spec, NodeId before) {
    if ((parent == kNoNode && (root_ != kNoNode || before != kNoNode)) ||
        (parent != kNoNode && !contains(parent)) ||
        (before != kNoNode && require_node(before).parent != parent)) {
        throw std::invalid_argument("invalid UI node placement");
    }
    if (next_id_ == kNoNode) throw std::length_error("UI node IDs exhausted");
    const uint32_t depth = parent == kNoNode ? 1 : get(parent).depth + 1;
    if (depth > view_backend::kMaxViewDepth) throw std::length_error("UI tree exceeds maximum depth");
    validate_style(spec.style);
    const size_t strings = string_bytes_ + spec.name.size() + spec.text.size();
    reserve_frame(nodes_.size() + 1, strings, tree_changes_.size() + 1);
    const NodeId id = next_id_++;
    auto& n = nodes_.try_emplace(id).first->second;
    static_cast<NodeSpec&>(n) = std::move(spec);
    n.depth = depth;
    n.declared_boundaries = n.boundary_flags;
    // Older HIR used the rigid flag for every flex child. Derive it from layout instead.
    if (n.style.flex > 0) n.declared_boundaries &= ~BOUNDARY_RELAYOUT_RIGID;
    n.fingerprint = TextFingerprint::of(n.text);
    n.hitbox.node_id = id;
    link(id, parent, before);
    n.boundary_flags = boundaries(n);
    string_bytes_ = strings;
    update_layers(id, parent == kNoNode ? id : get(parent).repaint_layer);
    tree_changes_.push_back({CreateNode, id, {parent, before}});
    queue(id, DIRTY_PAINT);
    queue(id, DIRTY_COMPOSITE);
    mark_dirty(parent == kNoNode ? id : parent, DIRTY_TREE);
    return id;
}

void LayoutPipeline::link(NodeId id, NodeId parent, NodeId before) {
    auto& n = get(id);
    n.parent = parent;
    if (parent == kNoNode) {
        root_ = id;
        return;
    }
    auto& p = get(parent);
    n.prev_sibling = before == kNoNode ? p.last_child : get(before).prev_sibling;
    n.next_sibling = before;
    if (n.prev_sibling != kNoNode) get(n.prev_sibling).next_sibling = id;
    else p.first_child = id;
    if (before != kNoNode) get(before).prev_sibling = id;
    else p.last_child = id;
}

void LayoutPipeline::unlink(NodeId id) {
    auto& n = get(id);
    if (n.parent == kNoNode) {
        root_ = kNoNode;
        return;
    }
    auto& p = get(n.parent);
    if (n.prev_sibling != kNoNode) get(n.prev_sibling).next_sibling = n.next_sibling;
    else p.first_child = n.next_sibling;
    if (n.next_sibling != kNoNode) get(n.next_sibling).prev_sibling = n.prev_sibling;
    else p.last_child = n.prev_sibling;
}

void LayoutPipeline::retire_subtree(NodeId id) {
    auto& n = get(id);
    for (NodeId child = n.first_child; child != kNoNode; child = get(child).next_sibling) {
        retire_subtree(child);
    }
    n.removed = true;
    overflow_count_ -= n.overflow;
    overlap_count_ -= n.overlap;
    retired_.push_back(id);
}

void LayoutPipeline::remove_node(NodeId id) {
    const NodeId parent = require_node(id).parent;
    reserve_frame(nodes_.size(), string_bytes_, tree_changes_.size() + 1);
    unlink(id);
    retire_subtree(id);
    tree_changes_.push_back({RemoveNode, id, {parent, kNoNode}});
    if (parent != kNoNode) mark_dirty(parent, DIRTY_TREE);
}

void LayoutPipeline::reorder_children(NodeId parent, std::span<const NodeId> order) {
    const auto& p = require_node(parent);
    if (order.empty() && p.first_child == kNoNode) return;
    std::unordered_map<NodeId, size_t> old_positions;
    old_positions.reserve(order.size());
    for (NodeId id = p.first_child; id != kNoNode; id = get(id).next_sibling) {
        const size_t pos = old_positions.size();
        old_positions.emplace(id, pos);
    }
    if (old_positions.size() != order.size()) throw std::invalid_argument("incomplete UI child order");

    std::vector<size_t> positions, tails;
    positions.reserve(order.size());
    tails.reserve(order.size());
    std::vector<size_t> previous(order.size(), order.size());
    for (size_t i = 0; i < order.size(); ++i) {
        auto old = old_positions.find(order[i]);
        if (old == old_positions.end()) throw std::invalid_argument("unknown or duplicate UI child");
        const size_t pos = old->second;
        old_positions.erase(old);
        positions.push_back(pos);
        const auto tail = std::lower_bound(tails.begin(), tails.end(), pos, [&](size_t j, size_t v) {
            return positions[j] < v;
        });
        if (tail != tails.begin()) previous[i] = *(tail - 1);
        if (tail == tails.end()) tails.push_back(i);
        else *tail = i;
    }
    if (tails.size() == order.size()) return;
    reserve_frame(nodes_.size(), string_bytes_, tree_changes_.size() + order.size() - tails.size());
    size_t keep = tails.back();
    NodeId before = kNoNode;
    for (size_t i = order.size(); i-- > 0;) {
        const NodeId id = order[i];
        if (i == keep) {
            keep = previous[i];
        } else {
            unlink(id);
            link(id, parent, before);
            tree_changes_.push_back({MoveNode, id, {parent, before}});
        }
        before = id;
    }
    mark_dirty(parent, DIRTY_TREE);
}

void LayoutPipeline::set_style(NodeId id, Style style) {
    auto& n = require_node(id);
    validate_style(style);
    Style old = n.style;
    if (style == old) return;
    const uint8_t old_flags = n.boundary_flags;
    n.style = style;
    n.boundary_flags = boundaries(n);
    if ((old_flags ^ n.boundary_flags) & BOUNDARY_REPAINT_LAYER) {
        n.layer_dirty = true;
        update_layers(id, n.parent == kNoNode ? id : get(n.parent).repaint_layer);
        queue(id, DIRTY_PAINT);
    }
    if (old.paint != style.paint) mark_dirty(id, DIRTY_PAINT);
    if (old.composite != style.composite) {
        const auto& a = old.composite;
        const auto& b = style.composite;
        if (std::tie(a.a, a.b, a.c, a.d, a.tx, a.ty, a.scroll_x, a.scroll_y) !=
            std::tie(b.a, b.b, b.c, b.d, b.tx, b.ty, b.scroll_x, b.scroll_y)) schedule_prepaint(id);
        queue(id, DIRTY_COMPOSITE);
    }
    if (old.font_token != style.font_token || old.font_size != style.font_size) n.text_dirty = true;
    const bool external = !same_external_size(old, style);
    old.paint = style.paint;
    old.composite = style.composite;
    old.repaint_boundary = style.repaint_boundary;
    if (old != style) {
        // A boundary's external sizing is negotiated by its parent. Its
        // internal dirtiness still stops at the first rigid ancestor.
        mark_dirty(external && n.parent != kNoNode ? n.parent : id, DIRTY_LAYOUT);
    }
}

void LayoutPipeline::set_text(NodeId id, std::string_view text) {
    auto& n = require_node(id);
    if (n.text == text) return;
    const size_t strings = string_bytes_ - n.text.size() + text.size();
    reserve_frame(nodes_.size(), strings, tree_changes_.size());
    n.text.assign(text);
    string_bytes_ = strings;
    n.fingerprint = TextFingerprint::of(n.text);
    n.text_dirty = true;
    mark_dirty(id, DIRTY_LAYOUT);
}

void LayoutPipeline::resize(Viewport viewport) {
    validate_viewport(viewport);
    if (viewport == viewport_) return;
    viewport_ = viewport;
    if (root_ != kNoNode) queue(root_, DIRTY_LAYOUT);
}

void LayoutPipeline::queue(NodeId id, DirtyTier tier) {
    auto& n = get(id);
    if (!(n.pending & bit(tier))) {
        n.pending |= bit(tier);
        dirty_[static_cast<size_t>(tier)].push_back(id);
    }
}

bool LayoutPipeline::definite_extent(const Node& node, bool width) const {
    // Follow inherited constraints back to an explicit extent or the viewport.
    for (const Node* n = &node; n->parent != kNoNode;) {
        const auto& parent = get(n->parent);
        const bool main = width == (parent.style.direction == Direction::Row);
        const bool overlay = n->primitive == PrimitiveKind::Overlay;
        const bool unbounded = main && scrolls(parent.primitive) && !overlay;
        const bool flexed = main && n->style.flex > 0 && !unbounded && !overlay;
        if (!flexed) {
            if ((width ? n->style.width : n->style.height) >= 0) return true;
            const bool stretched = !main && parent.style.align == Align::Stretch;
            if (!stretched && !(sized_by_parent(*n) && !unbounded)) return false;
        }
        n = &parent;
    }
    return true; // The root is sized by its style or the viewport.
}

bool LayoutPipeline::relayout_stops_here(const Node& node) const {
    const auto& style = node.style;
    if ((style.width >= 0 && style.height >= 0) || sized_by_parent(node)) return true;
    if (style.flex <= 0) return (node.declared_boundaries & BOUNDARY_RELAYOUT_RIGID) != 0;
    if (node.parent == kNoNode) return false;
    const auto& parent = get(node.parent);
    if (scrolls(parent.primitive)) return false;
    const bool row = parent.style.direction == Direction::Row;
    const bool cross_solved = (row ? style.height : style.width) >= 0 ||
                              (parent.style.align == Align::Stretch && definite_extent(parent, !row));
    return cross_solved && definite_extent(parent, row);
}

uint8_t LayoutPipeline::boundaries(const Node& node) const {
    uint8_t flags = node.declared_boundaries & ~BOUNDARY_RELAYOUT_RIGID;
    if (relayout_stops_here(node)) flags |= BOUNDARY_RELAYOUT_RIGID;
    if (node.style.repaint_boundary || scrolls(node.primitive)) flags |= BOUNDARY_REPAINT_LAYER;
    return flags;
}

void LayoutPipeline::mark_dirty(NodeId id, DirtyTier tier) {
    require_node(id);
    switch (tier) {
    case DIRTY_PAINT:
        get(id).paint_dirty = true;
        [[fallthrough]];
    case DIRTY_COMPOSITE:
        queue(id, tier);
        return;
    case DIRTY_LAYOUT:
    case DIRTY_TREE:
        for (const auto* n = &get(id); n->parent != kNoNode && !relayout_stops_here(*n); n = &get(id)) {
            id = n->parent;
        }
        queue(id, tier);
        return;
    }
    throw std::invalid_argument("invalid UI dirty tier");
}

void LayoutPipeline::update_layers(NodeId id, NodeId inherited) {
    auto& n = get(id);
    n.repaint_layer = (n.boundary_flags & BOUNDARY_REPAINT_LAYER) ? id : inherited;
    for (NodeId child = n.first_child; child != kNoNode; child = get(child).next_sibling) {
        update_layers(child, n.repaint_layer);
    }
}

void LayoutPipeline::repaint(NodeId id) {
    auto& layer = get(get(id).repaint_layer);
    if (layer.paint_frame != frame_) {
        layer.paint_frame = frame_;
        ++trace_.repaint_layers;
    }
}

void LayoutPipeline::emit(NodeId id, MountOpcode opcode) {
    auto& n = get(id);
    KeelMountOp op{};
    std::memset(&op, 0, sizeof(op));
    op.opcode = static_cast<uint8_t>(opcode);
    op.node_id = id;
    switch (opcode) {
    case SetComposite: op.payload.composite = n.style.composite; ++trace_.composite_ops; break;
    case SetPaint: op.payload.paint = n.style.paint; break;
    case SetBounds: op.payload.bounds = {n.bounds, n.style.border_width}; break;
    case SetText: op.payload.text = {arena_.copy_string(n.text), n.style.font_token, n.style.font_size}; break;
    case SetRepaintLayer: op.payload.repaint_layer = (n.boundary_flags & BOUNDARY_REPAINT_LAYER) != 0; break;
    default: throw std::logic_error("invalid UI property operation");
    }
    arena_.push(op);
}

void LayoutPipeline::emit_tree(const TreeChange& change) {
    auto& n = get(change.id);
    KeelMountOp op{};
    std::memset(&op, 0, sizeof(op));
    op.opcode = static_cast<uint8_t>(change.opcode);
    op.node_id = change.id;
    if (change.opcode == CreateNode) {
        n.boundary_flags = boundaries(n);
        op.payload.create = {change.placement, n.structural_slot_id, static_cast<uint8_t>(n.primitive),
                             static_cast<uint8_t>(n.role), n.boundary_flags, 0, arena_.copy_string(n.name)};
    } else if (change.opcode == MoveNode) {
        op.payload.move = change.placement;
    }
    arena_.push(op);
    if (!n.removed) repaint(change.id);
    else if (change.opcode == RemoveNode && contains(change.placement.parent)) {
        repaint(change.placement.parent);
    }
}

bool LayoutPipeline::covered(NodeId id, uint8_t flags) const {
    for (id = get(id).parent; id != kNoNode; id = get(id).parent) {
        if (get(id).pending & flags) return true;
    }
    return false;
}

Viewport LayoutPipeline::measure(NodeId id, Viewport available) {
    auto& n = get(id);
    if (n.measure_frame == frame_ && n.measure_offer == available) return n.measured;
    const auto& s = n.style;
    Viewport result{s.width, s.height};
    if (sized_by_parent(n)) {
        if (result.w < 0 && std::isfinite(available.w)) result.w = available.w;
        if (result.h < 0 && std::isfinite(available.h)) result.h = available.h;
    }
    const bool auto_w = result.w < 0, auto_h = result.h < 0;
    if (auto_w || auto_h) {
        const float pad_x = s.padding.left + s.padding.right + 2 * s.border_width;
        const float pad_y = s.padding.top + s.padding.bottom + 2 * s.border_width;
        const Viewport limit_box = clamp_size(s, {auto_w ? available.w : result.w, auto_h ? available.h : result.h});
        const Viewport inner{std::max(0.0f, limit_box.w - pad_x), std::max(0.0f, limit_box.h - pad_y)};
        Viewport content{};
        if (has_text(n.primitive)) {
            const auto shape = text_cache_.measure(n.text, n.fingerprint, s.font_token, s.font_size, inner.w);
            content = {shape.w, shape.h};
        } else {
            const Axis axis{s.direction == Direction::Row};
            float main = 0, cross = 0;
            size_t count = 0;
            for (NodeId child = n.first_child; child != kNoNode; child = get(child).next_sibling) {
                const auto& c = get(child);
                if (c.primitive == PrimitiveKind::Overlay) continue;
                const auto& margin = c.style.margin;
                const auto size = measure(child, {std::max(0.0f, inner.w - margin.left - margin.right),
                                                  std::max(0.0f, inner.h - margin.top - margin.bottom)});
                main += axis.main(size) + axis.margin(margin);
                cross = std::max(cross, axis.cross(size) + axis.cross_margin(margin));
                ++count;
            }
            if (count > 1) main += static_cast<float>(count - 1) * s.gap;
            content = axis.size(main, cross);
        }
        if (auto_w) result.w = content.w + pad_x;
        if (auto_h) result.h = content.h + pad_y;
    }
    n.measure_frame = frame_;
    n.measure_offer = available;
    n.measured = clamp_size(s, result);
    return n.measured;
}

void LayoutPipeline::layout(NodeId id, Rect rect) {
    auto& n = get(id);
    const auto& s = n.style;
    if (s.flex > 0) n.boundary_flags = boundaries(n);
    n.layout_frame = frame_;
    ++trace_.relayout_nodes;
    if (n.bounds != rect || n.sent_border_width != s.border_width) n.bounds_dirty = true;
    n.bounds = rect;
    const Rect inner = inset({0, 0, rect.w, rect.h}, s);
    if (has_text(n.primitive)) {
        const auto shaped = text_cache_.measure(n.text, n.fingerprint, s.font_token, s.font_size, inner.w);
        n.text_overflow = outside({inner.x, inner.y, shaped.w, shaped.h}, inner);
    }
    if (n.bounds_dirty) {
        emit(id, SetBounds);
        n.bounds_dirty = false;
        n.sent_border_width = s.border_width;
        repaint(id);
    }
    if (n.text_dirty) {
        if (has_text(n.primitive) || !n.text.empty() || n.mounted) {
            emit(id, SetText);
            repaint(id);
        }
        n.text_dirty = false;
    }
    if (n.first_child == kNoNode) return;

    const Axis axis{s.direction == Direction::Row};
    const Viewport inside{inner.w, inner.h};
    const float available_main = axis.main(inside);
    float occupied = 0, weights = 0;
    size_t flow_count = 0;
    for (NodeId child = n.first_child; child != kNoNode; child = get(child).next_sibling) {
        auto& c = get(child);
        if (c.primitive == PrimitiveKind::Overlay) continue;
        const Style& cs = c.style;
        const float cross = std::max(0.0f, axis.cross(inside) - axis.cross_margin(cs.margin));
        const float main_offer = scrolls(n.primitive) ? infinity :
                                 std::max(0.0f, available_main - axis.margin(cs.margin));
        c.flex_extent = cs.flex > 0 && !scrolls(n.primitive)
                          ? axis.main(clamp_size(cs, {0, 0}))
                          : axis.main(measure(child, axis.size(main_offer, cross)));
        if (!scrolls(n.primitive)) weights += cs.flex;
        occupied += c.flex_extent + axis.margin(cs.margin);
        ++flow_count;
    }
    if (flow_count > 1) occupied += static_cast<float>(flow_count - 1) * s.gap;
    float remaining = std::max(0.0f, available_main - occupied);
    // Redistribute space left over by max-constrained flex children.
    while (remaining > 0 && weights > 0) {
        const float unit = remaining / weights;
        float used = 0, active = 0;
        for (NodeId child = n.first_child; child != kNoNode; child = get(child).next_sibling) {
            auto& c = get(child);
            if (c.primitive == PrimitiveKind::Overlay || c.style.flex <= 0) continue;
            const float requested = c.flex_extent + unit * c.style.flex;
            const float next = axis.main(clamp_size(c.style, axis.size(requested, 0)));
            used += next - c.flex_extent;
            c.flex_extent = next;
            if (next == requested) active += c.style.flex;
        }
        remaining = std::max(0.0f, remaining - used);
        if (active >= weights || used <= 0) break;
        weights = active;
    }

    float position = axis.main({inner.x, inner.y}), gap = s.gap;
    const float cross_start = axis.cross({inner.x, inner.y});
    switch (s.justify) {
    case Justify::Center: position += remaining / 2; break;
    case Justify::End: position += remaining; break;
    case Justify::SpaceBetween:
        if (flow_count > 1) gap += remaining / static_cast<float>(flow_count - 1);
        break;
    case Justify::SpaceAround:
        if (flow_count > 0) {
            const float space = remaining / static_cast<float>(flow_count);
            gap += space;
            position += space / 2;
        }
        break;
    case Justify::SpaceEvenly: {
        const float space = remaining / static_cast<float>(flow_count + 1);
        gap += space;
        position += space;
        break;
    }
    case Justify::Start: break;
    }

    uint32_t z_flow = 0, z_overlay = static_cast<uint32_t>(flow_count);
    for (NodeId child = n.first_child; child != kNoNode; child = get(child).next_sibling) {
        auto& c = get(child);
        const auto& cs = c.style;
        if (c.primitive == PrimitiveKind::Overlay) {
            const auto size = measure(child, inside);
            c.hitbox.z_index = z_overlay++;
            layout(child, {inner.x + cs.overlay_x + cs.margin.left, inner.y + cs.overlay_y + cs.margin.top,
                           size.w, size.h});
            continue;
        }
        const float cross_space = std::max(0.0f, axis.cross(inside) - axis.cross_margin(cs.margin));
        const bool auto_cross = axis.cross({cs.width, cs.height}) < 0;
        const float cross_extent = auto_cross && s.align == Align::Stretch
            ? axis.cross(clamp_size(cs, axis.size(0, cross_space)))
            : axis.cross(measure(child, axis.size(c.flex_extent, cross_space)));
        float offset = axis.cross_leading(cs.margin);
        if (s.align == Align::Center) offset += (cross_space - cross_extent) / 2;
        if (s.align == Align::End || s.align == Align::Baseline) offset += cross_space - cross_extent;
        position += axis.leading(cs.margin);
        c.hitbox.z_index = z_flow++;
        layout(child, axis.rect(position, cross_start + offset, c.flex_extent, cross_extent));
        position += c.flex_extent + axis.trailing(cs.margin) + gap;
    }
}

void LayoutPipeline::schedule_prepaint(NodeId id) {
    auto& n = get(id);
    if (n.prepaint_frame != frame_ + 1) {
        n.prepaint_frame = frame_ + 1;
        prepaint_.push_back(id);
    }
}

void LayoutPipeline::schedule_overlap(NodeId id) {
    auto& n = get(id);
    if (n.overlap_frame != frame_) {
        n.overlap_frame = frame_;
        overlap_.push_back(id);
    }
}

void LayoutPipeline::prepaint(NodeId id) {
    const auto& n = get(id);
    if (n.parent == kNoNode) {
        prepaint(id, identity, {0, 0, viewport_.w, viewport_.h});
    } else {
        const auto& p = get(n.parent);
        const auto& s = p.style.composite;
        const auto origin = multiply(p.world, {1, 0, 0, 1, -s.scroll_x, -s.scroll_y, 1, 0, 0});
        prepaint(id, origin, p.clip);
    }
}

void LayoutPipeline::prepaint(NodeId id, const Composite& parent, Rect clip) {
    auto& n = get(id);
    auto local = n.style.composite;
    local.tx += n.bounds.x;
    local.ty += n.bounds.y;
    n.world = multiply(parent, local);
    const Rect world_box = transformed({n.bounds.w, n.bounds.h}, n.world);
    const Rect visible = intersection(world_box, clip);
    const bool is_scroll = scrolls(n.primitive);
    n.clip = is_scroll ? visible : clip;
    const auto p = n.parent;
    if (p != kNoNode && visible != n.hitbox.rect) schedule_overlap(p);
    n.hitbox.rect = visible;
    const Rect container = p == kNoNode ? Rect{0, 0, viewport_.w, viewport_.h}
                                        : Rect{0, 0, get(p).bounds.w, get(p).bounds.h};
    const bool overflow = n.text_overflow ||
                          ((p == kNoNode || !scrolls(get(p).primitive)) && outside(n.bounds, container));
    overflow_count_ -= n.overflow;
    overflow_count_ += overflow;
    n.overflow = overflow;
    if (n.layout_frame == frame_) schedule_overlap(id);
    const auto scrolled = multiply(n.world, {1, 0, 0, 1, -local.scroll_x, -local.scroll_y, 1, 0, 0});
    for (NodeId child = n.first_child; child != kNoNode; child = get(child).next_sibling) {
        prepaint(child, scrolled, n.clip);
    }
}

void LayoutPipeline::check_overlap(NodeId id) {
    auto& n = get(id);
    auto& visible = overlap_scratch_;
    visible.clear();
    for (NodeId child = n.first_child; child != kNoNode; child = get(child).next_sibling) {
        const auto box = get(child).hitbox.rect;
        if (box.w > 0 && box.h > 0) visible.push_back(child);
    }
    const bool row = n.style.direction == Direction::Row;
    const auto start = [&](NodeId child) {
        const auto rect = get(child).hitbox.rect;
        return row ? rect.x : rect.y;
    };
    std::sort(visible.begin(), visible.end(), [&](NodeId a, NodeId b) { return start(a) < start(b); });
    bool overlap = false;
    for (size_t i = 0; i < visible.size() && !overlap; ++i) {
        const auto a = get(visible[i]).hitbox.rect;
        const float end = row ? a.x + a.w : a.y + a.h;
        for (size_t j = i + 1; j < visible.size() && separated(start(visible[j]), end); ++j) {
            const auto box = intersection(a, get(visible[j]).hitbox.rect);
            if (separated(box.x, box.x + box.w) && separated(box.y, box.y + box.h)) {
                overlap = true;
                break;
            }
        }
    }
    overlap_count_ -= n.overlap;
    overlap_count_ += overlap;
    n.overlap = overlap;
}

MountBatch LayoutPipeline::commit() {
    const size_t allocations = frame_memory_.allocations;
    ++frame_;
    trace_frame_ = frame_;
    trace_ = {};
    for (const auto& change : tree_changes_) emit_tree(change);

    for (auto tier : {DIRTY_TREE, DIRTY_LAYOUT}) {
        for (NodeId id : dirty_[static_cast<size_t>(tier)]) {
            auto& n = get(id);
            if (n.removed || n.layout_frame == frame_ || covered(id, layout_bits)) continue;
            Rect rect = n.bounds;
            if (id == root_) {
                const auto& s = n.style;
                const auto size = clamp_size(s, {s.width < 0 ? viewport_.w - s.margin.left - s.margin.right : s.width,
                                                 s.height < 0 ? viewport_.h - s.margin.top - s.margin.bottom : s.height});
                rect = {s.margin.left, s.margin.top, size.w, size.h};
            }
            layout(id, rect);
            // schedule_prepaint uses next-frame stamps during mutations.
            if (n.prepaint_frame != frame_) {
                n.prepaint_frame = frame_;
                prepaint_.push_back(id);
            }
        }
    }
    for (NodeId id : prepaint_) {
        const auto& n = get(id);
        if (n.removed) continue;
        auto parent = n.parent;
        while (parent != kNoNode && get(parent).prepaint_frame != frame_) parent = get(parent).parent;
        if (parent == kNoNode) prepaint(id);
    }
    for (NodeId id : overlap_) check_overlap(id);

    for (NodeId id : dirty_[static_cast<size_t>(DIRTY_PAINT)]) {
        auto& n = get(id);
        if (n.removed) continue;
        if (n.layer_dirty) {
            if (n.mounted || (n.boundary_flags & BOUNDARY_REPAINT_LAYER)) emit(id, SetRepaintLayer);
            n.layer_dirty = false;
        }
        if (n.paint_dirty) {
            emit(id, SetPaint);
            n.paint_dirty = false;
        }
        repaint(id);
        n.mounted = true;
    }
    for (NodeId id : dirty_[static_cast<size_t>(DIRTY_COMPOSITE)]) {
        if (!get(id).removed) emit(id, SetComposite);
    }

    const auto batch = arena_.seal();
    trace_.mount_ops = batch.size();
    for (auto& queue : dirty_) {
        for (NodeId id : queue) get(id).pending = 0;
        queue.clear();
    }
    for (NodeId id : retired_) {
        const auto& n = get(id);
        string_bytes_ -= n.text.size() + n.name.size();
        nodes_.erase(id);
    }
    retired_.clear();
    tree_changes_.clear();
    prepaint_.clear();
    overlap_.clear();
    trace_.heap_allocs = frame_memory_.allocations - allocations;
    return batch;
}

void LayoutPipeline::clear_trace() noexcept {
    trace_ = {};
    trace_frame_ = 0;
}

bool LayoutPipeline::visited_in_last_layout(NodeId id) const {
    return trace_frame_ != 0 && contains(id) && get(id).layout_frame == trace_frame_;
}

} // namespace keel::ui
