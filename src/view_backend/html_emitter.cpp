#include "keel/view_backend/html_emitter.hpp"

#include "keel/common/sha256.hpp"
#include "utf8.hpp"

#include <algorithm>
#include <array>
#include <bit>
#include <charconv>
#include <cmath>
#include <cstring>
#include <map>
#include <stdexcept>

namespace keel::view_backend {
namespace detail {

struct HtmlInstruction {
    enum Kind { STATIC_HTML_CHUNK };
    Kind kind = STATIC_HTML_CHUNK;
    std::string html;
};

struct HtmlProgram {
    std::vector<std::vector<HtmlInstruction>> templates;
    std::string css;
    std::string css_filename;
    bool ssg = false;
};

} // namespace detail
namespace {

using detail::HtmlInstruction;
using detail::HtmlProgram;
using namespace std::string_view_literals;

void require(bool condition, const char* message) {
    if (!condition) throw std::runtime_error(message);
}

template<class T>
std::string_view format_number(char (&buffer)[64], T value) noexcept {
    const auto result = std::to_chars(buffer, buffer + sizeof(buffer), value);
    return {buffer, static_cast<size_t>(result.ptr - buffer)};
}

template<class T>
std::string number(T value) {
    char buffer[64];
    return std::string(format_number(buffer, value));
}

template<bool Attribute, class Write>
bool escape_html(std::string_view value, Write write) {
    size_t begin = 0;
    for (size_t i = 0; i < value.size(); ++i) {
        std::string_view entity;
        switch (value[i]) {
            case '&': entity = "&amp;"; break;
            case '<': entity = "&lt;"; break;
            case '>': entity = "&gt;"; break;
            case '"': if constexpr (Attribute) entity = "&quot;"; break;
            case '\'': if constexpr (Attribute) entity = "&#39;"; break;
        }
        if (entity.empty()) continue;
        if (!write(value.substr(begin, i - begin)) || !write(entity)) return false;
        begin = i + 1;
    }
    return write(value.substr(begin));
}

template<class Write>
bool escape_html_text(std::string_view value, Write write) {
    return escape_html<false>(value, write);
}

template<class Write>
bool escape_html_attr(std::string_view value, Write write) {
    return escape_html<true>(value, write);
}

bool ascii_prefix(std::string_view text, std::string_view prefix) noexcept {
    if (text.size() < prefix.size()) return false;
    return std::equal(prefix.begin(), prefix.end(), text.begin(), [](char lower, char actual) {
        if (actual >= 'A' && actual <= 'Z') actual += 'a' - 'A';
        return lower == actual;
    });
}

bool allowed_url(std::string_view url) noexcept {
    if (url.empty()) return true;
    if (std::ranges::any_of(url, [](unsigned char ch) {
            return ch <= 0x20 || ch == 0x7f || ch == '\\';
        })) return false;
    return ascii_prefix(url, "https://") || ascii_prefix(url, "http://") ||
           (url.starts_with('/') && !url.starts_with("//")) ||
           url.starts_with("./") || url.starts_with('#');
}

enum class HoleContext { Text, Attribute, Url };

template<class Write>
bool write_html_string(HoleContext context, std::string_view value, Write write) {
    switch (context) {
        case HoleContext::Text: return escape_html_text(value, write);
        case HoleContext::Attribute: return escape_html_attr(value, write);
        case HoleContext::Url: return !allowed_url(value) || escape_html_attr(value, write);
    }
    return false;
}

std::string_view attribute_name(SsrWebAttribute attribute) {
    switch (attribute) {
        case SsrWebAttribute::Href: return "href";
        case SsrWebAttribute::Src: return "src";
        case SsrWebAttribute::Rel: return "rel";
        case SsrWebAttribute::AriaLabel: return "aria-label";
        case SsrWebAttribute::DataTestId: return "data-testid";
    }
    throw std::runtime_error("unknown SSR web attribute");
}

HoleContext attribute_context(SsrWebAttribute attribute) noexcept {
    return attribute == SsrWebAttribute::Href || attribute == SsrWebAttribute::Src
           ? HoleContext::Url : HoleContext::Attribute;
}

struct CssProperty {
    std::string_view name;
    enum Format { Unused, Pixels, Scalar, Rgba, Keyword, CssTransform } format = Unused;
    std::span<const std::string_view> keywords = {};
};

constexpr std::array directions{"column"sv, "row"sv, "column-reverse"sv, "row-reverse"sv};
constexpr std::array alignments{"stretch"sv, "flex-start"sv, "center"sv, "flex-end"sv, "baseline"sv};
constexpr std::array justifications{"flex-start"sv, "center"sv, "flex-end"sv,
                                    "space-between"sv, "space-around"sv, "space-evenly"sv};
constexpr std::array shadows{"none"sv, "0 1px 2px #0003"sv, "0 2px 8px #0003"sv,
                             "0 4px 16px #0003"sv};
constexpr std::array fonts{"system-ui"sv, "sans-serif"sv, "serif"sv, "monospace"sv};

constexpr CssProperty css_property(PropertyId id) {
    using enum PropertyId;
    using enum CssProperty::Format;
    switch (id) {
        case Transform: return {"transform", CssTransform};
        case Opacity: return {"opacity", Scalar};
        case Bg: return {"background-color", Rgba};
        case Color: return {"color", Rgba};
        case BorderColor: return {"border-color", Rgba};
        case Shadow: return {"box-shadow", Keyword, shadows};
        case Radius: return {"border-radius", Pixels};
        case Width: return {"width", Pixels};
        case Height: return {"height", Pixels};
        case MinWidth: return {"min-width", Pixels};
        case MinHeight: return {"min-height", Pixels};
        case MaxWidth: return {"max-width", Pixels};
        case MaxHeight: return {"max-height", Pixels};
        case Padding: return {"padding", Pixels};
        case Margin: return {"margin", Pixels};
        case Gap: return {"gap", Pixels};
        case Flex: return {"flex-grow", Scalar};
        case Direction: return {"flex-direction", Keyword, directions};
        case Align: return {"align-items", Keyword, alignments};
        case Justify: return {"justify-content", Keyword, justifications};
        case Font: return {"font-family", Keyword, fonts};
        case FontSize: return {"font-size", Pixels};
        case BorderWidth: return {"border-width", Pixels};
        default: return {};
    }
}

// Transform is the only CSS property backed by a string in ViewHIR. Its value
// cannot introduce a declaration or an HTML delimiter.
bool safe_transform(std::string_view value) noexcept {
    return !value.empty() && std::ranges::all_of(value, [](unsigned char ch) {
        return (ch >= 'a' && ch <= 'z') || (ch >= 'A' && ch <= 'Z') ||
               (ch >= '0' && ch <= '9') || std::string_view(" +-,.()%").find(ch) != std::string_view::npos;
    });
}

template<class Write>
bool write_css_value(CssProperty property, uint64_t bits, std::string_view text, Write write) {
    switch (property.format) {
        case CssProperty::Pixels: case CssProperty::Scalar: {
            float value = std::bit_cast<float>(static_cast<uint32_t>(bits));
            if (!std::isfinite(value)) return false;
            if (value == 0) value = 0; // Canonicalize negative zero.
            char buffer[64];
            return write(format_number(buffer, value)) &&
                   (property.format != CssProperty::Pixels || value == 0 || write("px"));
        }
        case CssProperty::Rgba: {
            constexpr char hex[] = "0123456789abcdef";
            char buffer[9] = {'#'};
            for (size_t i = 0; i < 8; ++i) buffer[i + 1] = hex[(bits >> (28 - i * 4)) & 15];
            return write(std::string_view(buffer, sizeof(buffer)));
        }
        case CssProperty::Keyword:
            return bits < property.keywords.size() && write(property.keywords[bits]);
        case CssProperty::CssTransform: return safe_transform(text) && write(text);
        case CssProperty::Unused: return false;
    }
    return false;
}

auto append_to(std::string& string) {
    return [&string](std::string_view value) {
        string += value;
        return true;
    };
}

using PropertySet = std::map<PropertyId, const Literal*>;
using SlotKey = std::pair<uint32_t, uint32_t>;

SlotKey slot_key(SsrSlot slot) { return {slot.template_id, slot.structural_slot_id}; }

class HtmlCompiler {
public:
    HtmlCompiler(const ViewHirUnit& unit, const SsrCompileOptions& options)
        : unit_(unit), options_(options) {}

