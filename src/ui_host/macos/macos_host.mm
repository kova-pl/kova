#include "keel/ui_host/macos_host.hpp"

#import <Cocoa/Cocoa.h>
#import <CoreText/CoreText.h>
#import <QuartzCore/QuartzCore.h>

#include <algorithm>
#include <cassert>
#include <cmath>
#include <unordered_map>
#include <unordered_set>

@interface KeelFlippedView : NSView
@end
@implementation KeelFlippedView
- (BOOL)isFlipped { return YES; }
@end

@interface KeelImageView : NSImageView
@end
@implementation KeelImageView
- (BOOL)isFlipped { return YES; }
@end

@interface KeelScrollView : NSScrollView
@end
@implementation KeelScrollView
- (BOOL)isFlipped { return YES; }
@end

@interface KeelBackdropView : NSVisualEffectView
@end
@implementation KeelBackdropView
- (NSView*)hitTest:(NSPoint)point {
    (void)point;
    return nil;
}
@end

namespace keel::ui_host {
namespace {

using ui::Composite;
using ui::NodeId;
using ui::PrimitiveKind;
using ui::Role;
using ui::kNoNode;

constexpr Composite identity{1, 0, 0, 1, 0, 0, 1, 0, 0};
constexpr float Composite::* spring_fields[] = {
    &Composite::a, &Composite::b, &Composite::c, &Composite::d,
    &Composite::tx, &Composite::ty, &Composite::opacity,
};

void require_main_thread() {
    if (![NSThread isMainThread]) throw std::logic_error("AppKit host requires the main thread");
}

class LayerTransaction {
public:
    LayerTransaction() {
        [CATransaction begin];
        [CATransaction setDisableActions:YES];
    }
    ~LayerTransaction() { [CATransaction commit]; }
};

NSString* copy_string(std::string_view text) {
    if (text.empty()) return @"";
    NSString* string = [[NSString alloc] initWithBytes:text.data() length:text.size()
                                              encoding:NSUTF8StringEncoding];
    if (!string) throw std::invalid_argument("invalid UTF-8 in UI text");
    return string;
}

std::string utf8(NSString* string) {
    const auto length = [string lengthOfBytesUsingEncoding:NSUTF8StringEncoding];
    if (length == 0) return {};
    return {string.UTF8String, length};
}

CTFontRef create_font(uint32_t token, CGFloat size) {
    if (!std::isfinite(size) || size <= 0) throw std::invalid_argument("invalid UI font size");
    CTFontUIFontType type = kCTFontUIFontSystem;
    // FontToken.TitleMd, TitleLg, and Mono in std/ui/style.keel.
    if (token == 2 || token == 3) type = kCTFontUIFontEmphasizedSystem;
    if (token == 4) type = kCTFontUIFontUserFixedPitch;
    CTFontRef font = CTFontCreateUIFontForLanguage(type, size, nullptr);
    return font ? font : CTFontCreateWithName(CFSTR("Helvetica"), size, nullptr);
}

NSColor* rgba(uint32_t color) {
    constexpr CGFloat byte = 1.0 / 255;
    return [NSColor colorWithSRGBRed:(color >> 24) * byte
                               green:((color >> 16) & 0xff) * byte
                                blue:((color >> 8) & 0xff) * byte
                               alpha:(color & 0xff) * byte];
}

NSAccessibilityRole accessibility_role(Role role) {
    switch (role) {
    case Role::None: return nil;
    case Role::Group:
    case Role::Dialog: return NSAccessibilityGroupRole;
    case Role::Heading: return @"AXHeading";
    case Role::Text:
    case Role::Status: return NSAccessibilityStaticTextRole;
    case Role::Button: return NSAccessibilityButtonRole;
    case Role::Link: return NSAccessibilityLinkRole;
    case Role::Image: return NSAccessibilityImageRole;
    case Role::List: return NSAccessibilityListRole;
    case Role::ListItem:
    case Role::Option: return NSAccessibilityRowRole;
    case Role::TextBox: return NSAccessibilityTextFieldRole;
    }
    throw std::invalid_argument("unknown UI accessibility role");
}

NSView* make_view(PrimitiveKind kind) {
    switch (kind) {
    case PrimitiveKind::View:
    case PrimitiveKind::Canvas:
    case PrimitiveKind::Overlay:
        return [[KeelFlippedView alloc] initWithFrame:NSZeroRect];
    case PrimitiveKind::Text: {
        NSTextField* label = [NSTextField labelWithString:@""];
        label.maximumNumberOfLines = 0;
        label.lineBreakMode = NSLineBreakByWordWrapping;
        return label;
    }
    case PrimitiveKind::Image:
        return [[KeelImageView alloc] initWithFrame:NSZeroRect];
    case PrimitiveKind::Scroll:
    case PrimitiveKind::VirtualList: {
        NSScrollView* scroll = [[KeelScrollView alloc] initWithFrame:NSZeroRect];
        scroll.drawsBackground = NO;
        scroll.scrollerStyle = NSScrollerStyleOverlay;
        scroll.hasVerticalScroller = YES;
        scroll.hasHorizontalScroller = YES;
        scroll.documentView = [[KeelFlippedView alloc] initWithFrame:NSZeroRect];
        return scroll;
    }
    case PrimitiveKind::Input: {
        NSTextField* field = [[NSTextField alloc] initWithFrame:NSZeroRect];
        // Keel paints the field chrome. AppKit's bezel tracks clip visibility
        // and can invalidate its internal layout during a scroll.
        field.bordered = NO;
        field.bezeled = NO;
        field.drawsBackground = NO;
        field.editable = YES;
        field.selectable = YES;
        field.usesSingleLineMode = YES;
        return field;
    }
    }
    throw std::invalid_argument("unknown UI primitive");
}

NSVisualEffectMaterial material(uint32_t backdrop) {
    // MacBackdrop in std/ui/platform.keel.
    switch (backdrop) {
    case 1: return NSVisualEffectMaterialHeaderView;
    case 2: return NSVisualEffectMaterialSidebar;
    case 3: return NSVisualEffectMaterialHUDWindow;
    default: throw std::invalid_argument("unknown macOS backdrop");
    }
}

struct Node {
    NSView* view = nil;
    NSScrollView* scroll = nil;
    NSTextField* field = nil;
    NSVisualEffectView* backdrop = nil;
    NSString* text = @"";
    NodeId parent = kNoNode;
    std::vector<NodeId> children;
    PrimitiveKind kind = PrimitiveKind::View;
    NSViewLayerContentsRedrawPolicy redraw_policy = NSViewLayerContentsRedrawDuringViewResize;
    uint32_t text_color = 0;
    bool repaint_boundary = false;
    float spring_frequency = 0;
    Composite target = identity;
    std::array<double, std::size(spring_fields)> displacement{};
    std::array<double, std::size(spring_fields)> velocity{};

