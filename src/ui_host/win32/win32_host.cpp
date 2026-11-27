#include "keel/ui_host/win32_host.hpp"

#include "keel/ui/paint_color.hpp"

#include <algorithm>
#include <cmath>
#include <functional>
#include <locale>
#include <mutex>
#include <sstream>
#include <stdexcept>
#include <unordered_set>
#include <utility>

#ifdef _WIN32
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>

#include <objbase.h>

#include <d2d1.h>
#include <dcomp.h>
#include <dwmapi.h>
#include <dwrite.h>

#ifndef DWMWA_SYSTEMBACKDROP_TYPE
#define DWMWA_SYSTEMBACKDROP_TYPE 38
#endif
#ifndef DWMWA_USE_IMMERSIVE_DARK_MODE
#define DWMWA_USE_IMMERSIVE_DARK_MODE 20
#endif
#ifndef DWMSBT_AUTO
#define DWMSBT_AUTO 0
#endif
#ifndef DWMSBT_NONE
#define DWMSBT_NONE 1
#endif
#ifndef DWMSBT_MAINWINDOW
#define DWMSBT_MAINWINDOW 2
#endif
#ifndef DWMSBT_TRANSIENTWINDOW
#define DWMSBT_TRANSIENTWINDOW 3
#endif
#ifndef DWMSBT_TABBEDWINDOW
#define DWMSBT_TABBEDWINDOW 4
#endif
#ifndef WM_DPICHANGED
#define WM_DPICHANGED 0x02e0
#endif
#endif

namespace keel::ui_host {
namespace {

using keel::ui::kNoNode;
using keel::view_backend::BOUNDARY_REPAINT_LAYER;

constexpr std::string_view kRoleNames[] = {
    "None", "Group", "Heading", "Text", "Button", "Link", "Image", "List",
    "ListItem", "Option", "TextBox", "Dialog", "Status",
};

void require(bool condition, const char* message) {
    if (!condition) throw std::invalid_argument(message);
}

bool finite_rect(Rect rect) noexcept {
    return std::isfinite(rect.x) && std::isfinite(rect.y) &&
           std::isfinite(rect.w) && std::isfinite(rect.h);
}

bool finite_composite(const KeelMountComposite& composite) noexcept {
    return std::isfinite(composite.a) && std::isfinite(composite.b) &&
           std::isfinite(composite.c) && std::isfinite(composite.d) &&
           std::isfinite(composite.tx) && std::isfinite(composite.ty) &&
           std::isfinite(composite.opacity) && std::isfinite(composite.scroll_x) &&
           std::isfinite(composite.scroll_y);
}

bool finite_paint(const KeelMountPaint& paint) noexcept {
    return std::isfinite(paint.radius) && paint.radius >= 0;
}

WinBackdrop checked_backdrop(uint32_t value) {
    require(value <= static_cast<uint32_t>(WinBackdrop::MicaAlt), "unknown WinBackdrop value");
    return static_cast<WinBackdrop>(value);
}

struct Utf8Scalar {
    uint32_t value;
    size_t bytes;
};

Utf8Scalar decode_scalar(std::string_view input) noexcept {
    const auto lead = static_cast<uint8_t>(input.front());
    if (lead < 0x80) return {lead, 1};
    constexpr Utf8Scalar replacement{0xfffd, 1};
    if (lead < 0xc2 || lead > 0xf4) return replacement;
    const size_t length = lead < 0xe0 ? 2 : lead < 0xf0 ? 3 : 4;
    uint32_t scalar = lead & (0x7fu >> length);
    size_t consumed = 1;
    for (size_t index = 1; index < length; ++index) {
        if (index >= input.size()) return {0xfffd, consumed};
        const auto byte = static_cast<uint8_t>(input[index]);
        if ((byte & 0xc0) != 0x80) return {0xfffd, consumed};
        scalar = (scalar << 6) | (byte & 0x3f);
        ++consumed;
    }
    constexpr uint32_t minimum[] = {0, 0x80, 0x800, 0x10000};
    if (scalar < minimum[length - 1] || scalar > 0x10ffff ||
        (scalar >= 0xd800 && scalar <= 0xdfff)) {
        return {0xfffd, length};
    }
    return {scalar, length};
}

void json_string(std::ostream& out, std::string_view value) {
    out << '"';
    constexpr char hex[] = "0123456789abcdef";
    for (const unsigned char byte : value) {
        if (byte < 32) {
            out << "\\u00" << hex[byte >> 4] << hex[byte & 15];
        } else {
            if (byte == '"' || byte == '\\') out << '\\';
            out << static_cast<char>(byte);
        }
    }
    out << '"';
}

DirtyTier dirty_tier_for(uint8_t opcode) {
    using enum keel::ui::MountOpcode;
    switch (static_cast<keel::ui::MountOpcode>(opcode)) {
    case CreateNode:
    case RemoveNode:
    case MoveNode:
        return DirtyTier::DIRTY_TREE;
    case SetBounds:
    case SetText:
        return DirtyTier::DIRTY_LAYOUT;
    case SetPaint:
    case SetRepaintLayer:
        return DirtyTier::DIRTY_PAINT;
    case SetComposite:
        return DirtyTier::DIRTY_COMPOSITE;
    }
    throw std::invalid_argument("unknown MountBatch opcode");
}

#ifdef _WIN32
template <class T>
void release_com(T*& value) noexcept {
    if (value != nullptr) value->Release();
    value = nullptr;
}

using GetDpiForWindowFn = UINT(WINAPI*)(HWND);
using SetProcessDpiAwarenessContextFn = BOOL(WINAPI*)(HANDLE);

UINT window_dpi(HWND window) noexcept {
    const HMODULE user32 = GetModuleHandleW(L"user32.dll");
    const auto get_dpi = user32 == nullptr
                             ? nullptr
                             : reinterpret_cast<GetDpiForWindowFn>(
                                   GetProcAddress(user32, "GetDpiForWindow"));
    UINT dpi = get_dpi != nullptr ? get_dpi(window) : 0;
    if (dpi == 0) {
        const HDC dc = GetDC(window);
        if (dc != nullptr) {
            dpi = static_cast<UINT>(GetDeviceCaps(dc, LOGPIXELSX));
            ReleaseDC(window, dc);
        }
    }
    return dpi == 0 ? kWin32BaseDpi : std::clamp(dpi, 48u, 960u);
}

void enable_per_monitor_dpi_awareness() noexcept {
    const HMODULE user32 = GetModuleHandleW(L"user32.dll");
    const auto set_context = user32 == nullptr
                                 ? nullptr
                                 : reinterpret_cast<SetProcessDpiAwarenessContextFn>(
                                       GetProcAddress(user32, "SetProcessDpiAwarenessContext"));
    if (set_context != nullptr) {
        (void)set_context(reinterpret_cast<HANDLE>(static_cast<INT_PTR>(-4)));
    }
}
#endif

} // namespace

#ifdef _WIN32
static_assert(dwm_system_backdrop_type(WinBackdrop::Mica) == DWMSBT_MAINWINDOW);
static_assert(dwm_system_backdrop_type(WinBackdrop::MicaAlt) == DWMSBT_TABBEDWINDOW);
#endif

Win32Surface win32_surface(PrimitiveKind primitive) noexcept {
    switch (primitive) {
    case PrimitiveKind::View: return Win32Surface::View;
    case PrimitiveKind::Text: return Win32Surface::Text;
    case PrimitiveKind::Image: return Win32Surface::Image;
    case PrimitiveKind::Scroll: return Win32Surface::Scroll;
    case PrimitiveKind::VirtualList: return Win32Surface::VirtualList;
    case PrimitiveKind::Input: return Win32Surface::Input;
    case PrimitiveKind::Canvas: return Win32Surface::Canvas;
    case PrimitiveKind::Overlay: return Win32Surface::Overlay;
    }
    return Win32Surface::View;
}

std::string_view win32_surface_name(Win32Surface surface) noexcept {
    switch (surface) {
    case Win32Surface::View: return "View";
    case Win32Surface::Text: return "Text";
    case Win32Surface::Image: return "Image";
    case Win32Surface::Scroll: return "Scroll";
    case Win32Surface::VirtualList: return "VirtualList";
    case Win32Surface::Input: return "Input";
    case Win32Surface::Canvas: return "Canvas";
    case Win32Surface::Overlay: return "Overlay";
    }
    return "Unknown";
}

std::string_view win32_role_name(Role role) noexcept {
    const auto index = static_cast<size_t>(role);
    return index < std::size(kRoleNames) ? kRoleNames[index] : kRoleNames[0];
}

Win32UiaRole win32_uia_role(Role role) noexcept {
    switch (role) {
    case Role::None: return {50033, "Pane", 0};
    case Role::Group: return {50026, "Group", 0};
    case Role::Heading: return {50020, "Text", 1};
    case Role::Text: return {50020, "Text", 0};
    case Role::Button: return {50000, "Button", 0};
    case Role::Link: return {50005, "Hyperlink", 0};
    case Role::Image: return {50006, "Image", 0};
    case Role::List: return {50008, "List", 0};
    case Role::ListItem: return {50007, "ListItem", 0};
    case Role::Option: return {50007, "ListItem", 0};
    case Role::TextBox: return {50004, "Edit", 0};
    case Role::Dialog: return {50032, "Window", 0};
    case Role::Status: return {50017, "StatusBar", 0};
    }
    return {50033, "Pane", 0};
}

std::u16string utf8_to_utf16(std::string_view utf8) {
    std::u16string output;
    output.reserve(utf8.size());
    while (!utf8.empty()) {
        const auto scalar = decode_scalar(utf8);
        utf8.remove_prefix(std::min(scalar.bytes, utf8.size()));
        if (scalar.value <= 0xffff) {
            output.push_back(static_cast<char16_t>(scalar.value));
            continue;
        }
        const uint32_t offset = scalar.value - 0x10000;
        output.push_back(static_cast<char16_t>(0xd800 + (offset >> 10)));
        output.push_back(static_cast<char16_t>(0xdc00 + (offset & 0x3ff)));
    }
    return output;
}

bool step_win32_spring(Win32Spring& spring, float seconds) noexcept {
    if (spring.settled(0)) return true;
    if (!(seconds > 0) || !std::isfinite(seconds)) return false;
    const float force = -spring.stiffness * (spring.value - spring.target) -
                        spring.damping * spring.velocity;
    spring.velocity += force * seconds;
    spring.value += spring.velocity * seconds;
    constexpr float epsilon = 1e-4f;
    if (std::abs(spring.value - spring.target) <= epsilon &&
        std::abs(spring.velocity) <= epsilon) {
        spring.value = spring.target;
        spring.velocity = 0;
        return true;
    }
    return false;
}

struct Win32NativeHost::Impl {
    explicit Impl(Win32HostOptions value)
        : options(std::move(value)),
          dpi(options.dpi),
          backdrop(options.backdrop) {
        require(dpi >= 48 && dpi <= 960, "invalid Win32 DPI");
    }