    std::shared_ptr<const HtmlProgram> compile() {
        require(unit_.schema == kViewHirSchema, "unsupported SSR ViewHIR schema");
        require(!unit_.templates.empty(), "missing SSR entry template");
        for (const auto& attribute : options_.web_attributes)
            attributes_[slot_key(attribute.node)].push_back(&attribute);
        for (const auto& variant : options_.style_variants)
            variants_[slot_key(variant.node)].push_back(&variant);

        program_->templates.resize(1);
        compile_template(unit_.templates.front(), program_->templates.front());
        require(attributes_.empty() && variants_.empty(), "SSR metadata refers to an unknown slot");
        for (const auto& [rule, css_class] : css_classes_) emit_css_rule(rule, css_class);
        program_->css_filename = "view-" + common::sha256_hex(program_->css) + ".css";
        program_->ssg = unit_.field_imports.empty() && unit_.callback_imports.empty() &&
                        unit_.child_imports.empty();
        if (options_.inline_critical_css && !program_->css.empty()) {
            auto& entry = program_->templates.front();
            entry.front().html.insert(0, "<style>" + program_->css + "</style>");
        }
        return std::move(program_);
    }

private:
    // 0 is the base class, 1..4 are variants in cascade order.
    using CssRule = std::pair<unsigned, std::string>;
    const ViewHirUnit& unit_;
    const SsrCompileOptions& options_;
    std::shared_ptr<HtmlProgram> program_ = std::make_shared<HtmlProgram>();
    std::map<SlotKey, std::vector<const SsrAttributeBinding*>> attributes_;
    std::map<SlotKey, std::vector<const SsrStyleVariantBinding*>> variants_;
    std::map<CssRule, std::string> css_classes_;
    std::map<std::string, const CssRule*> css_hashes_;