    NSView* child_container() const { return scroll ? scroll.documentView : view; }

    void set_repaint_boundary(bool enabled) {
        if (repaint_boundary == enabled) return;
        repaint_boundary = enabled;
        // Keep the backing layer available for direct paint/composite writes.
        // A boundary redraws its view contents on explicit display requests.
        view.layerContentsRedrawPolicy = enabled ? NSViewLayerContentsRedrawOnSetNeedsDisplay
                                                 : redraw_policy;
        view.needsDisplay = YES;
    }

    void set_bounds(const KeelMountBounds& bounds) {
        const auto [x, y, w, h] = bounds.rect;
        const NSRect frame = NSMakeRect(x, y, w, h);
        if (!NSEqualRects(view.frame, frame)) {
            const bool resized = !NSEqualSizes(view.frame.size, frame.size);
            view.frame = frame;
            // AppKit resets the backing layer transform when it moves the view.
            apply_transform();
            if (repaint_boundary && resized) view.needsDisplay = YES;
        }
        view.layer.borderWidth = bounds.border_width;
    }

    void set_paint(const ui::Paint& paint) {
        if (paint.backdrop != 0) {
            auto backdrop_material = material(paint.backdrop);
            if (!backdrop) {
                backdrop = [[KeelBackdropView alloc] initWithFrame:view.bounds];
                backdrop.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
                backdrop.blendingMode = NSVisualEffectBlendingModeWithinWindow;
                backdrop.accessibilityElement = NO;
                [view addSubview:backdrop positioned:NSWindowBelow relativeTo:nil];
            }
            backdrop.material = backdrop_material;
        } else if (backdrop) {
            [backdrop removeFromSuperview];
            backdrop = nil;
        }
        CALayer* layer = view.layer;
        layer.backgroundColor = rgba(paint.bg).CGColor;
        layer.borderColor = rgba(paint.border_color).CGColor;
        layer.cornerRadius = std::max(0.0f, paint.radius);
        // ShadowToken.None, Sm, Md, and Lg in std/ui/style.keel.
        static constexpr float shadow_opacities[] = {0, 0.16f, 0.22f, 0.28f};
        static constexpr CGFloat shadow_radii[] = {0, 2, 5, 10};
        static constexpr CGFloat shadow_offsets[] = {0, 1, 3, 6};
        const auto shadow = paint.shadow < std::size(shadow_opacities) ? paint.shadow : 0;
        layer.shadowOpacity = shadow_opacities[shadow];
        layer.shadowRadius = shadow_radii[shadow];
        layer.shadowOffset = CGSizeMake(0, shadow_offsets[shadow]);
        if (field && text_color != paint.color) {
            field.textColor = paint.color ? rgba(paint.color) : NSColor.labelColor;
            text_color = paint.color;
        }
    }