    ~Impl() {
#ifdef _WIN32
        close_native_window();
#endif
    }

    Win32HostOptions options;
    uint32_t dpi;
    WinBackdrop backdrop;
    WinBackdrop configured_backdrop;
    std::unordered_map<NodeId, Win32ContractNode> nodes;
    std::vector<NodeId> roots;
    std::unordered_map<NodeId, uint32_t> visual_ids;
    std::vector<Win32CompositionVisual> visuals;
    std::vector<Win32Transition> transitions;
    Win32FrameStats frame;
    uint64_t frames = 0;
    uint64_t operations = 0;
    uint32_t next_visual_id = 1;

#ifdef _WIN32
    HWND hwnd = nullptr;
    bool native_window_created = false;
    bool com_initialized = false;
    bool backdrop_applied = false;
    ID2D1Factory* d2d_factory = nullptr;
    ID2D1HwndRenderTarget* render_target = nullptr;
    IDWriteFactory* dwrite_factory = nullptr;
    IDCompositionDevice* composition_device = nullptr;
    IDCompositionTarget* composition_target = nullptr;
    IDCompositionVisual* composition_root = nullptr;
    std::unordered_map<uint32_t, IDCompositionVisual3*> native_visuals;
#endif

    Win32ContractNode& require_node(NodeId id) {
        const auto found = nodes.find(id);
        if (found == nodes.end()) throw std::out_of_range("unknown Win32 host node");
        return found->second;
    }

    const Win32ContractNode& require_node(NodeId id) const {
        const auto found = nodes.find(id);
        if (found == nodes.end()) throw std::out_of_range("unknown Win32 host node");
        return found->second;
    }

