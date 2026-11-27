#pragma once

#include "keel/ui/layout_pipeline.hpp"
#include "keel/ui/mount_batch.hpp"

#include <array>
#include <cmath>
#include <cstddef>
#include <cstdint>
#include <memory>
#include <span>
#include <string>
#include <string_view>
#include <vector>

namespace keel::ui_host {

using keel::ui::NodeId;
using keel::ui::Rect;
using keel::ui::Role;
using keel::view_backend::DirtyTier;
using keel::view_backend::PrimitiveKind;
using keel::view_backend::PropertyId;

inline constexpr uint32_t kWin32BaseDpi = 96;
inline constexpr uint32_t kWin32RefreshHz = 120;
inline constexpr float kWin32FrameSeconds = 1.0f / static_cast<float>(kWin32RefreshHz);

// These values intentionally match DWM_SYSTEMBACKDROP_TYPE. Keeping the
// contract portable lets the same batch produce the same material request on
// every CI host; the Win32 binding only translates the value to DWM.
enum class WinBackdrop : uint32_t {
    Automatic = 0,
    None = 1,
    Mica = 2,
    Acrylic = 3,
    MicaAlt = 4,
};

[[nodiscard]] constexpr int32_t dwm_system_backdrop_type(WinBackdrop backdrop) noexcept {
    return static_cast<int32_t>(backdrop);
}

[[nodiscard]] constexpr std::string_view win_backdrop_name(WinBackdrop backdrop) noexcept {
    switch (backdrop) {
    case WinBackdrop::Automatic: return "Automatic";
    case WinBackdrop::None: return "None";
    case WinBackdrop::Mica: return "Mica";
    case WinBackdrop::Acrylic: return "Acrylic";
    case WinBackdrop::MicaAlt: return "MicaAlt";
    }
    return "Unknown";
}

enum class Win32Surface : uint8_t {
    View,
    Text,
    Image,
    Scroll,
    VirtualList,
    Input,
    Canvas,
    Overlay,
};

[[nodiscard]] Win32Surface win32_surface(PrimitiveKind primitive) noexcept;
[[nodiscard]] std::string_view win32_surface_name(Win32Surface surface) noexcept;

// UIA has no Heading control type. Headings are Text controls with
// UIA_HeadingLevelPropertyId set; the portable descriptor carries that intent
// so the Win32 provider and replay tests agree.
struct Win32UiaRole {
    int32_t control_type_id = 50033; // UIA_PaneControlTypeId
    std::string_view control_type = "Pane";
    uint8_t heading_level = 0;
    bool operator==(const Win32UiaRole&) const = default;
};

[[nodiscard]] std::string_view win32_role_name(Role role) noexcept;
[[nodiscard]] Win32UiaRole win32_uia_role(Role role) noexcept;

// Decoding replaces malformed UTF-8 with U+FFFD and emits UTF-16 surrogate
// pairs for scalars above the BMP. The result owns all of its storage.
[[nodiscard]] std::u16string utf8_to_utf16(std::string_view utf8);

struct Win32Spring {
    float value = 0;
    float velocity = 0;
    float target = 0;
    float stiffness = 220;
    float damping = 26;

    void set_target(float next) noexcept { target = next; }
    [[nodiscard]] bool settled(float epsilon = 1e-4f) const noexcept {
        return std::abs(value - target) <= epsilon && std::abs(velocity) <= epsilon;
    }
};

// Semi-implicit Euler at a fixed step. Returns true once the spring snaps to
// its target, making a 120Hz replay independent of wall-clock scheduling.
[[nodiscard]] bool step_win32_spring(Win32Spring& spring,
                                     float seconds = kWin32FrameSeconds) noexcept;

struct Win32Transition {
    NodeId node_id = keel::ui::kNoNode;
    PropertyId property = PropertyId::Opacity;
    Win32Spring spring;
};

struct Win32ContractNode {
    NodeId id = keel::ui::kNoNode;
    NodeId parent = keel::ui::kNoNode;
    std::vector<NodeId> children;
    uint32_t structural_slot_id = 0;
    uint8_t boundary_flags = 0;
    bool repaint_layer = false;
    PrimitiveKind primitive = PrimitiveKind::View;
    Role role = Role::None;
    Win32Surface surface = Win32Surface::View;
    Win32UiaRole uia;
    std::string name;
    std::u16string name_utf16;
    std::string text;
    std::u16string text_utf16;
    uint32_t font_token = 0;
    float font_size = 14;
    float border_width = 0;
    // Parent-local logical bounds, exactly as delivered by SetBounds.
    Rect bounds{};
    // Root-local logical bounds, accumulated through the retained tree.
    Rect world_bounds{};
    // Root-local physical pixels after DPI scaling, with rounded shared edges.
    Rect physical_bounds{};
    KeelMountComposite composite{1, 0, 0, 1, 0, 0, 1, 0, 0};
    KeelMountPaint paint{};
    uint32_t visual_id = 0;
};

struct Win32CompositionVisual {
    uint32_t id = 0;
    NodeId node_id = keel::ui::kNoNode;
    uint32_t parent_visual_id = 0;
    // Device-pixel bounds relative to the nearest composition visual.
    Rect local_bounds{};
    // Device-pixel bounds relative to the window origin.
    Rect device_bounds{};
    float opacity = 1;
};

struct Win32FrameStats {
    uint32_t operations = 0;
    std::array<uint32_t, 4> dirty_tier_ops{};
    uint32_t text_updates = 0;
    uint32_t visuals_added = 0;
    uint32_t visuals_removed = 0;
    bool backdrop_changed = false;

