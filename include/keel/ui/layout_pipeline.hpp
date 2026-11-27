#pragma once

#include "keel/ui/mount_batch.hpp"
#include "keel/view_backend/view_hir.hpp"

#include <array>
#include <unordered_map>

namespace keel::ui {

using view_backend::BOUNDARY_RELAYOUT_RIGID;
using view_backend::BOUNDARY_REPAINT_LAYER;
using view_backend::DirtyTier;
using view_backend::PrimitiveKind;

using Composite = KeelMountComposite;
using Paint = KeelMountPaint;

enum class Role : uint8_t {
    None, Group, Heading, Text, Button, Link, Image, List, ListItem, Option,
    TextBox, Dialog, Status,
};
enum class Direction : uint8_t { Row, Column };
enum class Align : uint8_t { Stretch, Start, Center, End, Baseline };
enum class Justify : uint8_t { Start, Center, End, SpaceBetween, SpaceAround, SpaceEvenly };

struct Viewport {
    float w, h;
    bool operator==(const Viewport&) const = default;
};

struct Edges {
    float top = 0, right = 0, bottom = 0, left = 0;
    static constexpr Edges all(float amount) noexcept { return {amount, amount, amount, amount}; }
    bool operator==(const Edges&) const = default;
};

struct Style {
    // Negative extents are auto. Overlay offsets are relative to its parent.
    float width = -1, height = -1;
    float min_width = 0, min_height = 0, max_width = -1, max_height = -1;
    float flex = 0, gap = 0, border_width = 0;
    Edges padding, margin;
    float overlay_x = 0, overlay_y = 0;
    Direction direction = Direction::Column;
    Align align = Align::Stretch;
    Justify justify = Justify::Start;
    bool sized_by_parent = false;
    bool repaint_boundary = false;
    bool window_drag = false;
    uint32_t font_token = 0;
    float font_size = 14;
    Composite composite{1, 0, 0, 1, 0, 0, 1, 0, 0};
    Paint paint{};
    bool operator==(const Style&) const = default;
};

struct NodeSpec {
    PrimitiveKind primitive = PrimitiveKind::View;
    Style style;
    Role role = Role::None;
    std::string name;
    std::string text;
    uint32_t structural_slot_id = 0;
    uint8_t boundary_flags = 0;
};

struct Hitbox {
    NodeId node_id = kNoNode;
    Rect rect{};
    uint32_t z_index = 0; // Paint order within the parent. Overlays follow in-flow siblings.
};

struct ShapedText {
    float w = 0, h = 0;
    size_t lines = 0;
    bool operator==(const ShapedText&) const = default;
};

using TextMeasure = ShapedText (*)(std::string_view text, uint32_t font_token,
                                   float font_size, float width);

struct ShapedGlyph {
    uint32_t scalar; // Unicode scalar ID used by the deterministic fallback.
    size_t byte_offset;
    uint8_t byte_length;
    float x, y, advance;
    bool operator==(const ShapedGlyph&) const = default;
};

// A cursor over a shaped run. It borrows the supplied UTF-8 bytes and stays
// valid across cache evictions. Reads use scratch storage supplied by the caller.
class ShapedTextRun {
public:
    [[nodiscard]] ShapedText bounds() const noexcept { return bounds_; }
    [[nodiscard]] bool done() const noexcept { return offset_ == text_.size(); }
    size_t read(std::span<ShapedGlyph> output) noexcept;

private:
    friend class ShapedTextCache;
    ShapedTextRun(std::string_view text, float advance, float line_height, float width) noexcept
        : text_(text), advance_(advance), line_height_(line_height), width_(width) {}
    bool next(ShapedGlyph& glyph) noexcept;