    void insert_child(NodeId parent, NodeId child, NodeId before) {
        std::vector<NodeId>* order = nullptr;
        if (parent == kNoNode) {
            require(before == kNoNode, "a root node cannot have a sibling anchor");
            order = &roots;
        } else {
            order = &require_node(parent).children;
        }
        const auto anchor = before == kNoNode
                                ? order->end()
                                : std::find(order->begin(), order->end(), before);
        require(before == kNoNode || anchor != order->end(), "unknown Win32 sibling anchor");
        if (anchor != order->end()) {
            const auto& anchor_node = require_node(*anchor);
            require(anchor_node.parent == parent, "Win32 sibling anchor has another parent");
        }
        order->insert(anchor, child);
    }

    std::vector<NodeId> erase_subtree(NodeId id) {
        std::vector<NodeId> removed;
        const auto found = nodes.find(id);
        if (found == nodes.end()) throw std::out_of_range("unknown Win32 host node");
        std::function<void(NodeId)> collect = [&](NodeId current) {
            auto it = nodes.find(current);
            if (it == nodes.end()) return;
            const auto children = it->second.children;
            for (const auto child : children) collect(child);
            removed.push_back(current);
        };
        collect(id);

        const NodeId parent = found->second.parent;
        std::vector<NodeId>& order = parent == kNoNode ? roots : require_node(parent).children;
        const auto position = std::find(order.begin(), order.end(), id);
        if (position != order.end()) order.erase(position);
        for (const auto removed_id : removed) {
            nodes.erase(removed_id);
        }
        std::erase_if(transitions, [&](const Win32Transition& transition) {
            return std::find(removed.begin(), removed.end(), transition.node_id) != removed.end();
        });
        return removed;
    }

    void reorder_child(NodeId parent, NodeId id, NodeId before) {
        auto& order = require_node(parent).children;
        const auto current = std::find(order.begin(), order.end(), id);
        require(current != order.end(), "moved node is not a child of its parent");
        require(before != id, "a node cannot precede itself");
        const auto anchor = before == kNoNode
                                ? order.end()
                                : std::find(order.begin(), order.end(), before);
        require(before == kNoNode || anchor != order.end(), "unknown Win32 sibling anchor");
        const bool same_position = (current + 1 == order.end() && before == kNoNode) ||
                                   (current + 1 != order.end() && current + 1 == anchor);
        if (same_position) return;
        const NodeId moved = *current;
        order.erase(current);
        const auto next_anchor = before == kNoNode
                                     ? order.end()
                                     : std::find(order.begin(), order.end(), before);
        order.insert(next_anchor, moved);
    }

    [[nodiscard]] float scale() const noexcept {
        return static_cast<float>(dpi) / static_cast<float>(kWin32BaseDpi);
    }

    [[nodiscard]] float physical_edge(float logical) const noexcept {
        return std::round(logical * scale());
    }

    [[nodiscard]] Rect physical_rect(Rect logical) const noexcept {
        const float left = physical_edge(logical.x);
        const float top = physical_edge(logical.y);
        const float right = physical_edge(logical.x + logical.w);
        const float bottom = physical_edge(logical.y + logical.h);
        return {left, top, std::max(0.0f, right - left), std::max(0.0f, bottom - top)};
    }

    void recompute_geometry() {
        std::function<void(NodeId, float, float)> visit = [&](NodeId id, float parent_x, float parent_y) {
            auto& node = require_node(id);
            node.world_bounds = {parent_x + node.bounds.x, parent_y + node.bounds.y,
                                 node.bounds.w, node.bounds.h};
            node.physical_bounds = physical_rect(node.world_bounds);
            const float next_x = node.world_bounds.x;
            const float next_y = node.world_bounds.y;
            for (const auto child : node.children) visit(child, next_x, next_y);
        };
        for (const auto root_id : roots) visit(root_id, 0, 0);
    }

    void rebuild_visuals(bool count_changes) {
        for (auto it = visual_ids.begin(); it != visual_ids.end();) {
            const auto node = nodes.find(it->first);
            if (node == nodes.end() || !node->second.repaint_layer) {
                if (count_changes) ++frame.visuals_removed;
                it = visual_ids.erase(it);
            } else {
                ++it;
            }
        }
        for (auto& [id, node] : nodes) {
            (void)id;
            node.visual_id = 0;
        }

        std::vector<Win32CompositionVisual> next;
        const auto ensure_visual = [&](NodeId id) {
            auto found = visual_ids.find(id);
            if (found != visual_ids.end()) return found->second;
            const uint32_t visual = next_visual_id++;
            visual_ids.emplace(id, visual);
            if (count_changes) ++frame.visuals_added;
            return visual;
        };
        std::function<void(NodeId, uint32_t, float, float)> visit =
            [&](NodeId id, uint32_t parent_visual, float parent_visual_x, float parent_visual_y) {
                auto& node = require_node(id);
                uint32_t nearest_visual = parent_visual;
                float nearest_x = parent_visual_x;
                float nearest_y = parent_visual_y;
                if (node.repaint_layer) {
                    const uint32_t visual = ensure_visual(id);
                    node.visual_id = visual;
                    const Rect physical = node.physical_bounds;
                    const float parent_device_x = physical_edge(parent_visual_x);
                    const float parent_device_y = physical_edge(parent_visual_y);
                    next.push_back({visual, id, parent_visual,
                                    {physical.x - parent_device_x, physical.y - parent_device_y,
                                     physical.w, physical.h},
                                    physical, node.composite.opacity});
                    nearest_visual = visual;
                    nearest_x = node.world_bounds.x;
                    nearest_y = node.world_bounds.y;
                }
                for (const auto child : node.children) {
                    visit(child, nearest_visual, nearest_x, nearest_y);
                }
            };
        for (const auto root_id : roots) visit(root_id, 0, 0, 0);
        visuals = std::move(next);
    }

    [[nodiscard]] WinBackdrop requested_backdrop() const {
        std::function<const Win32ContractNode*(NodeId)> find =
            [&](NodeId id) -> const Win32ContractNode* {
                const auto found = nodes.find(id);
                if (found == nodes.end()) return nullptr;
                if (found->second.paint.backdrop != 0) return &found->second;
                for (const auto child : found->second.children) {
                    if (const auto* match = find(child)) return match;
                }
                return nullptr;
            };
        for (const auto root_id : roots) {
            if (const auto* match = find(root_id)) {
                return static_cast<WinBackdrop>(match->paint.backdrop);
            }
        }
        return configured_backdrop;
    }