    void emit_css_rule(const CssRule& rule, std::string_view css_class) {
        const auto& [variant, declaration] = rule;
        constexpr std::array suffix{""sv, ":hover"sv, ":active"sv, ":focus-visible"sv, ""sv};
        if (variant == 4) program_->css += "@media(prefers-color-scheme:dark){";
        program_->css += '.';
        program_->css += css_class;
        program_->css += suffix[variant];
        program_->css += '{' + declaration + '}';
        if (variant == 4) program_->css += '}';
        program_->css += '\n';
    }

    void add_class(std::string& classes, std::string declaration, unsigned variant = 0) {
        const auto [it, inserted] = css_classes_.try_emplace(CssRule{variant, std::move(declaration)});
        auto& [rule, css_class] = *it;
        if (inserted) {
            css_class = "k_" + common::sha256_hex(number(variant) + ":" + rule.second).substr(0, 8);
            require(css_hashes_.emplace(css_class, &rule).second, "SSR atomic CSS hash collision");
        }
        if (!classes.empty()) classes += ' ';
        classes += css_class;
    }

    static void merge_props(PropertySet& properties, const std::vector<PropertyWrite>& writes) {
        for (const auto& write : writes) {
            require(property_schema(write.property_id) != nullptr, "unknown SSR property");
            properties[write.property_id] = &write.value;
        }
    }

    const StyleConstant& style(uint32_t idx) const {
        require(idx < unit_.style_constants.size(), "invalid SSR style index");
        return unit_.style_constants[idx];
    }