    std::string_view text_;
    ShapedText bounds_{};
    float advance_, line_height_, width_;
    size_t offset_ = 0, line_ = 0;
    float x_ = 0;
};

// Hash the UTF-8 content of a GermanString24 after decoding it, independent of
// inline vs. heap representation. Retained nodes compute this once per write.
struct TextFingerprint {
    uint64_t hash;
    size_t length;
    static TextFingerprint of(std::string_view text) noexcept;
    bool operator==(const TextFingerprint&) const = default;
};

class ShapedTextCache {
public:
    // The callback supplies layout metrics on cache misses. shape() continues
    // to use the deterministic glyph cursor and its own cached metrics.
    explicit ShapedTextCache(size_t capacity = 256, TextMeasure measure = nullptr);
    [[nodiscard]] ShapedText measure(std::string_view text, uint32_t font_token,
                                     float font_size, float width);
    [[nodiscard]] ShapedText measure(std::string_view text, TextFingerprint content,
                                     uint32_t font_token, float font_size, float width);
    [[nodiscard]] ShapedTextRun shape(std::string_view text, TextFingerprint content,
                                     uint32_t font_token, float font_size, float width);
    [[nodiscard]] size_t size() const noexcept { return size_; }
    [[nodiscard]] size_t capacity() const noexcept { return entries_.size(); }
    [[nodiscard]] uint64_t cache_hits() const noexcept { return hits_; }
    [[nodiscard]] uint64_t cache_misses() const noexcept { return misses_; }

private:
    static constexpr size_t none = std::numeric_limits<size_t>::max();
    struct Key {
        TextFingerprint content;
        uint32_t font_token;
        float font_size;
        uint32_t width_bucket;
        bool native;
        bool operator==(const Key&) const = default;
    };
    struct Entry {
        Key key{};
        ShapedText shape;
        size_t newer = none, older = none, bucket_next = none;
    };

    [[nodiscard]] size_t bucket(const Key& key) const noexcept;
    [[nodiscard]] ShapedText measure_impl(std::string_view text, TextFingerprint content,
                                          uint32_t font_token, float font_size, float width,
                                          TextMeasure measure);
    void promote(size_t index) noexcept;

    std::vector<Entry> entries_;
    std::vector<size_t> buckets_;
    TextMeasure measure_;
    size_t size_ = 0, newest_ = none, oldest_ = none;
    uint64_t hits_ = 0, misses_ = 0;
};

struct RetainedNode : NodeSpec {
    NodeId parent = kNoNode, first_child = kNoNode, next_sibling = kNoNode;
    Rect bounds{}; // Parent-local layout bounds.
    Hitbox hitbox;
};

struct FrameTrace {
    size_t mount_ops = 0;
    size_t relayout_nodes = 0;
    size_t repaint_layers = 0;
    size_t composite_ops = 0;
    size_t heap_allocs = 0; // Frame-owned heap allocations. Storage grows between commits.
};

class LayoutPipeline {
public:
    explicit LayoutPipeline(Viewport viewport, size_t text_cache_capacity = 256,
                            TextMeasure measure = nullptr);
    LayoutPipeline(const LayoutPipeline&) = delete;
    LayoutPipeline& operator=(const LayoutPipeline&) = delete;

    static void validate_style(const Style& style);
    NodeId create_node(NodeId parent, NodeSpec spec, NodeId before = kNoNode);
    void remove_node(NodeId id);
    // Reconcile the complete order of existing child IDs (stable keys).
    // Use create_node/remove_node for insertions/removals.
    void reorder_children(NodeId parent, std::span<const NodeId> order);
    void set_style(NodeId id, Style style);
    void set_text(NodeId id, std::string_view text);
    void resize(Viewport viewport);
    void mark_dirty(NodeId id, DirtyTier tier);