    void finish_frame() {
        recompute_geometry();
        rebuild_visuals(true);
        const auto next_backdrop = requested_backdrop();
        frame.backdrop_changed = next_backdrop != backdrop;
        backdrop = next_backdrop;
        ++frames;
        operations += frame.operations;
        sync_native_frame();
    }

    void sync_native_frame() {
#ifdef _WIN32
        if (hwnd == nullptr) return;
        apply_backdrop();
        sync_composition();
        InvalidateRect(hwnd, nullptr, FALSE);
#endif
    }

#ifdef _WIN32
    static constexpr wchar_t kWindowClassName[] = L"Keel.Win32NativeHost";

    static LRESULT CALLBACK window_proc(HWND window, UINT message,
                                        WPARAM wparam, LPARAM lparam) {
        auto* self = reinterpret_cast<Impl*>(
            GetWindowLongPtrW(window, GWLP_USERDATA));
        if (message == WM_NCCREATE) {
            const auto* create = reinterpret_cast<const CREATESTRUCTW*>(lparam);
            self = static_cast<Impl*>(create->lpCreateParams);
            SetWindowLongPtrW(window, GWLP_USERDATA,
                              reinterpret_cast<LONG_PTR>(self));
            if (self != nullptr) {
                self->hwnd = window;
                self->native_window_created = true;
            }
            return TRUE;
        }
        if (self != nullptr) {
            return self->handle_window_message(window, message, wparam, lparam);
        }
        return DefWindowProcW(window, message, wparam, lparam);
    }

    static bool register_window_class() noexcept {
        static std::once_flag once;
        static bool registered = false;
        std::call_once(once, [] {
            WNDCLASSEXW window_class{};
            window_class.cbSize = sizeof(window_class);
            window_class.style = CS_HREDRAW | CS_VREDRAW;
            window_class.lpfnWndProc = &Impl::window_proc;
            window_class.hInstance = GetModuleHandleW(nullptr);
            window_class.hCursor = LoadCursor(nullptr, IDC_ARROW);
            window_class.lpszClassName = kWindowClassName;
            const ATOM atom = RegisterClassExW(&window_class);
            registered = atom != 0 || GetLastError() == ERROR_CLASS_ALREADY_EXISTS;
        });
        return registered;
    }

    LRESULT handle_window_message(HWND window, UINT message,
                                  WPARAM wparam, LPARAM lparam) {
        switch (message) {
        case WM_PAINT: {
            PAINTSTRUCT paint{};
            BeginPaint(window, &paint);
            paint_frame();
            EndPaint(window, &paint);
            return 0;
        }
        case WM_PRINTCLIENT:
            paint_client(reinterpret_cast<HDC>(wparam));
            return 0;
        case WM_SIZE:
            release_render_target();
            InvalidateRect(window, nullptr, FALSE);
            return 0;
        case WM_DPICHANGED: {
            const auto next_dpi = static_cast<uint32_t>(LOWORD(wparam));
            const auto* suggested = reinterpret_cast<const RECT*>(lparam);
            if (next_dpi >= 48 && next_dpi <= 960) {
                dpi = next_dpi;
                release_render_target();
                recompute_geometry();
                rebuild_visuals(false);
                if (suggested != nullptr) {
                    SetWindowPos(window, nullptr, suggested->left, suggested->top,
                                 suggested->right - suggested->left,
                                 suggested->bottom - suggested->top,
                                 SWP_NOZORDER | SWP_NOACTIVATE);
                }
                apply_backdrop();
                sync_composition();
            }
            return 0;
        }
        case WM_ERASEBKGND:
            return 1;
        case WM_CLOSE:
            DestroyWindow(window);
            return 0;
        case WM_DESTROY:
            PostQuitMessage(0);
            return 0;
        case WM_NCDESTROY: {
            const LRESULT result = DefWindowProcW(window, message, wparam, lparam);
            SetWindowLongPtrW(window, GWLP_USERDATA, 0);
            if (hwnd == window) hwnd = nullptr;
            native_window_created = false;
            release_graphics();
            return result;
        }
        default:
            return DefWindowProcW(window, message, wparam, lparam);
        }
    }

    bool create_native_window() {
        if (hwnd != nullptr) return true;
        enable_per_monitor_dpi_awareness();
        if (!register_window_class()) return false;

        const HRESULT com_result = CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);
        if (SUCCEEDED(com_result)) {
            com_initialized = true;
        } else if (com_result != RPC_E_CHANGED_MODE) {
            return false;
        }

        const std::u16string title = utf8_to_utf16(options.title);
        const DWORD style = WS_OVERLAPPEDWINDOW | WS_CLIPCHILDREN;
        RECT window_rect{0, 0, static_cast<LONG>(std::max(1u, options.width)),
                         static_cast<LONG>(std::max(1u, options.height))};
        (void)AdjustWindowRectEx(&window_rect, style, FALSE, 0);
        const HWND created = CreateWindowExW(
            0, kWindowClassName, reinterpret_cast<LPCWSTR>(title.c_str()), style,
            CW_USEDEFAULT, CW_USEDEFAULT,
            window_rect.right - window_rect.left,
            window_rect.bottom - window_rect.top,
            nullptr, nullptr, GetModuleHandleW(nullptr), this);
        if (created == nullptr) {
            if (com_initialized) {
                CoUninitialize();
                com_initialized = false;
            }
            return false;
        }
        hwnd = created;
        native_window_created = true;
        dpi = window_dpi(hwnd);
        recompute_geometry();
        rebuild_visuals(false);
        initialize_graphics();
        apply_backdrop();
        sync_composition();
        return true;
    }

    void close_native_window() noexcept {
        const HWND window = hwnd;
        hwnd = nullptr;
        native_window_created = false;
        if (window != nullptr) {
            SetWindowLongPtrW(window, GWLP_USERDATA, 0);
            DestroyWindow(window);
        }
        release_graphics();
        if (com_initialized) {
            CoUninitialize();
            com_initialized = false;
        }
    }

