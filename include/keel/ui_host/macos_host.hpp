#pragma once

#include "keel/ui/layout_pipeline.hpp"

#include <memory>
#include <optional>
#include <string>

namespace keel::ui_host {

// Owns a flipped AppKit content view that can be embedded in a window. Use and
// destroy the host on the main thread. The constructor initializes AppKit.
class MacOsNativeHost {
public:
    struct Spring {
        // Critically damped, with angular frequency in radians per second.
        float angular_frequency = 24;
    };

    MacOsNativeHost();
    ~MacOsNativeHost();
    MacOsNativeHost(const MacOsNativeHost&) = delete;
    MacOsNativeHost& operator=(const MacOsNativeHost&) = delete;

    // Applies operations synchronously in wire order. Batch storage may be
    // reused as soon as this returns.
    void apply(ui::MountBatch batch);

    // Embed into the supplied NSView and fill its bounds. Pass nullptr to
    // detach. This preserves composites on trees mounted before embedding.
    void attach_to_view(void* parent_view);

    // Opt the node into spring transitions for subsequent transform/opacity
    // targets. Passing nullopt snaps to the current target. Scroll is immediate.
    void set_spring(ui::NodeId id, std::optional<Spring> spring);
    // Call on the main thread from a display link or during a headless test.
    // Returns true while any transitions still need ticks.
    bool step_animations(double dt_sec);

    // Borrowed NSView pointers.
    // Node-specific accessors throw std::out_of_range for unknown IDs.
    [[nodiscard]] void* native_view() const;
    [[nodiscard]] void* native_view_of(ui::NodeId id) const;
    [[nodiscard]] size_t node_count() const;
    [[nodiscard]] ui::Rect bounds_of(ui::NodeId id) const;
    [[nodiscard]] std::string text_of(ui::NodeId id) const;
    [[nodiscard]] bool layer_backed(ui::NodeId id) const;
    [[nodiscard]] std::string accessibility_role_of(ui::NodeId id) const;
    [[nodiscard]] bool has_visual_effect_backdrop(ui::NodeId id) const;

    // Pass as ui::TextMeasure to ShapedTextCache or the layout pipeline.
    // Uses CoreText and can run on the engine thread independently of the host.
    [[nodiscard]] static ui::ShapedText measure_text(std::string_view text, uint32_t font_token,
                                                     float font_size, float width);

private:
    struct State;
    std::unique_ptr<State> state_;
};

} // namespace keel::ui_host
