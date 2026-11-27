#pragma once

#include "keel/view_backend/view_hir.hpp"

#include <cstddef>
#include <memory>
#include <optional>

namespace keel::view_backend {

struct ViewHostRegistry;

// A sink borrows either fixed storage or a callback. The callback must accept
// the whole chunk or return false. Bytes already written survive a failure.
class SsrBuffer {
public:
    using WriteCallback = bool (*)(void*, std::string_view) noexcept;

    explicit SsrBuffer(std::span<char> storage) noexcept : storage_(storage) {}
    SsrBuffer(WriteCallback callback, void* context) noexcept
        : callback_(callback), context_(context) {}

    [[nodiscard]] bool write(std::string_view bytes) noexcept;
    [[nodiscard]] size_t size() const noexcept { return size_; }
    [[nodiscard]] std::string_view written() const noexcept {
        return size_ && !callback_ ? std::string_view(storage_.data(), size_) : std::string_view{};
    }
    void reset() noexcept { size_ = 0; }

private:
    std::span<char> storage_;
    WriteCallback callback_ = nullptr;
    void* context_ = nullptr;
    size_t size_ = 0;
};

struct SsrSlot {
    uint32_t template_id = 0;
    uint32_t structural_slot_id = 0;
    bool operator==(const SsrSlot&) const = default;
};

enum class SsrWebAttribute { Href, Src, Rel, AriaLabel, DataTestId };

struct SsrAttributeBinding {
    SsrSlot node;
    SsrWebAttribute attribute = SsrWebAttribute::AriaLabel;
    std::vector<ExprInstruction> expression;
};

enum class SsrStyleVariant { Hover, Active, FocusVisible, Dark };

struct SsrStyleVariantBinding {
    SsrSlot node;
    SsrStyleVariant variant = SsrStyleVariant::Hover;
    uint32_t style_idx = kNoIndex;
};

struct SsrEachKeyBinding {
    SsrSlot list;
    // Evaluated in the current row. String and integer keys are supported.
    std::vector<ExprInstruction> expression;
};

struct SsrEventBinding {
    SsrSlot node;
    uint32_t event_id = 0;
    uint32_t chunk = 0;
    // A value serialized as UTF-8 or a canonical scalar, then percent-encoded.
    // An empty expression denotes an empty capture.
    std::vector<ExprInstruction> capture;
};

// Web-only metadata keyed by the slots in ViewHIR v1. Events without metadata
// use chunk 0 and an empty capture. The lowest event ID uses data-keel-msg and
// data-keel-event. Additional IDs use data-keel-msg-<event_id>.
struct SsrCompileOptions {
    std::span<const SsrAttributeBinding> web_attributes = {};
    std::span<const SsrStyleVariantBinding> style_variants = {};
    std::span<const SsrEachKeyBinding> each_keys = {};
    std::span<const SsrEventBinding> events = {};
    // Reuse the native host's type contracts for ReadSignal and DispatchThunk.
    const ViewHostRegistry* host_registry = nullptr;
    bool inline_critical_css = false;
};

struct SsrValue {
    CodecId codec = CodecId::Bool;
    uint64_t bits = 0;
    std::string_view text = {};
};

struct SsrRowScope {
    const SsrRowScope* parent;
    SsrSlot list;
    uint32_t index;
    // The current row's key is absent during key evaluation. Keyed rows are
    // delimited in the enclosing slot by <!--keel-row:HEX--> and <!--/keel-row-->.
    // HEX encodes the canonical key bytes with lowercase hexadecimal digits.
    std::optional<std::string_view> key;
};

enum class SsrRenderResult { Ok, OutputRejected, InvalidData, ScratchExhausted, ArithmeticError };

struct SsrDataSource {
    // Default field reads use the HIR byte offset in this native-layout state.
    // A host may supply read_field for multiple owners or per-row state. It
    // returns the bytes of the requested field, starting at that field.
    std::span<const std::byte> state = {};
    void* context = nullptr;
    std::span<const std::byte> (*read_field)(void*, const FieldImport&,
                                            const SsrRowScope*) noexcept = nullptr;
    bool (*read_signal)(void*, uint64_t handle, const SsrRowScope*, SsrValue&) noexcept = nullptr;
    bool (*dispatch_thunk)(void*, const CallbackImport&, const SsrRowScope*,
                           std::span<const SsrValue>, SsrValue&) noexcept = nullptr;
    SsrRenderResult (*render_child)(void*, const ChildViewImport&, const SsrRowScope*,
                                    SsrBuffer&) noexcept = nullptr;
    // Optional request arena for expression strings and keyed lists.
    // Host callbacks run synchronously and must preserve the allocation
    // contract. Returned field bytes and values remain valid until consumed.
    std::span<char> scratch = {};
};

namespace detail { struct HtmlProgram; }

struct SsgAssets {
    // The HTML fragment and separately publishable stylesheet.
    std::string html;
    std::string css;
    std::string css_filename;
};

class SsrCompiledView {
public:
    [[nodiscard]] size_t static_html_chunk_count() const noexcept;
    [[nodiscard]] std::string_view css() const noexcept;
    [[nodiscard]] std::string_view css_filename() const noexcept;

private:
    explicit SsrCompiledView(std::shared_ptr<const detail::HtmlProgram> program);
    std::shared_ptr<const detail::HtmlProgram> program_;

    friend SsrCompiledView compile_view_hir_to_ssr(const ViewHirUnit&, const SsrCompileOptions&);
    friend std::optional<SsgAssets> render_ssg(const SsrCompiledView&);
    friend SsrRenderResult render_ssr_stream(const SsrCompiledView&, const SsrDataSource&,
                                              SsrBuffer&) noexcept;
};

// Throws std::runtime_error for invalid input.
[[nodiscard]] SsrCompiledView compile_view_hir_to_ssr(const ViewHirUnit& unit);
[[nodiscard]] SsrCompiledView compile_view_hir_to_ssr(const ViewHirUnit& unit,
                                                      const SsrCompileOptions& options);

// Returns build-time assets for views without field or callback imports or
// calls to externally linked child views.
[[nodiscard]] std::optional<SsgAssets> render_ssg(const SsrCompiledView& view);

// Renders once, appending to out. Scratch and output must not overlap.
[[nodiscard]] SsrRenderResult render_ssr_stream(const SsrCompiledView& view,
                                                const SsrDataSource& data, SsrBuffer& out) noexcept;

} // namespace keel::view_backend