    [[nodiscard]] MountBatch commit();
    [[nodiscard]] MountBatch last_batch() const {
        return trace_frame_ == 0 ? MountBatch{} : arena_.last_batch();
    }
    [[nodiscard]] const FrameTrace& trace() const noexcept { return trace_; }
    void clear_trace() noexcept;
    [[nodiscard]] bool visited_in_last_layout(NodeId id) const;
    [[nodiscard]] bool has_layout_overflow() const noexcept { return overflow_count_ != 0; }
    [[nodiscard]] bool has_overlapping_hitboxes() const noexcept { return overlap_count_ != 0; }
    [[nodiscard]] NodeId root() const noexcept { return root_; }
    [[nodiscard]] const RetainedNode& node(NodeId id) const;
    [[nodiscard]] bool contains(NodeId id) const;
    [[nodiscard]] const ShapedTextCache& text_cache() const noexcept { return text_cache_; }

private:
    struct Node : RetainedNode {
        uint32_t depth = 1;
        uint8_t declared_boundaries = 0;
        uint8_t pending = 0;
        bool removed = false, mounted = false, text_dirty = true, bounds_dirty = true;
        bool layer_dirty = true, paint_dirty = true, overflow = false, overlap = false, text_overflow = false;
        NodeId last_child = kNoNode, prev_sibling = kNoNode, repaint_layer = kNoNode;
        uint64_t layout_frame = 0, paint_frame = 0, prepaint_frame = 0, overlap_frame = 0;
        uint64_t measure_frame = 0;
        Viewport measured{}, measure_offer{};
        float flex_extent = 0;
        float sent_border_width = 0;
        Rect clip{};
        Composite world{};
        TextFingerprint fingerprint{};
    };

    struct TreeChange {
        MountOpcode opcode;
        NodeId id;
        KeelMountPlacement placement;
    };

    Node& require_node(NodeId id);
    Node& get(NodeId id) { return nodes_.at(id); }
    const Node& get(NodeId id) const { return nodes_.at(id); }
    void reserve_frame(size_t nodes, size_t strings, size_t tree_changes);
    void link(NodeId id, NodeId parent, NodeId before);
    void unlink(NodeId id);
    void retire_subtree(NodeId id);
    void queue(NodeId id, DirtyTier tier);
    bool definite_extent(const Node& node, bool width) const;
    bool relayout_stops_here(const Node& node) const;
    uint8_t boundaries(const Node& node) const;
    void schedule_prepaint(NodeId id);
    void schedule_overlap(NodeId id);
    void update_layers(NodeId id, NodeId inherited);
    void repaint(NodeId id);
    void emit(NodeId id, MountOpcode opcode);
    void emit_tree(const TreeChange& change);
    void layout(NodeId id, Rect rect);
    Viewport measure(NodeId id, Viewport available);
    void prepaint(NodeId id);
    void prepaint(NodeId id, const Composite& parent, Rect clip);
    void check_overlap(NodeId id);
    bool covered(NodeId id, uint8_t flags) const;

    class FrameMemory final : public std::pmr::memory_resource {
    public:
        size_t allocations = 0;

    private:
        void* do_allocate(size_t bytes, size_t alignment) override;
        void do_deallocate(void* p, size_t bytes, size_t alignment) override;
        bool do_is_equal(const std::pmr::memory_resource& other) const noexcept override {
            return this == &other;
        }
    };

    Viewport viewport_;
    NodeId root_ = kNoNode, next_id_ = 1;
    std::unordered_map<NodeId, Node> nodes_;
    FrameMemory frame_memory_;
    std::array<std::pmr::vector<NodeId>, 4> dirty_;
    std::pmr::vector<TreeChange> tree_changes_{&frame_memory_};
    std::pmr::vector<NodeId> retired_{&frame_memory_}, prepaint_{&frame_memory_};
    std::pmr::vector<NodeId> overlap_{&frame_memory_}, overlap_scratch_{&frame_memory_};
    FrameArena arena_{4096, &frame_memory_};
    ShapedTextCache text_cache_;
    FrameTrace trace_;
    uint64_t frame_ = 0, trace_frame_ = 0;
    size_t string_bytes_ = 0, overflow_count_ = 0, overlap_count_ = 0;
};

} // namespace keel::ui