    [[nodiscard]] uint32_t dirty_ops(DirtyTier tier) const noexcept {
        return dirty_tier_ops[static_cast<size_t>(tier)];
    }
};

struct Win32HostOptions {
    std::string title = "Keel";
    uint32_t width = 1280;
    uint32_t height = 800;
    uint32_t dpi = kWin32BaseDpi;
    WinBackdrop backdrop = WinBackdrop::None;
    bool dark_mode = true;
};

class Win32NativeHost {
public:
    explicit Win32NativeHost(Win32HostOptions options = {});
    ~Win32NativeHost();

    Win32NativeHost(const Win32NativeHost&) = delete;
    Win32NativeHost& operator=(const Win32NativeHost&) = delete;
    Win32NativeHost(Win32NativeHost&&) noexcept;
    Win32NativeHost& operator=(Win32NativeHost&&) noexcept;

    // Applies one sealed frame. All slices are copied before this call returns;
    // the host never retains a pointer into the MountBatch.
    void apply(const keel::ui::MountBatch& batch);
    void apply(std::span<const std::byte> bytes);
    void reset();

    void set_dpi(uint32_t dpi);
    [[nodiscard]] uint32_t dpi() const noexcept;
    [[nodiscard]] float dpi_scale() const noexcept;
    [[nodiscard]] float logical_to_physical(float logical) const noexcept;
    [[nodiscard]] float physical_to_logical(float physical) const noexcept;

    void set_backdrop(WinBackdrop backdrop);
    [[nodiscard]] WinBackdrop backdrop() const noexcept;
    [[nodiscard]] int32_t dwm_systembackdrop_type() const noexcept;

    [[nodiscard]] NodeId root() const noexcept;
    [[nodiscard]] std::vector<NodeId> root_ids() const;
    [[nodiscard]] const Win32ContractNode* node(NodeId id) const noexcept;
    // Deterministic pre-order snapshot. Copying it cannot invalidate `node()`.
    [[nodiscard]] std::vector<Win32ContractNode> nodes() const;
    [[nodiscard]] std::span<const Win32CompositionVisual> visuals() const noexcept;
    [[nodiscard]] std::string accessibility_tree_json() const;

    // Supported transition properties are Opacity, ScrollX, and ScrollY.
    // Starting a transition takes the current retained value as its origin.
    void animate(NodeId node, PropertyId property, float target);
    [[nodiscard]] size_t step_animations(uint32_t steps = 1);
    [[nodiscard]] std::vector<Win32Transition> transitions() const;
    void clear_animations() noexcept;

    [[nodiscard]] const Win32FrameStats& last_frame() const noexcept;
    [[nodiscard]] uint64_t total_frames() const noexcept;
    [[nodiscard]] uint64_t total_operations() const noexcept;

    // The native methods are safe no-ops on non-Windows hosts so contract
    // tests exercise the same class without a display server.
    [[nodiscard]] static constexpr bool native_backend_available() noexcept {
#ifdef _WIN32
        return true;
#else
        return false;
#endif
    }
    [[nodiscard]] bool create_window();
    void close_window() noexcept;
    [[nodiscard]] bool window_created() const noexcept;
    [[nodiscard]] void* native_window_handle() const noexcept;
    [[nodiscard]] bool show_window(int command = 5) noexcept; // SW_SHOW
    [[nodiscard]] int pump_messages(bool block);
    [[nodiscard]] bool dwm_backdrop_applied() const noexcept;
    void invalidate();

private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};

} // namespace keel::ui_host