    void add_style(std::string& classes, const PropertySet& props, unsigned variant = 0) {
        for (const auto& [id, value] : props) {
            const auto css = css_property(id);
            if (css.name.empty()) continue;
            require(value->codec_id == property_schema(id)->codec_id, "invalid SSR CSS property type");
            std::string declaration(css.name);
            declaration += ':';
            require(write_css_value(css, value->bits, value->text, append_to(declaration)),
                    "invalid SSR CSS value");
            add_class(classes, std::move(declaration), variant);
        }
    }

    void emit_classes(std::string& html, const ViewNode& node, SlotKey slot,
                      const PropertySet& properties) {
        std::string classes;
        const auto primitive = node.primitive;
        if (primitive == PrimitiveKind::View || properties.contains(PropertyId::Direction))
            add_class(classes, "display:flex");
        if (primitive == PrimitiveKind::Scroll || primitive == PrimitiveKind::VirtualList)
            add_class(classes, "overflow:auto");
        if (primitive == PrimitiveKind::Overlay) add_class(classes, "position:absolute");
        if (node.boundary_flags & BOUNDARY_RELAYOUT_RIGID) {
            add_class(classes, node.boundary_flags & BOUNDARY_REPAINT_LAYER
                               ? "contain:size layout paint" : "contain:size layout");
        } else if (node.boundary_flags & BOUNDARY_REPAINT_LAYER) {
            add_class(classes, "contain:paint");
        }
        if (properties.contains(PropertyId::BorderWidth)) add_class(classes, "border-style:solid");
        add_style(classes, properties);
        if (const auto binding = variants_.extract(slot); !binding.empty()) {
            std::array<const SsrStyleVariantBinding*, 4> ordered{};
            for (const auto* entry : binding.mapped()) {
                const auto variant = static_cast<unsigned>(entry->variant);
                require(variant < ordered.size() && !ordered[variant], "invalid SSR style variant");
                ordered[variant] = entry;
            }
            for (unsigned variant = 0; variant < ordered.size(); ++variant) {
                if (!ordered[variant]) continue;
                PropertySet overrides;
                merge_props(overrides, style(ordered[variant]->style_idx).props);
                if (overrides.contains(PropertyId::BorderWidth))
                    add_class(classes, "border-style:solid", variant + 1);
                add_style(classes, overrides, variant + 1);
            }
        }
        if (!classes.empty()) html += " class=\"" + classes + '"';
    }

    void compile_node(const ViewTemplate& view, uint32_t index, uint32_t depth,
                      std::string& html, size_t& visited) {
        require(depth <= kMaxViewDepth, "SSR node depth exceeded");
        ++visited;
        const auto& node = view.nodes[index];
        require(node.rx_bindings.empty() && node.event_bindings.empty(),
                "static SSR compilation requires constant nodes");
        const auto slot = slot_key({view.template_id, node.structural_slot_id});
        PropertySet properties;
        if (node.style_idx != kNoIndex) merge_props(properties, style(node.style_idx).props);
        merge_props(properties, node.props);
        for (const auto& bag : node.platform_bags)
            if (bag.platform_mask & PLATFORM_WEB) merge_props(properties, bag.props);

        const auto explicit_attrs = attributes_.extract(slot);
        std::map<SsrWebAttribute, const Literal*> attrs;
        if (!explicit_attrs.empty()) {
            for (const auto* binding : explicit_attrs.mapped()) {
                const auto& expr = binding->expression;
                require(expr.size() == 1 && expr.front().op == ExprOp::Literal,
                        "static SSR attribute requires a literal");
                require(attrs.emplace(binding->attribute, &expr.front().value).second,
                        "duplicate SSR web attribute");
            }
        }

        const auto primitive = static_cast<size_t>(node.primitive);
        constexpr std::array tags{"div"sv, "span"sv, "img"sv, "div"sv, "div"sv,
                                  "input"sv, "canvas"sv, "div"sv};
        require(primitive < tags.size(), "unknown SSR primitive");
        const auto tag = attrs.contains(SsrWebAttribute::Href) && node.primitive == PrimitiveKind::View
                         ? "a"sv : tags[primitive];
        const bool void_element = tag == "img" || tag == "input";
        require(!void_element || node.children.empty(), "SSR void element has children");

        html += '<';
        html += tag;
        emit_classes(html, node, slot, properties);
        for (const auto& [attribute, literal] : attrs) {
            require(literal->codec_id == CodecId::GermanString24 && detail::valid_utf8(literal->text),
                    "invalid SSR web attribute literal");
            html += ' ';
            html += attribute_name(attribute);
            html += "=\"";
            write_html_string(attribute_context(attribute), literal->text, append_to(html));
            html += '"';
        }
        if (!void_element) html += '>';
        if (const auto text = properties.find(PropertyId::Text); text != properties.end()) {
            const auto& literal = *text->second;
            require(literal.codec_id == CodecId::GermanString24 && detail::valid_utf8(literal.text),
                    "invalid SSR text literal");
            if (void_element) html += tag == "img" ? " alt=\"" : " value=\"";
            write_html_string(void_element ? HoleContext::Attribute : HoleContext::Text,
                              literal.text, append_to(html));
            if (void_element) html += '"';
        }
        if (void_element) html += '>';
        for (const auto& child : node.children)
            compile_node(view, child.index, depth + 1, html, visited);
        if (!void_element) {
            html += "</";
            html += tag;
            html += '>';
        }
    }