    void initialize_graphics() noexcept {
        if (d2d_factory == nullptr) {
            (void)D2D1CreateFactory(D2D1_FACTORY_TYPE_SINGLE_THREADED, &d2d_factory);
        }
        if (dwrite_factory == nullptr) {
            (void)DWriteCreateFactory(
                DWRITE_FACTORY_TYPE_SHARED, __uuidof(IDWriteFactory),
                reinterpret_cast<IUnknown**>(&dwrite_factory));
        }
        if (composition_device == nullptr) {
            (void)DCompositionCreateDevice3(
                nullptr, __uuidof(IDCompositionDevice),
                reinterpret_cast<void**>(&composition_device));
        }
        if (composition_device != nullptr && hwnd != nullptr) {
            if (composition_target == nullptr) {
                (void)composition_device->CreateTargetForHwnd(
                    hwnd, TRUE, &composition_target);
            }
            if (composition_root == nullptr) {
                (void)composition_device->CreateVisual(&composition_root);
            }
            if (composition_target != nullptr && composition_root != nullptr) {
                (void)composition_target->SetRoot(composition_root);
                (void)composition_device->Commit();
            }
        }
    }

    void release_render_target() noexcept {
        release_com(render_target);
    }

    void release_graphics() noexcept {
        release_render_target();
        for (auto& [id, visual] : native_visuals) {
            (void)id;
            release_com(visual);
        }
        native_visuals.clear();
        release_com(composition_root);
        release_com(composition_target);
        release_com(composition_device);
        release_com(dwrite_factory);
        release_com(d2d_factory);
        backdrop_applied = false;
    }

    void apply_backdrop() noexcept {
        if (hwnd == nullptr) return;
        const BOOL dark = options.dark_mode ? TRUE : FALSE;
        (void)DwmSetWindowAttribute(
            hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE, &dark, sizeof(dark));
        const int material = dwm_system_backdrop_type(backdrop);
        const HRESULT result = DwmSetWindowAttribute(
            hwnd, DWMWA_SYSTEMBACKDROP_TYPE, &material, sizeof(material));
        MARGINS margins{};
        if (backdrop == WinBackdrop::Mica || backdrop == WinBackdrop::Acrylic ||
            backdrop == WinBackdrop::MicaAlt) {
            margins = {-1, -1, -1, -1};
        }
        (void)DwmExtendFrameIntoClientArea(hwnd, &margins);
        backdrop_applied = SUCCEEDED(result);
    }

    void sync_composition() noexcept {
        if (composition_device == nullptr || composition_root == nullptr) return;

        std::unordered_set<uint32_t> desired;
        desired.reserve(visuals.size());
        for (const auto& visual : visuals) desired.insert(visual.id);
        for (auto it = native_visuals.begin(); it != native_visuals.end();) {
            if (desired.contains(it->first)) {
                ++it;
                continue;
            }
            release_com(it->second);
            it = native_visuals.erase(it);
        }

        for (const auto& visual : visuals) {
            const auto found = native_visuals.find(visual.id);
            IDCompositionVisual3* native = nullptr;
            if (found == native_visuals.end()) {
                IDCompositionVisual* base = nullptr;
                if (FAILED(composition_device->CreateVisual(&base))) continue;
                const HRESULT result = base->QueryInterface(IID_PPV_ARGS(&native));
                base->Release();
                if (FAILED(result)) continue;
                native_visuals.emplace(visual.id, native);
            } else {
                native = found->second;
            }
            (void)native->SetOffsetX(visual.local_bounds.x);
            (void)native->SetOffsetY(visual.local_bounds.y);
            (void)native->SetOpacity(std::clamp(visual.opacity, 0.0f, 1.0f));
            const D2D_RECT_F clip{0, 0, std::max(0.0f, visual.local_bounds.w),
                                  std::max(0.0f, visual.local_bounds.h)};
            (void)native->SetClip(clip);
        }

        (void)composition_root->RemoveAllVisuals();
        for (auto& [id, native] : native_visuals) {
            (void)id;
            (void)native->RemoveAllVisuals();
        }
        for (const auto& visual : visuals) {
            const auto found = native_visuals.find(visual.id);
            if (found == native_visuals.end()) continue;
            IDCompositionVisual* parent = composition_root;
            if (visual.parent_visual_id != 0) {
                const auto parent_visual = native_visuals.find(visual.parent_visual_id);
                if (parent_visual != native_visuals.end()) {
                    parent = parent_visual->second;
                }
            }
            (void)parent->AddVisual(found->second, TRUE, nullptr);
        }
        (void)composition_device->Commit();
    }

    static D2D1_COLOR_F d2d_color(uint32_t bits) noexcept {
        const auto rgba = ui::rgba8_from_rrggbbaa(bits);
        constexpr float byte = 1.0f / 255.0f;
        return {rgba.r * byte, rgba.g * byte, rgba.b * byte, rgba.a * byte};
    }

    bool ensure_render_target() noexcept {
        if (hwnd == nullptr || d2d_factory == nullptr) return false;
        RECT client{};
        if (!GetClientRect(hwnd, &client)) return false;
        const D2D1_SIZE_U pixel_size{
            static_cast<UINT32>(std::max<LONG>(1, client.right - client.left)),
            static_cast<UINT32>(std::max<LONG>(1, client.bottom - client.top))};
        if (render_target != nullptr) {
            const auto current = render_target->GetPixelSize();
            if (current.width != pixel_size.width || current.height != pixel_size.height) {
                if (FAILED(render_target->Resize(pixel_size))) {
                    release_render_target();
                    return false;
                }
            }
            return true;
        }

        D2D1_RENDER_TARGET_PROPERTIES properties{};
        properties.dpiX = static_cast<float>(dpi);
        properties.dpiY = static_cast<float>(dpi);
        D2D1_HWND_RENDER_TARGET_PROPERTIES window_properties{};
        window_properties.hwnd = hwnd;
        window_properties.pixelSize = pixel_size;
        window_properties.presentOptions = D2D1_PRESENT_OPTIONS_NONE;
        if (FAILED(d2d_factory->CreateHwndRenderTarget(
                properties, window_properties, &render_target))) {
            render_target = nullptr;
            return false;
        }
        (void)render_target->SetDpi(static_cast<float>(dpi), static_cast<float>(dpi));
        return true;
    }

