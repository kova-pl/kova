#pragma once

#include <stdint.h>

/*
 * MountBatch v1 uses little-endian integers and IEEE-754 binary32 floats.
 * The header is followed by op_count fixed-size records and the string table.
 * Read structures with memcpy when the message address is unaligned.
 * IDs are frame-independent. Zero means no node. 'before' is a sibling ID
 * (zero appends). MoveNode reorders within its given parent. RemoveNode
 * removes a subtree. Coordinates in SetBounds are parent-local.
 */
enum {
    KEEL_MOUNT_MAGIC = 0x31424d4b, /* KMB1 */
    KEEL_MOUNT_VERSION = 1,
    KEEL_MOUNT_CREATE_NODE = 0,
    KEEL_MOUNT_REMOVE_NODE = 1,
    KEEL_MOUNT_MOVE_NODE = 2,
    KEEL_MOUNT_SET_COMPOSITE = 3,
    KEEL_MOUNT_SET_PAINT = 4,
    KEEL_MOUNT_SET_BOUNDS = 5,
    KEEL_MOUNT_SET_TEXT = 6,
    KEEL_MOUNT_SET_REPAINT_LAYER = 7
};

typedef struct KeelMountBatchHeader {
    uint32_t magic;
    uint16_t version;
    uint16_t reserved;
    uint32_t byte_size;
    uint32_t op_count;
} KeelMountBatchHeader;

typedef struct KeelMountString {
    uint32_t end_offset; /* byte_size minus the start of this slice */
    uint32_t length;     /* UTF-8 bytes, without a terminator */
} KeelMountString;

typedef struct KeelUiRect {
    float x, y, w, h;
#ifdef __cplusplus
    bool operator==(const KeelUiRect&) const = default;
#endif
} KeelUiRect;

typedef struct KeelMountPlacement {
    uint32_t parent;
    uint32_t before;
} KeelMountPlacement;

typedef struct KeelMountCreate {
    KeelMountPlacement placement;
    uint32_t structural_slot_id;
    uint8_t primitive;
    uint8_t role;
    uint8_t boundary_flags;
    uint8_t reserved;
    KeelMountString name;
} KeelMountCreate;

typedef struct KeelMountComposite {
    /* Local affine matrix: x' = a*x + c*y + tx, y' = b*x + d*y + ty. */
    float a, b, c, d, tx, ty;
    float opacity, scroll_x, scroll_y;
#ifdef __cplusplus
    bool operator==(const KeelMountComposite&) const = default;
#endif
} KeelMountComposite;

typedef struct KeelMountPaint {
    uint32_t bg, color, border_color, shadow, backdrop;
    float radius;
#ifdef __cplusplus
    bool operator==(const KeelMountPaint&) const = default;
#endif
} KeelMountPaint;

typedef struct KeelMountBounds {
    KeelUiRect rect;
    float border_width;
} KeelMountBounds;

typedef struct KeelMountText {
    KeelMountString text;
    uint32_t font_token;
    float font_size;
} KeelMountText;

typedef struct KeelMountOp {
    uint8_t opcode;
    uint8_t reserved[3];
    uint32_t node_id;
    union {
        KeelMountPlacement move;
        KeelMountCreate create;
        KeelMountComposite composite;
        KeelMountPaint paint;
        KeelMountBounds bounds;
        KeelMountText text;
        uint32_t repaint_layer; /* 0 = disabled, 1 = enabled */
        uint8_t bytes[36];
    } payload;
} KeelMountOp;

#ifdef __cplusplus
#include <bit>
#include <cstddef>
#include <cstring>
#include <limits>
#include <memory_resource>
#include <span>
#include <stdexcept>
#include <string_view>
#include <vector>

namespace keel::ui {

using NodeId = uint32_t;
inline constexpr NodeId kNoNode = 0;
using Rect = KeelUiRect;

enum class MountOpcode : uint8_t {
    CreateNode = KEEL_MOUNT_CREATE_NODE, RemoveNode = KEEL_MOUNT_REMOVE_NODE,
    MoveNode = KEEL_MOUNT_MOVE_NODE, SetComposite = KEEL_MOUNT_SET_COMPOSITE,
    SetPaint = KEEL_MOUNT_SET_PAINT, SetBounds = KEEL_MOUNT_SET_BOUNDS,
    SetText = KEEL_MOUNT_SET_TEXT, SetRepaintLayer = KEEL_MOUNT_SET_REPAINT_LAYER,
};

static_assert(std::endian::native == std::endian::little);
static_assert(sizeof(float) == 4 && std::numeric_limits<float>::is_iec559);
static_assert(sizeof(KeelMountBatchHeader) == 16);
static_assert(sizeof(KeelMountOp) == 44 && offsetof(KeelMountOp, payload) == 8);

// A borrowed view of a sealed message. The bytes can be copied as a single
// block for a host on another thread. Use an empty view before the first frame.
class MountBatch {
public:
    MountBatch() = default;
    explicit MountBatch(std::span<const std::byte> bytes) : bytes_(bytes) {
        const auto h = header();
        if (h.magic != KEEL_MOUNT_MAGIC || h.version != KEEL_MOUNT_VERSION ||
            h.reserved != 0 || h.byte_size != bytes_.size() ||
            h.op_count > (bytes_.size() - sizeof(h)) / sizeof(KeelMountOp)) {
            throw std::invalid_argument("invalid MountBatch header");
        }
        op_count_ = h.op_count;
    }