    void set_text(NSString* string, const KeelMountText& spec) {
        if (field) {
            NSFont* font = CFBridgingRelease(create_font(spec.font_token, spec.font_size));
            if (![field.font isEqual:font]) field.font = font;
            // Leave the native field editor alone on identical updates.
            if (![field.stringValue isEqualToString:string]) field.stringValue = string;
        } else {
            text = string;
        }
    }

    bool set_target(Composite value) {
        bool animating = false;
        if (spring_frequency != 0) {
            for (size_t i = 0; i < std::size(spring_fields); ++i) {
                const auto field = spring_fields[i];
                displacement[i] += double{target.*field} - value.*field;
                animating |= displacement[i] != 0 || velocity[i] != 0;
            }
        }
        target = value;
        apply_scroll();
        if (!animating) apply_transform();
        return animating;
    }

    void apply_transform() const {
        CALayer* layer = view.layer;
        const auto value = [&](size_t index) { return target.*spring_fields[index] + displacement[index]; };
        // AppKit's backing layer uses a top-left anchor for flipped views.
        layer.transform = CATransform3DMakeAffineTransform(
            CGAffineTransformMake(value(0), value(1), value(2), value(3), value(4), value(5)));
        layer.opacity = static_cast<float>(std::clamp(value(6), 0.0, 1.0));
    }

    void apply_scroll() const {
        NSClipView* clip = scroll.contentView;
        const NSPoint origin = NSMakePoint(target.scroll_x, target.scroll_y);
        if (clip && !NSEqualPoints(clip.bounds.origin, origin)) {
            clip.boundsOrigin = origin;
        }
    }
};

} // namespace

struct MacOsNativeHost::State {
    Node root;
    std::unordered_map<NodeId, Node> nodes;
    std::unordered_set<NodeId> animating;

    Node& get(NodeId id) { return id == kNoNode ? root : nodes.at(id); }

    void place(NodeId id, Node& node, Node& parent, NodeId before) {
        auto& siblings = parent.children;
        const auto relative = std::find(siblings.begin(), siblings.end(), before);
        if (before != kNoNode && relative == siblings.end()) {
            throw std::invalid_argument("MountBatch sibling is in a different parent");
        }
        if (before == id) return;
        const auto old = std::find(siblings.begin(), siblings.end(), id);
        if (old != siblings.end()) siblings.erase(old);
        const auto position = std::find(siblings.begin(), siblings.end(), before);
        const auto next = siblings.insert(position, id);

        // Match LayoutPipeline paint and hit-test order: overlays above flow.
        const bool overlay = node.kind == PrimitiveKind::Overlay;
        const auto same_plane = [&](NodeId sibling) {
            return (nodes.at(sibling).kind == PrimitiveKind::Overlay) == overlay;
        };
        auto visual_before = std::find_if(next + 1, siblings.end(), same_plane);
        if (visual_before == siblings.end() && !overlay) {
            visual_before = std::find_if(siblings.begin(), siblings.end(),
                                         [&](NodeId sibling) { return !same_plane(sibling); });
        }
        [parent.child_container() addSubview:node.view
                                  positioned:visual_before == siblings.end() ? NSWindowAbove : NSWindowBelow
                                  relativeTo:visual_before == siblings.end() ? nil : nodes.at(*visual_before).view];
        node.apply_transform();
    }