    void draw_text(ID2D1RenderTarget& target, ID2D1SolidColorBrush& brush,
                   const Win32ContractNode& node) noexcept {
        if (dwrite_factory == nullptr || node.text_utf16.empty()) return;
        IDWriteTextFormat* format = nullptr;
        HRESULT result = dwrite_factory->CreateTextFormat(
            L"Segoe UI", nullptr, DWRITE_FONT_WEIGHT_NORMAL,
            DWRITE_FONT_STYLE_NORMAL, DWRITE_FONT_STRETCH_NORMAL,
            node.font_size, L"", &format);
        if (FAILED(result)) return;
        (void)format->SetWordWrapping(DWRITE_WORD_WRAPPING_WRAP);
        (void)format->SetTextAlignment(DWRITE_TEXT_ALIGNMENT_LEADING);
        (void)format->SetParagraphAlignment(DWRITE_PARAGRAPH_ALIGNMENT_NEAR);
        IDWriteTextLayout* layout = nullptr;
        result = dwrite_factory->CreateTextLayout(
            reinterpret_cast<const WCHAR*>(node.text_utf16.data()),
            static_cast<UINT32>(node.text_utf16.size()), format,
            node.bounds.w, node.bounds.h, &layout);
        if (SUCCEEDED(result)) {
            const uint32_t color = node.paint.color == 0 ? 0xf5f5f5ff : node.paint.color;
            brush.SetColor(d2d_color(color));
            target.DrawTextLayout({0, 0}, layout, &brush, D2D1_DRAW_TEXT_OPTIONS_CLIP);
        }
        release_com(layout);
        format->Release();
    }

    void draw_node(ID2D1RenderTarget& target, ID2D1SolidColorBrush& brush,
                   const Win32ContractNode& node,
                   const D2D1::Matrix3x2F& parent_transform) noexcept {
        const auto& bounds = node.bounds;
        const auto& composite = node.composite;
        const float opacity = std::clamp(composite.opacity, 0.0f, 1.0f);
        if (bounds.w <= 0 || bounds.h <= 0 || opacity == 0) return;

        const D2D1::Matrix3x2F local_transform(
            composite.a, composite.b, composite.c, composite.d,
            bounds.x + composite.tx, bounds.y + composite.ty);
        const auto transform = local_transform * parent_transform;
        target.SetTransform(transform);

        // Composite the whole subtree together so overlapping children blend
        // before group opacity is applied.
        ID2D1Layer* layer = nullptr;
        if (opacity < 1) {
            if (FAILED(target.CreateLayer(nullptr, &layer))) return;
            auto params = D2D1::LayerParameters();
            params.opacity = opacity;
            target.PushLayer(params, layer);
        }

        const D2D1_RECT_F rect{0, 0, bounds.w, bounds.h};
        const float maximum_radius = std::min(bounds.w, bounds.h) / 2;
        const float radius = std::clamp(node.paint.radius, 0.0f, maximum_radius);
        if (ui::rgba8_from_rrggbbaa(node.paint.bg).a != 0) {
            brush.SetColor(d2d_color(node.paint.bg));
            if (radius > 0) {
                const D2D1_ROUNDED_RECT rounded{rect, radius, radius};
                target.FillRoundedRectangle(rounded, &brush);
            } else {
                target.FillRectangle(rect, &brush);
            }
        }
        if (node.border_width > 0 && ui::rgba8_from_rrggbbaa(node.paint.border_color).a != 0) {
            brush.SetColor(d2d_color(node.paint.border_color));
            if (radius > 0) {
                const D2D1_ROUNDED_RECT rounded{rect, radius, radius};
                target.DrawRoundedRectangle(rounded, &brush, node.border_width);
            } else {
                target.DrawRectangle(rect, &brush, node.border_width);
            }
        }
        if (node.surface == Win32Surface::Text || node.surface == Win32Surface::Input) {
            draw_text(target, brush, node);
        }
        for (const auto child : node.children) {
            const auto found = nodes.find(child);
            if (found != nodes.end()) draw_node(target, brush, found->second, transform);
        }
        if (layer != nullptr) {
            target.SetTransform(transform);
            target.PopLayer();
            layer->Release();
        }
    }

    HRESULT draw_frame(ID2D1RenderTarget& target) noexcept {
        ID2D1SolidColorBrush* brush = nullptr;
        const HRESULT result = target.CreateSolidColorBrush(D2D1_COLOR_F{1, 1, 1, 1}, &brush);
        if (FAILED(result)) return result;

        target.BeginDraw();
        const bool transparent = backdrop != WinBackdrop::None &&
                                 backdrop != WinBackdrop::Automatic;
        target.Clear(transparent ? D2D1_COLOR_F{0, 0, 0, 0}
                                 : D2D1_COLOR_F{0.08f, 0.08f, 0.09f, 1});
        for (const auto root_id : roots) {
            const auto found = nodes.find(root_id);
            if (found != nodes.end()) {
                draw_node(target, *brush, found->second, D2D1::Matrix3x2F::Identity());
            }
        }
        const HRESULT end_result = target.EndDraw();
        brush->Release();
        return end_result;
    }

    void paint_frame() noexcept {
        if (ensure_render_target() && draw_frame(*render_target) == D2DERR_RECREATE_TARGET) {
            release_render_target();
        }
    }

    void paint_client(HDC dc) noexcept {
        RECT bounds{};
        if (dc == nullptr || d2d_factory == nullptr || !GetClientRect(hwnd, &bounds)) return;
        const auto properties = D2D1::RenderTargetProperties(
            D2D1_RENDER_TARGET_TYPE_DEFAULT,
            D2D1::PixelFormat(DXGI_FORMAT_B8G8R8A8_UNORM, D2D1_ALPHA_MODE_IGNORE),
            static_cast<float>(dpi), static_cast<float>(dpi));
        ID2D1DCRenderTarget* target = nullptr;
        if (FAILED(d2d_factory->CreateDCRenderTarget(&properties, &target))) return;
        if (SUCCEEDED(target->BindDC(dc, &bounds))) (void)draw_frame(*target);
        target->Release();
    }
#endif

    [[nodiscard]] float property_value(const Win32ContractNode& node, PropertyId property) const {
        switch (property) {
        case PropertyId::Opacity: return node.composite.opacity;
        case PropertyId::ScrollX: return node.composite.scroll_x;
        case PropertyId::ScrollY: return node.composite.scroll_y;
        default: throw std::invalid_argument("property is not compositor-animated");
        }
    }

    void set_property_value(Win32ContractNode& node, PropertyId property, float value) {
        switch (property) {
        case PropertyId::Opacity: node.composite.opacity = value; break;
        case PropertyId::ScrollX: node.composite.scroll_x = value; break;
        case PropertyId::ScrollY: node.composite.scroll_y = value; break;
        default: throw std::invalid_argument("property is not compositor-animated");
        }
    }