    [[nodiscard]] KeelMountBatchHeader header() const {
        KeelMountBatchHeader value{};
        if (bytes_.size() >= sizeof(value)) std::memcpy(&value, bytes_.data(), sizeof(value));
        return value;
    }

    [[nodiscard]] std::span<const std::byte> bytes() const noexcept { return bytes_; }
    [[nodiscard]] uint32_t size() const noexcept { return op_count_; }

    [[nodiscard]] KeelMountOp op(uint32_t index) const {
        if (index >= size()) throw std::out_of_range("MountBatch operation index");
        KeelMountOp value{};
        const size_t offset = sizeof(KeelMountBatchHeader) + size_t{index} * sizeof(value);
        std::memcpy(&value, bytes_.data() + offset, sizeof(value));
        return value;
    }

    [[nodiscard]] std::string_view string(KeelMountString slice) const {
        const size_t table = sizeof(KeelMountBatchHeader) + size_t{size()} * sizeof(KeelMountOp);
        if (bytes_.size() < table || slice.end_offset > bytes_.size() - table ||
            slice.length > slice.end_offset) {
            throw std::out_of_range("MountBatch string slice");
        }
        return {reinterpret_cast<const char*>(bytes_.data() + bytes_.size() - slice.end_offset),
                slice.length};
    }

private:
    std::span<const std::byte> bytes_;
    uint32_t op_count_ = 0;
};

// Ops bump from the front and strings from the back. Sealing makes the two
// regions adjacent with one copy. Reset rewinds both cursors in O(1).
class FrameArena {
public:
    explicit FrameArena(size_t byte_capacity = 4096,
                        std::pmr::memory_resource* memory = std::pmr::get_default_resource())
        : storage_(memory) {
        reserve(byte_capacity < front_ ? front_ : byte_capacity);
        reset();
    }

    // Grow between batches. Growth invalidates borrowed messages.
    void reserve(size_t byte_capacity) {
        if (byte_capacity <= storage_.size()) return;
        if (byte_capacity > std::numeric_limits<uint32_t>::max()) {
            throw std::length_error("MountBatch capacity exceeds ABI");
        }
        if (front_ != sizeof(KeelMountBatchHeader) || back_ != storage_.size()) {
            throw std::logic_error("cannot grow an active FrameArena");
        }
        storage_.resize(byte_capacity);
        back_ = storage_.size();
    }

    [[nodiscard]] size_t capacity() const noexcept { return storage_.size(); }

    void reset() noexcept {
        front_ = sizeof(KeelMountBatchHeader);
        back_ = storage_.size();
    }

    [[nodiscard]] KeelMountString copy_string(std::string_view text) {
        if (text.empty()) return {};
        require_space(text.size());
        sealed_size_ = 0;
        back_ -= text.size();
        std::memcpy(storage_.data() + back_, text.data(), text.size());
        return {static_cast<uint32_t>(storage_.size() - back_), static_cast<uint32_t>(text.size())};
    }

    void push(const KeelMountOp& op) {
        require_space(sizeof(op));
        sealed_size_ = 0;
        std::memcpy(storage_.data() + front_, &op, sizeof(op));
        front_ += sizeof(op);
    }

    // The view remains valid after reset, until the next write or growth.
    [[nodiscard]] MountBatch seal() {
        const size_t strings = storage_.size() - back_;
        std::memmove(storage_.data() + front_, storage_.data() + back_, strings);
        const KeelMountBatchHeader header{
            KEEL_MOUNT_MAGIC, KEEL_MOUNT_VERSION, 0, static_cast<uint32_t>(front_ + strings),
            static_cast<uint32_t>((front_ - sizeof(KeelMountBatchHeader)) / sizeof(KeelMountOp)),
        };
        std::memcpy(storage_.data(), &header, sizeof(header));
        sealed_size_ = header.byte_size;
        reset();
        return last_batch();
    }

    // The view is rebased if reserve() has relocated the sealed bytes.
    [[nodiscard]] MountBatch last_batch() const {
        if (sealed_size_ == 0 || front_ != sizeof(KeelMountBatchHeader) || back_ != storage_.size()) return {};
        return MountBatch{{storage_.data(), sealed_size_}};
    }

private:
    void require_space(size_t size) const {
        if (size > back_ - front_) throw std::length_error("FrameArena exhausted");
    }

    std::pmr::vector<std::byte> storage_;
    size_t front_ = sizeof(KeelMountBatchHeader);
    size_t back_ = 0;
    uint32_t sealed_size_ = 0;
};

} // namespace keel::ui
#endif