    void create(NodeId id, const KeelMountCreate& create, const ui::MountBatch& batch) {
        if (id == kNoNode || nodes.contains(id)) throw std::invalid_argument("duplicate MountBatch node");
        auto& parent = get(create.placement.parent);
        const auto role = static_cast<Role>(create.role);
        const auto kind = static_cast<PrimitiveKind>(create.primitive);
        NSAccessibilityRole native_role = accessibility_role(role);
        NSString* label = copy_string(batch.string(create.name));
        Node node;
        node.view = make_view(kind);
        node.kind = kind;
        node.parent = create.placement.parent;
        node.view.autoresizingMask = NSViewNotSizable;
        node.view.wantsLayer = YES;
        node.redraw_policy = node.view.layerContentsRedrawPolicy;
        node.set_repaint_boundary((create.boundary_flags & ui::BOUNDARY_REPAINT_LAYER) != 0);
        node.view.accessibilityElement = native_role != nil;
        node.view.accessibilityRole = native_role;
        node.view.accessibilityLabel = label;
        if (role == Role::Dialog) node.view.accessibilitySubrole = NSAccessibilityDialogSubrole;
        if (kind == PrimitiveKind::Scroll || kind == PrimitiveKind::VirtualList) {
            node.scroll = (NSScrollView*)node.view;
        }
        if (kind == PrimitiveKind::Text || kind == PrimitiveKind::Input) {
            node.field = (NSTextField*)node.view;
        }
        const auto inserted = nodes.emplace(id, std::move(node)).first;
        try {
            place(id, inserted->second, parent, create.placement.before);
        } catch (...) {
            nodes.erase(inserted);
            throw;
        }
    }

    void remove(NodeId id) {
        auto& node = nodes.at(id);
        std::vector<NodeId> subtree{id};
        for (size_t i = 0; i < subtree.size(); ++i) {
            const auto& children = nodes.at(subtree[i]).children;
            subtree.insert(subtree.end(), children.begin(), children.end());
        }
        auto& siblings = get(node.parent).children;
        siblings.erase(std::find(siblings.begin(), siblings.end(), id));
        [node.view removeFromSuperview];
        for (NodeId removed : subtree) {
            animating.erase(removed);
            nodes.erase(removed);
        }
    }