    void apply_op(const keel::ui::MountBatch& batch, const KeelMountOp& op) {
        const auto opcode = static_cast<keel::ui::MountOpcode>(op.opcode);
        const auto tier = dirty_tier_for(op.opcode);
        ++frame.operations;
        ++frame.dirty_tier_ops[static_cast<size_t>(tier)];
        switch (opcode) {
        case keel::ui::MountOpcode::CreateNode: {
            const auto& create = op.payload.create;
            require(op.node_id != kNoNode && !nodes.contains(op.node_id),
                    "invalid or duplicate Win32 node ID");
            require(create.primitive <= static_cast<uint8_t>(PrimitiveKind::Overlay),
                    "unknown Win32 primitive");
            require(create.role <= static_cast<uint8_t>(Role::Status), "unknown Win32 role");
            require((create.boundary_flags & ~uint8_t{0x03}) == 0,
                    "unknown Win32 boundary flags");
            require(create.placement.parent == kNoNode || nodes.contains(create.placement.parent),
                    "unknown Win32 parent node");
            require(create.placement.parent != kNoNode || create.placement.before == kNoNode,
                    "root nodes cannot have a sibling anchor");
            std::string name = std::string(batch.string(create.name));
            Win32ContractNode node;
            node.id = op.node_id;
            node.parent = create.placement.parent;
            node.structural_slot_id = create.structural_slot_id;
            node.boundary_flags = create.boundary_flags;
            node.repaint_layer = (create.boundary_flags & BOUNDARY_REPAINT_LAYER) != 0;
            node.primitive = static_cast<PrimitiveKind>(create.primitive);
            node.role = static_cast<Role>(create.role);
            node.surface = win32_surface(node.primitive);
            node.uia = win32_uia_role(node.role);
            node.name = std::move(name);
            node.name_utf16 = utf8_to_utf16(node.name);
            auto [inserted, added] = nodes.emplace(op.node_id, std::move(node));
            require(added, "duplicate Win32 node ID");
            try {
                insert_child(create.placement.parent, op.node_id, create.placement.before);
            } catch (...) {
                nodes.erase(inserted);
                throw;
            }
            break;
        }
        case keel::ui::MountOpcode::RemoveNode:
            (void)erase_subtree(op.node_id);
            break;
        case keel::ui::MountOpcode::MoveNode: {
            const auto& move = op.payload.move;
            auto& node = require_node(op.node_id);
            require(move.parent != kNoNode && node.parent == move.parent,
                    "Win32 MoveNode reparents a node");
            reorder_child(move.parent, op.node_id, move.before);
            break;
        }
        case keel::ui::MountOpcode::SetComposite: {
            auto& node = require_node(op.node_id);
            require(finite_composite(op.payload.composite), "invalid Win32 composite");
            node.composite = op.payload.composite;
            std::erase_if(transitions, [&](const Win32Transition& transition) {
                return transition.node_id == op.node_id;
            });
            break;
        }
        case keel::ui::MountOpcode::SetPaint: {
            auto& node = require_node(op.node_id);
            require(finite_paint(op.payload.paint), "invalid Win32 paint");
            (void)checked_backdrop(op.payload.paint.backdrop);
            node.paint = op.payload.paint;
            break;
        }
        case keel::ui::MountOpcode::SetBounds:
            require(finite_rect(op.payload.bounds.rect) &&
                        op.payload.bounds.rect.w >= 0 && op.payload.bounds.rect.h >= 0 &&
                        std::isfinite(op.payload.bounds.border_width) &&
                        op.payload.bounds.border_width >= 0,
                    "invalid Win32 bounds");
            {
                auto& node = require_node(op.node_id);
                node.bounds = op.payload.bounds.rect;
                node.border_width = op.payload.bounds.border_width;
            }
            break;
        case keel::ui::MountOpcode::SetText: {
            auto& node = require_node(op.node_id);
            const std::string text(batch.string(op.payload.text.text));
            require(std::isfinite(op.payload.text.font_size) && op.payload.text.font_size > 0,
                    "invalid Win32 text");
            node.text = text;
            node.text_utf16 = utf8_to_utf16(node.text);
            node.font_token = op.payload.text.font_token;
            node.font_size = op.payload.text.font_size;
            ++frame.text_updates;
            break;
        }
        case keel::ui::MountOpcode::SetRepaintLayer:
            require(op.payload.repaint_layer <= 1, "invalid Win32 repaint layer flag");
            require_node(op.node_id).repaint_layer = op.payload.repaint_layer != 0;
            break;
        }
    }

    void apply_owned(const keel::ui::MountBatch& batch) {
        frame = {};
        for (uint32_t index = 0; index < batch.size(); ++index) {
            apply_op(batch, batch.op(index));
        }
        finish_frame();
    }
};

Win32NativeHost::Win32NativeHost(Win32HostOptions options)
    : impl_(std::make_unique<Impl>(std::move(options))) {}

Win32NativeHost::~Win32NativeHost() = default;
Win32NativeHost::Win32NativeHost(Win32NativeHost&&) noexcept = default;
Win32NativeHost& Win32NativeHost::operator=(Win32NativeHost&&) noexcept = default;

void Win32NativeHost::apply(const keel::ui::MountBatch& batch) {
    if (batch.bytes().empty()) return;
    impl_->apply_owned(batch);
}

void Win32NativeHost::apply(std::span<const std::byte> bytes) {
    if (bytes.empty()) return;
    apply(keel::ui::MountBatch{bytes});
}

void Win32NativeHost::reset() {
    impl_->nodes.clear();
    impl_->roots.clear();
    impl_->visual_ids.clear();
    impl_->visuals.clear();
    impl_->transitions.clear();
    impl_->frame = {};
    impl_->frames = 0;
    impl_->operations = 0;
    impl_->next_visual_id = 1;
    impl_->backdrop = impl_->configured_backdrop;
    impl_->sync_native_frame();
}

void Win32NativeHost::set_dpi(uint32_t dpi) {
    require(dpi >= 48 && dpi <= 960, "invalid Win32 DPI");
    if (impl_->dpi == dpi) return;
    impl_->dpi = dpi;
    impl_->recompute_geometry();
    impl_->rebuild_visuals(false);
    impl_->sync_native_frame();
}

uint32_t Win32NativeHost::dpi() const noexcept { return impl_->dpi; }

float Win32NativeHost::dpi_scale() const noexcept { return impl_->scale(); }

float Win32NativeHost::logical_to_physical(float logical) const noexcept {
    return impl_->physical_edge(logical);
}

float Win32NativeHost::physical_to_logical(float physical) const noexcept {
    return physical / impl_->scale();
}