    void compile_template(const ViewTemplate& view, std::vector<HtmlInstruction>& code) {
        std::vector<bool> has_parent(view.nodes.size());
        for (const auto& node : view.nodes) {
            for (const auto& child : node.children) {
                require(child.kind == ChildKind::Node, "static SSR compilation requires constant children");
                require(child.index < view.nodes.size() && !has_parent[child.index],
                        "invalid SSR child node");
                has_parent[child.index] = true;
            }
        }
        std::string html;
        size_t visited = 0;
        for (size_t i = 0; i < view.nodes.size(); ++i)
            if (!has_parent[i]) compile_node(view, static_cast<uint32_t>(i), 1, html, visited);
        require(visited == view.nodes.size(), "cyclic SSR node tree");
        if (!html.empty()) code.push_back({HtmlInstruction::STATIC_HTML_CHUNK, std::move(html)});
    }
};

} // namespace

bool SsrBuffer::write(std::string_view bytes) noexcept {
    if (bytes.empty()) return true;
    if (bytes.size() > std::numeric_limits<size_t>::max() - size_) return false;
    if (callback_) {
        if (!callback_(context_, bytes)) return false;
    } else {
        if (bytes.size() > storage_.size() - size_) return false;
        std::memcpy(storage_.data() + size_, bytes.data(), bytes.size());
    }
    size_ += bytes.size();
    return true;
}

SsrCompiledView::SsrCompiledView(std::shared_ptr<const HtmlProgram> program)
    : program_(std::move(program)) {}

size_t SsrCompiledView::static_html_chunk_count() const noexcept {
    return program_->templates.front().size();
}

std::string_view SsrCompiledView::css() const noexcept { return program_->css; }
std::string_view SsrCompiledView::css_filename() const noexcept { return program_->css_filename; }

SsrCompiledView compile_view_hir_to_ssr(const ViewHirUnit& unit) {
    return compile_view_hir_to_ssr(unit, {});
}

SsrCompiledView compile_view_hir_to_ssr(const ViewHirUnit& unit, const SsrCompileOptions& options) {
    return SsrCompiledView(HtmlCompiler(unit, options).compile());
}

std::optional<SsgAssets> render_ssg(const SsrCompiledView& view) {
    const auto& program = *view.program_;
    if (!program.ssg) return std::nullopt;
    const auto& entry = program.templates.front();
    return SsgAssets{entry.empty() ? std::string{} : entry.front().html, program.css, program.css_filename};
}

} // namespace keel::view_backend
