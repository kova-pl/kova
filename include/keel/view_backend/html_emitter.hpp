#pragma once

#include "keel/view_backend/view_hir.hpp"

#include <memory>
#include <optional>

namespace keel::view_backend {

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

// Web-only metadata keyed by the slots in ViewHIR v1.
struct SsrCompileOptions {
    std::span<const SsrAttributeBinding> web_attributes;
    std::span<const SsrStyleVariantBinding> style_variants;
    bool inline_critical_css = false;
};

namespace detail { struct HtmlProgram; }

struct SsgAssets {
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
};

// Throws std::runtime_error for invalid input.
[[nodiscard]] SsrCompiledView compile_view_hir_to_ssr(const ViewHirUnit& unit);
[[nodiscard]] SsrCompiledView compile_view_hir_to_ssr(const ViewHirUnit& unit,
                                                      const SsrCompileOptions& options);

// Returns build-time assets if the view has no runtime imports.
[[nodiscard]] std::optional<SsgAssets> render_ssg(const SsrCompiledView& view);

} // namespace keel::view_backend