    void sync_scroll_document(NodeId id) {
        const auto& node = nodes.at(id);
        NSView* document = node.child_container();
        NSSize size = node.scroll.contentSize;
        for (NodeId child : node.children) {
            const NSRect frame = nodes.at(child).view.frame;
            size.width = std::max(size.width, NSMaxX(frame));
            size.height = std::max(size.height, NSMaxY(frame));
        }
        if (!NSEqualSizes(document.frame.size, size)) [document setFrameSize:size];
        node.apply_scroll();
    }
};

MacOsNativeHost::MacOsNativeHost() {
    require_main_thread();
    [NSApplication sharedApplication];
    state_ = std::make_unique<State>();
    state_->root.view = [[KeelFlippedView alloc] initWithFrame:NSZeroRect];
    state_->root.view.wantsLayer = YES;
}

MacOsNativeHost::~MacOsNativeHost() {
    assert([NSThread isMainThread]);
    [state_->root.view removeFromSuperview];
    for (NodeId id : state_->root.children) [state_->nodes.at(id).view removeFromSuperview];
}

void MacOsNativeHost::attach_to_view(void* parent_view) {
    require_main_thread();
    NSView* parent = (__bridge NSView*)parent_view;
    NSView* view = state_->root.view;
    if (parent == view || (parent && [parent isDescendantOf:view])) {
        throw std::invalid_argument("cannot embed an AppKit host in its own view tree");
    }
    if (parent != view.superview) {
        {
            const LayerTransaction transaction;
            [view removeFromSuperview];
            if (parent) {
                view.frame = parent.bounds;
                view.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
                [parent addSubview:view];
                [parent layoutSubtreeIfNeeded];
            }
        }
        // AppKit synchronizes the new backing layer hierarchy at commit time.
        [CATransaction flush];
    }
    const LayerTransaction transaction;
    for (const auto& entry : state_->nodes) entry.second.apply_transform();
}

void MacOsNativeHost::apply(ui::MountBatch batch) {
    require_main_thread();
    @autoreleasepool {
        const LayerTransaction transaction;
        std::unordered_set<NodeId> resized_scrolls;
        const auto note_scroll = [&](NodeId id) {
            if (state_->get(id).scroll) resized_scrolls.insert(id);
        };
        using enum ui::MountOpcode;
        for (uint32_t i = 0; i < batch.size(); ++i) {
            const auto op = batch.op(i);
            const auto opcode = static_cast<ui::MountOpcode>(op.opcode);
            const auto id = op.node_id;
            if (opcode == CreateNode) {
                state_->create(id, op.payload.create, batch);
                note_scroll(op.payload.create.placement.parent);
                continue;
            }
            auto& node = state_->nodes.at(id);
            switch (opcode) {
            case CreateNode: break;
            case RemoveNode:
                note_scroll(node.parent);
                state_->remove(id);
                break;
            case MoveNode:
                if (node.parent != op.payload.move.parent) {
                    throw std::invalid_argument("MountBatch move must stay in the same parent");
                }
                state_->place(id, node, state_->get(node.parent), op.payload.move.before);
                break;
            case SetComposite:
                if (node.set_target(op.payload.composite)) state_->animating.insert(id);
                else state_->animating.erase(id);
                break;
            case SetPaint:
                node.set_paint(op.payload.paint);
                break;
            case SetBounds:
                node.set_bounds(op.payload.bounds);
                note_scroll(id);
                note_scroll(node.parent);
                break;
            case SetText:
                node.set_text(copy_string(batch.string(op.payload.text.text)), op.payload.text);
                break;
            case SetRepaintLayer:
                node.set_repaint_boundary(op.payload.repaint_layer != 0);
                break;
            default:
                throw std::invalid_argument("unknown MountBatch opcode");
            }
        }
        for (NodeId id : resized_scrolls) {
            if (state_->nodes.contains(id)) state_->sync_scroll_document(id);
        }
    }
}

void MacOsNativeHost::set_spring(NodeId id, std::optional<Spring> spring) {
    require_main_thread();
    auto& node = state_->nodes.at(id);
    if (spring && (!std::isfinite(spring->angular_frequency) || spring->angular_frequency <= 0)) {
        throw std::invalid_argument("invalid UI spring frequency");
    }
    node.spring_frequency = spring ? spring->angular_frequency : 0;
    if (!spring && state_->animating.erase(id)) {
        const LayerTransaction transaction;
        node.displacement = {};
        node.velocity = {};
        node.apply_transform();
    }
}

bool MacOsNativeHost::step_animations(double dt_sec) {
    require_main_thread();
    if (!std::isfinite(dt_sec) || dt_sec < 0) throw std::invalid_argument("invalid UI spring timestep");
    if (dt_sec == 0 || state_->animating.empty()) return !state_->animating.empty();
    const LayerTransaction transaction;
    for (auto it = state_->animating.begin(); it != state_->animating.end();) {
        auto& node = state_->nodes.at(*it);
        const double omega = node.spring_frequency;
        const double decay = std::exp(-omega * dt_sec);
        bool at_rest = true;
        for (size_t i = 0; i < std::size(spring_fields); ++i) {
            auto& distance = node.displacement[i];
            auto& velocity = node.velocity[i];
            const double slope = velocity + omega * distance;
            // Closed-form solution for a critically damped spring.
            distance = decay * distance + (decay * dt_sec) * slope;
            velocity = decay * velocity - (decay * dt_sec) * omega * slope;
            at_rest &= std::abs(distance) < 0.0001 && std::abs(velocity) < 0.001;
        }
        if (at_rest) {
            node.displacement = {};
            node.velocity = {};
            it = state_->animating.erase(it);
        } else {
            ++it;
        }
        node.apply_transform();
    }
    return !state_->animating.empty();
}

void* MacOsNativeHost::native_view() const {
    require_main_thread();
    return (__bridge void*)state_->root.view;
}

void* MacOsNativeHost::native_view_of(NodeId id) const {
    require_main_thread();
    return (__bridge void*)state_->nodes.at(id).view;
}

size_t MacOsNativeHost::node_count() const {
    require_main_thread();
    return state_->nodes.size();
}

ui::Rect MacOsNativeHost::bounds_of(NodeId id) const {
    NSView* view = (__bridge NSView*)native_view_of(id);
    const auto r = view.frame;
    return {static_cast<float>(r.origin.x), static_cast<float>(r.origin.y),
            static_cast<float>(r.size.width), static_cast<float>(r.size.height)};
}

std::string MacOsNativeHost::text_of(NodeId id) const {
    require_main_thread();
    const auto& node = state_->nodes.at(id);
    return utf8(node.field ? node.field.stringValue : node.text);
}

bool MacOsNativeHost::layer_backed(NodeId id) const {
    NSView* view = (__bridge NSView*)native_view_of(id);
    return view.layer != nil;
}

std::string MacOsNativeHost::accessibility_role_of(NodeId id) const {
    NSView* view = (__bridge NSView*)native_view_of(id);
    return view.isAccessibilityElement ? utf8(view.accessibilityRole) : std::string{};
}

bool MacOsNativeHost::has_visual_effect_backdrop(NodeId id) const {
    require_main_thread();
    const auto& node = state_->nodes.at(id);
    return node.backdrop && node.backdrop.superview == node.view;
}

ui::ShapedText MacOsNativeHost::measure_text(std::string_view text, uint32_t font_token,
                                             float font_size, float width) {
    if (text.empty()) return {};
    @autoreleasepool {
        NSString* string = copy_string(text);
        CTFontRef font = create_font(font_token, font_size);
        NSDictionary* attributes = @{(__bridge NSString*)kCTFontAttributeName : (__bridge id)font};
        const auto empty_height = CTFontGetAscent(font) + CTFontGetDescent(font) + CTFontGetLeading(font);
        CFRelease(font);

        ui::ShapedText result{};
        const auto add_line = [&](CTLineRef line, bool wrapped) {
            CGFloat ascent, descent, leading;
            double advance = CTLineGetTypographicBounds(line, &ascent, &descent, &leading);
            // CoreText includes the space consumed at a soft break in the advance.
            if (wrapped) advance -= CTLineGetTrailingWhitespaceWidth(line);
            result.w = std::max(result.w, static_cast<float>(advance));
            result.h += static_cast<float>(ascent + descent + leading);
            ++result.lines;
            CFRelease(line);
        };
        for (NSUInteger start = 0, end = 0; start < string.length; start = end) {
            NSUInteger contents_end;
            [string getLineStart:nullptr end:&end contentsEnd:&contents_end forRange:NSMakeRange(start, 0)];
            NSString* paragraph = [string substringWithRange:NSMakeRange(start, contents_end - start)];
            if (paragraph.length == 0) {
                result.h += static_cast<float>(empty_height);
                ++result.lines;
            } else {
                NSAttributedString* attributed = [[NSAttributedString alloc] initWithString:paragraph
                                                                               attributes:attributes];
                auto chars = (__bridge CFAttributedStringRef)attributed;
                if (!std::isfinite(width)) {
                    add_line(CTLineCreateWithAttributedString(chars), false);
                } else {
                    CTTypesetterRef typesetter = CTTypesetterCreateWithAttributedString(chars);
                    const auto length = static_cast<CFIndex>(paragraph.length);
                    for (CFIndex pos = 0; pos < length;) {
                        auto count = CTTypesetterSuggestLineBreak(typesetter, pos, std::max(0.0f, width));
                        if (count == 0) {
                            count = [paragraph rangeOfComposedCharacterSequenceAtIndex:pos].length;
                        }
                        add_line(CTTypesetterCreateLine(typesetter, CFRangeMake(pos, count)),
                                 pos + count < length);
                        pos += count;
                    }
                    CFRelease(typesetter);
                }
            }
            if (end == string.length && end != contents_end) {
                result.h += static_cast<float>(empty_height);
                ++result.lines;
            }
        }
        return result;
    }
}

} // namespace keel::ui_host