void Win32NativeHost::set_backdrop(WinBackdrop backdrop) {
    (void)checked_backdrop(static_cast<uint32_t>(backdrop));
    impl_->configured_backdrop = backdrop;
    impl_->backdrop = backdrop;
    impl_->sync_native_frame();
}

WinBackdrop Win32NativeHost::backdrop() const noexcept { return impl_->backdrop; }

int32_t Win32NativeHost::dwm_systembackdrop_type() const noexcept {
    return dwm_system_backdrop_type(impl_->backdrop);
}

NodeId Win32NativeHost::root() const noexcept {
    return impl_->roots.empty() ? kNoNode : impl_->roots.front();
}

std::vector<NodeId> Win32NativeHost::root_ids() const { return impl_->roots; }

const Win32ContractNode* Win32NativeHost::node(NodeId id) const noexcept {
    const auto found = impl_->nodes.find(id);
    return found == impl_->nodes.end() ? nullptr : &found->second;
}

std::vector<Win32ContractNode> Win32NativeHost::nodes() const {
    std::vector<Win32ContractNode> result;
    result.reserve(impl_->nodes.size());
    std::function<void(NodeId)> visit = [&](NodeId id) {
        const auto found = impl_->nodes.find(id);
        if (found == impl_->nodes.end()) return;
        result.push_back(found->second);
        for (const auto child : found->second.children) visit(child);
    };
    for (const auto root_id : impl_->roots) visit(root_id);
    return result;
}

std::span<const Win32CompositionVisual> Win32NativeHost::visuals() const noexcept {
    return impl_->visuals;
}

std::string Win32NativeHost::accessibility_tree_json() const {
    if (impl_->roots.empty()) return "null";
    std::ostringstream out;
    out.imbue(std::locale::classic());
    std::function<void(NodeId)> visit = [&](NodeId id) {
        const auto& node = impl_->require_node(id);
        out << "{\"node_id\":" << id << ",\"role\":";
        json_string(out, win32_role_name(node.role));
        out << ",\"name\":";
        json_string(out, node.name);
        out << ",\"children\":[";
        for (size_t index = 0; index < node.children.size(); ++index) {
            if (index != 0) out << ',';
            visit(node.children[index]);
        }
        out << "]}";
    };
    if (impl_->roots.size() == 1) {
        visit(impl_->roots.front());
    } else {
        out << '[';
        for (size_t index = 0; index < impl_->roots.size(); ++index) {
            if (index != 0) out << ',';
            visit(impl_->roots[index]);
        }
        out << ']';
    }
    return out.str();
}

void Win32NativeHost::animate(NodeId node_id, PropertyId property, float target) {
    require(std::isfinite(target), "invalid Win32 spring target");
    auto& node = impl_->require_node(node_id);
    const float current = impl_->property_value(node, property);
    const auto found = std::find_if(impl_->transitions.begin(), impl_->transitions.end(),
                                    [&](const Win32Transition& transition) {
                                        return transition.node_id == node_id &&
                                               transition.property == property;
                                    });
    if (found != impl_->transitions.end()) {
        found->spring.set_target(target);
        return;
    }
    impl_->transitions.push_back({node_id, property,
                                  Win32Spring{current, 0, target, 220, 26}});
}

size_t Win32NativeHost::step_animations(uint32_t steps) {
    if (impl_->transitions.empty()) return 0;
    for (uint32_t step = 0; step < steps; ++step) {
        for (auto& transition : impl_->transitions) {
            (void)step_win32_spring(transition.spring);
            auto found = impl_->nodes.find(transition.node_id);
            if (found != impl_->nodes.end()) {
                impl_->set_property_value(found->second, transition.property,
                                          transition.spring.value);
            }
        }
    }
    impl_->rebuild_visuals(false);
    impl_->sync_native_frame();
    return static_cast<size_t>(std::count_if(
        impl_->transitions.begin(), impl_->transitions.end(),
        [](const Win32Transition& transition) { return !transition.spring.settled(); }));
}

std::vector<Win32Transition> Win32NativeHost::transitions() const {
    return impl_->transitions;
}

void Win32NativeHost::clear_animations() noexcept { impl_->transitions.clear(); }

const Win32FrameStats& Win32NativeHost::last_frame() const noexcept { return impl_->frame; }

uint64_t Win32NativeHost::total_frames() const noexcept { return impl_->frames; }

uint64_t Win32NativeHost::total_operations() const noexcept { return impl_->operations; }

bool Win32NativeHost::create_window() {
#ifdef _WIN32
    return impl_->create_native_window();
#else
    return false;
#endif
}

void Win32NativeHost::close_window() noexcept {
#ifdef _WIN32
    impl_->close_native_window();
#endif
}

bool Win32NativeHost::window_created() const noexcept {
#ifdef _WIN32
    return impl_->native_window_created;
#else
    return false;
#endif
}

void* Win32NativeHost::native_window_handle() const noexcept {
#ifdef _WIN32
    return reinterpret_cast<void*>(impl_->hwnd);
#else
    return nullptr;
#endif
}

bool Win32NativeHost::show_window(int command) noexcept {
#ifdef _WIN32
    if (impl_->hwnd == nullptr) return false;
    ShowWindow(impl_->hwnd, command);
    UpdateWindow(impl_->hwnd);
    return true;
#else
    (void)command;
    return false;
#endif
}

int Win32NativeHost::pump_messages(bool block) {
#ifdef _WIN32
    if (impl_->hwnd == nullptr) return 0;
    MSG message{};
    if (block) {
        const BOOL result = GetMessageW(&message, nullptr, 0, 0);
        if (result <= 0) return result == 0 ? 0 : -1;
        TranslateMessage(&message);
        DispatchMessageW(&message);
        return 1;
    }
    int count = 0;
    while (PeekMessageW(&message, nullptr, 0, 0, PM_REMOVE)) {
        if (message.message == WM_QUIT) break;
        TranslateMessage(&message);
        DispatchMessageW(&message);
        ++count;
    }
    return count;
#else
    (void)block;
    return 0;
#endif
}

bool Win32NativeHost::dwm_backdrop_applied() const noexcept {
#ifdef _WIN32
    return impl_->backdrop_applied;
#else
    return false;
#endif
}

void Win32NativeHost::invalidate() {
#ifdef _WIN32
    if (impl_->hwnd != nullptr) InvalidateRect(impl_->hwnd, nullptr, FALSE);
#endif
}

} // namespace keel::ui_host
