#include "keel/view_backend/html_emitter.hpp"

#include "keel/common/sha256.hpp"
#include "keel/runtime/rt_types.h"
#include "keel/view_backend/kview_verifier.hpp"
#include "utf8.hpp"

#include <algorithm>
#include <array>
#include <bit>
#include <charconv>
#include <cmath>
#include <cstring>
#include <limits>
#include <map>
#include <set>
#include <stdexcept>
#include <type_traits>
#include <utility>

#if defined(_MSC_VER)
#define KEEL_HTML_NOINLINE __declspec(noinline)
#else
#define KEEL_HTML_NOINLINE [[gnu::noinline]]
#endif

namespace keel::view_backend {
namespace detail {

enum class HoleContext { Text, Attribute, Url, Capture };

struct ExpressionOp {
    ExprOp op;
    CodecId codec;
    uint32_t index;
    uint64_t bits;
    std::string text;
    uint32_t arity = 0;
};

struct HtmlExpression {
    using ScalarFormatter = std::string_view (*)(char (&)[64], uint64_t) noexcept;

    std::vector<ExpressionOp> code;
    CodecId result;
    ScalarFormatter unescaped = nullptr;
};

struct HtmlInstruction {
    enum Kind { STATIC_HTML_CHUNK, VALUE, CSS_VALUE, CHILD };
    Kind kind = STATIC_HTML_CHUNK;
    std::string html;
    uint32_t operand = kNoIndex; // Expression or child operation index.
    HoleContext context = HoleContext::Text;
    PropertyId property = PropertyId::Text;
};

using HtmlCode = std::vector<HtmlInstruction>;

struct HtmlChild {
    ChildKind kind;
    SsrSlot slot;
    uint32_t target;
    uint32_t alternate = kNoIndex;
    uint32_t expression = kNoIndex;
    uint32_t key = kNoIndex;
};

struct HtmlProgram {
    std::vector<HtmlCode> templates;
    std::vector<HtmlExpression> expressions;
    std::vector<FieldImport> fields;
    std::vector<CallbackImport> callbacks;
    std::vector<ChildViewImport> child_imports;
    std::vector<HtmlChild> children;
    std::string css;
    std::string css_filename;
    bool ssg = false;
};

} // namespace detail
namespace {

using detail::HtmlInstruction;
using detail::HtmlProgram;
using detail::HoleContext;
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

template<bool Percent, class Write>
bool encode_bytes(std::string_view value, Write write) {
    constexpr char hex[] = "0123456789abcdef";
    char buffer[192];
    size_t size = 0;
    for (const unsigned char ch : value) {
        if (size > sizeof(buffer) - 3) {
            if (!write(std::string_view(buffer, size))) return false;
            size = 0;
        }
        if constexpr (Percent) {
            if ((ch >= 'a' && ch <= 'z') || (ch >= 'A' && ch <= 'Z') ||
                (ch >= '0' && ch <= '9') || ch == '-' || ch == '_' || ch == '.' || ch == '~') {
                buffer[size++] = static_cast<char>(ch);
                continue;
            }
            buffer[size++] = '%';
        }
        buffer[size++] = hex[ch >> 4];
        buffer[size++] = hex[ch & 15];
    }
    return size == 0 || write(std::string_view(buffer, size));
}

template<class Write>
bool write_html_string(HoleContext context, std::string_view value, Write write) {
    switch (context) {
        case HoleContext::Text: return escape_html_text(value, write);
        case HoleContext::Attribute: return escape_html_attr(value, write);
        case HoleContext::Url: return !allowed_url(value) || escape_html_attr(value, write);
        case HoleContext::Capture: return encode_bytes<true>(value, write);
    }
    return false;
}

constexpr bool scalar_codec(CodecId codec) noexcept {
    using enum CodecId;
    return (codec >= Bool && codec <= F64) || codec == EnumTag32;
}

constexpr bool numeric_codec(CodecId codec) noexcept {
    return codec >= CodecId::I32 && codec <= CodecId::F64;
}

constexpr bool value_codec(CodecId codec) noexcept {
    return scalar_codec(codec) || codec == CodecId::GermanString24;
}

template<CodecId Codec>
std::string_view format_scalar_bits(char (&buffer)[64], uint64_t bits) noexcept {
    using enum CodecId;
    if constexpr (Codec == Bool) {
        constexpr std::array names{"false"sv, "true"sv};
        return names[bits != 0];
    } else if constexpr (Codec == I32) {
        return format_number(buffer, std::bit_cast<int32_t>(static_cast<uint32_t>(bits)));
    } else if constexpr (Codec == I64) {
        return format_number(buffer, std::bit_cast<int64_t>(bits));
    } else if constexpr (Codec == U32 || Codec == EnumTag32) {
        return format_number(buffer, static_cast<uint32_t>(bits));
    } else if constexpr (Codec == U64) {
        return format_number(buffer, bits);
    } else if constexpr (Codec == F32) {
        return format_number(buffer, std::bit_cast<float>(static_cast<uint32_t>(bits)));
    } else {
        static_assert(Codec == F64);
        return format_number(buffer, std::bit_cast<double>(bits));
    }
}

constexpr detail::HtmlExpression::ScalarFormatter scalar_formatter(CodecId codec) noexcept {
    using enum CodecId;
    switch (codec) {
        case Bool: return format_scalar_bits<Bool>;
        case I32: return format_scalar_bits<I32>;
        case I64: return format_scalar_bits<I64>;
        case U32: case EnumTag32: return format_scalar_bits<U32>;
        case U64: return format_scalar_bits<U64>;
        case F32: return format_scalar_bits<F32>;
        case F64: return format_scalar_bits<F64>;
        case GermanString24: case SignalHandle8: return nullptr;
    }
    return nullptr;
}

std::string_view format_scalar(char (&buffer)[64], SsrValue value) noexcept {
    const auto format = scalar_formatter(value.codec);
    return format ? format(buffer, value.bits) : std::string_view{};
}

template<class Write>
bool write_html_value(HoleContext context, SsrValue value, Write write) {
    if (value.codec == CodecId::GermanString24) return write_html_string(context, value.text, write);
    char buffer[64];
    const auto text = format_scalar(buffer, value);
    return context == HoleContext::Capture ? encode_bytes<true>(text, write) : write(text);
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
        case Flex: return {"flex", Scalar};
        case Direction: return {"flex-direction", Keyword, directions};
        case Align: return {"align-items", Keyword, alignments};
        case Justify: return {"justify-content", Keyword, justifications};
        case Font: return {"font-family", Keyword, fonts};
        case FontSize: return {"font-size", Pixels};
        case BorderWidth: return {"border-width", Pixels};
        default: return {};
    }
}

// Only transform functions with flat arguments can reach the stylesheet.
bool safe_transform(std::string_view value) noexcept {
    constexpr std::array functions{"matrix"sv, "matrix3d"sv, "perspective"sv, "rotate"sv, "rotate3d"sv,
                                   "rotatex"sv, "rotatey"sv, "rotatez"sv, "scale"sv, "scale3d"sv,
                                   "scalex"sv, "scaley"sv, "scalez"sv, "skew"sv, "skewx"sv, "skewy"sv,
                                   "translate"sv, "translate3d"sv, "translatex"sv, "translatey"sv, "translatez"sv};
    const auto first = value.find_first_not_of(' ');
    if (first == value.npos) return false;
    value = value.substr(first, value.find_last_not_of(' ') - first + 1);
    if (value.size() == 4 && ascii_prefix(value, "none")) return true;
    while (!value.empty()) {
        const auto left = value.find('(');
        if (left == value.npos) return false;
        const auto name = value.substr(0, left);
        if (std::ranges::none_of(functions, [name](std::string_view known) {
                return name.size() == known.size() && ascii_prefix(name, known);
            })) return false;
        const auto right = value.find(')', left + 1);
        if (right == value.npos || right == left + 1) return false;
        const auto args = value.substr(left + 1, right - left - 1);
        if (!std::ranges::all_of(args, [](unsigned char ch) {
                return (ch >= 'a' && ch <= 'z') || (ch >= 'A' && ch <= 'Z') ||
                       (ch >= '0' && ch <= '9') || " +-,.%"sv.find(ch) != std::string_view::npos;
            })) return false;
        value.remove_prefix(right + 1);
        while (value.starts_with(' ')) value.remove_prefix(1);
    }
    return true;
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

detail::HtmlExpression compile_expression(const ViewHirUnit& unit, const ViewHostRegistry* registry,
                                          const std::vector<ExprInstruction>& expression) {
    using enum ExprOp;
    using enum CodecId;
    std::vector<CodecId> stack;
    detail::HtmlExpression compiled{{}, Bool};
    auto pop = [&] {
        require(!stack.empty(), "SSR expression stack underflow");
        const auto value = stack.back();
        stack.pop_back();
        return value;
    };
    for (const auto& instruction : expression) {
        const auto index = instruction.import_idx;
        detail::ExpressionOp op{instruction.op, Bool, index, 0, {}};
        CodecId result = Bool;
        switch (instruction.op) {
            case Literal: {
                const auto& literal = instruction.value;
                result = literal.codec_id;
                require(value_codec(result), "invalid SSR literal type");
                if (result == GermanString24) {
                    require(literal.bits == 0 && detail::valid_utf8(literal.text),
                            "invalid SSR string literal");
                    op.text = literal.text;
                } else {
                    require(literal.text.empty(), "invalid SSR scalar literal");
                    op.bits = literal.bits;
                }
                break;
            }
            case ReadField: case ReadSignal: {
                require(index < unit.field_imports.size(), "invalid SSR field import");
                const auto& field = unit.field_imports[index];
                require(field.width == codec_width(field.codec_id) && std::has_single_bit(field.align) &&
                        field.offset % field.align == 0, "invalid SSR field layout");
                result = field.codec_id;
                if (instruction.op == ReadSignal) {
                    require(result == SignalHandle8 && registry, "missing SSR signal type contract");
                    const auto it = registry->signal_value_codecs.find({field.owner_type_id, field.field_id});
                    require(it != registry->signal_value_codecs.end(), "missing SSR signal value type");
                    result = it->second;
                }
                require(value_codec(result), "invalid SSR field value type");
                break;
            }
            case DispatchThunk: {
                require(index < unit.callback_imports.size() && registry, "missing SSR thunk contract");
                const auto& imported = unit.callback_imports[index];
                const auto contract = std::ranges::find_if(registry->callback_imports, [&](const auto& entry) {
                    return entry.import.callback_id == imported.callback_id &&
                           entry.import.signature_id == imported.signature_id &&
                           entry.import.role == imported.role;
                });
                require(contract != registry->callback_imports.end() && imported.role != CallbackRole::EventVoid &&
                        contract->result && value_codec(*contract->result), "invalid SSR thunk contract");
                for (auto it = contract->parameters.rbegin(); it != contract->parameters.rend(); ++it)
                    require(pop() == *it, "SSR thunk argument type mismatch");
                result = *contract->result;
                op.arity = static_cast<uint32_t>(contract->parameters.size());
                break;
            }
            case Add: case Subtract: case Multiply: case Divide: case Less: case Equal: {
                const auto rhs = pop();
                require(pop() == rhs && (instruction.op == Equal || numeric_codec(rhs)),
                        "SSR binary expression type mismatch");
                op.codec = rhs;
                result = instruction.op == Equal || instruction.op == Less ? Bool : rhs;
                break;
            }
            case Not:
                require(pop() == Bool, "SSR logical expression type mismatch");
                break;
            case And: case Or:
                require(pop() == Bool && pop() == Bool, "SSR logical expression type mismatch");
                break;
            case ToString:
                (void)pop();
                result = GermanString24;
                break;
            case Concat:
                require(pop() == GermanString24 && pop() == GermanString24, "SSR concat requires strings");
                result = GermanString24;
                break;
            default:
                throw std::runtime_error("unknown SSR expression opcode");
        }
        if (instruction.op != Equal && instruction.op != Less) op.codec = result;
        compiled.code.push_back(std::move(op));
        require(stack.size() < kMaxViewDepth, "SSR expression depth exceeded");
        stack.push_back(result);
    }
    require(stack.size() == 1, "unbalanced SSR expression");
    compiled.result = stack.back();
    return compiled;
}

using PropertySet = std::map<PropertyId, const Literal*>;
using SlotKey = std::pair<uint32_t, uint32_t>;

SlotKey slot_key(SsrSlot slot) { return {slot.template_id, slot.structural_slot_id}; }

using Expression = std::vector<ExprInstruction>;

bool reads_data(ExprOp op) {
    return op == ExprOp::ReadField || op == ExprOp::ReadSignal || op == ExprOp::DispatchThunk;
}

bool is_constant(const Expression& expression) {
    return std::ranges::none_of(expression, reads_data, &ExprInstruction::op);
}

Literal fold_expression(const detail::HtmlExpression& expression);

class HtmlBuilder {
public:
    explicit HtmlBuilder(detail::HtmlCode& code) : code_(code) {}

    std::string html;

    void flush() {
        if (!html.empty()) code_.push_back({HtmlInstruction::STATIC_HTML_CHUNK, std::exchange(html, {})});
    }

    void emit(HtmlInstruction instruction) {
        flush();
        code_.push_back(std::move(instruction));
    }

private:
    detail::HtmlCode& code_;
};

std::string anchor(uint32_t slot, bool closing = false) {
    return (closing ? "<!--/k:" : "<!--k:") + number(slot) + "-->";
}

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
        for (const auto& each : options_.each_keys)
            require(keys_.emplace(slot_key(each.list), &each).second, "duplicate SSR each key binding");
        for (const auto& event : options_.events)
            events_[slot_key(event.node)].push_back(&event);

        program_->fields = unit_.field_imports;
        program_->callbacks = unit_.callback_imports;
        program_->child_imports = unit_.child_imports;
        require(unit_.templates.size() < kNoIndex, "too many SSR templates");
        for (uint32_t i = 0; i < unit_.templates.size(); ++i)
            require(template_indices_.emplace(unit_.templates[i].template_id, i).second,
                    "duplicate SSR template ID");
        program_->templates.resize(unit_.templates.size());
        depths_.resize(unit_.templates.size());
        active_.resize(unit_.templates.size());
        compile_template(0, 0);
        require(attributes_.empty() && variants_.empty() && keys_.empty() && events_.empty(),
                "SSR metadata refers to an unknown or unreachable slot");
        for (const auto& [rule, css_class] : css_classes_) emit_css_rule(rule, css_class);
        program_->css_filename = "view-" + common::sha256_hex(program_->css) + ".css";
        program_->ssg = unit_.field_imports.empty() && unit_.callback_imports.empty() &&
                        std::ranges::none_of(program_->children, [](const auto& child) {
                            return child.kind == ChildKind::View;
                        });
        if (options_.inline_critical_css && !program_->css.empty()) {
            auto& entry = program_->templates.front();
            auto critical = "<style>" + program_->css + "</style>";
            if (!entry.empty() && entry.front().kind == HtmlInstruction::STATIC_HTML_CHUNK)
                entry.front().html.insert(0, critical);
            else
                entry.insert(entry.begin(), {HtmlInstruction::STATIC_HTML_CHUNK, std::move(critical)});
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
    std::map<SlotKey, const SsrEachKeyBinding*> keys_;
    std::map<SlotKey, std::vector<const SsrEventBinding*>> events_;
    std::map<uint32_t, uint32_t> template_indices_;
    std::vector<uint32_t> depths_;
    std::vector<bool> active_;
    std::map<CssRule, std::string> css_classes_;
    std::set<std::string> css_hashes_;

    struct TemplateBuild {
        const ViewTemplate& view;
        HtmlBuilder builder;
        uint32_t base_depth;
        uint32_t longest = 1;
        size_t visited = 0;
    };

    uint32_t add_expression(detail::HtmlExpression expression) {
        if (expression.code.size() > 1 &&
            std::ranges::none_of(expression.code, reads_data, &detail::ExpressionOp::op)) {
            auto literal = fold_expression(expression);
            expression.code.clear();
            expression.code.push_back({ExprOp::Literal, literal.codec_id, 0, literal.bits,
                                       std::move(literal.text)});
        }
        require(program_->expressions.size() < kNoIndex, "too many SSR expressions");
        const auto index = static_cast<uint32_t>(program_->expressions.size());
        program_->expressions.push_back(std::move(expression));
        return index;
    }

    void emit_value(HtmlBuilder& builder, HoleContext context, const Expression& expression) {
        auto compiled = compile_expression(unit_, options_.host_registry, expression);
        require(context != HoleContext::Url || compiled.result == CodecId::GermanString24,
                "SSR URL attributes require strings");
        if (is_constant(expression)) {
            const auto literal = fold_expression(compiled);
            write_html_value(context, {literal.codec_id, literal.bits, literal.text}, append_to(builder.html));
        } else {
            if (context == HoleContext::Text || context == HoleContext::Attribute)
                compiled.unescaped = scalar_formatter(compiled.result);
            builder.emit({HtmlInstruction::VALUE, {}, add_expression(std::move(compiled)), context});
        }
    }

    void emit_events(HtmlBuilder& builder, const ViewNode& node, SlotKey slot) {
        std::map<uint32_t, const SsrEventBinding*> descriptors;
        if (auto entries = events_.extract(slot); !entries.empty()) {
            for (const auto* entry : entries.mapped())
                require(descriptors.emplace(entry->event_id, entry).second,
                        "duplicate SSR event metadata");
        }
        std::map<uint32_t, const CallbackImport*> events;
        for (const auto& event : node.event_bindings) {
            require(event.callback_idx < unit_.callback_imports.size(), "invalid SSR event callback index");
            const auto& callback = unit_.callback_imports[event.callback_idx];
            require(callback.role == CallbackRole::EventVoid, "invalid SSR event callback role");
            require(events.emplace(event.event_id, &callback).second, "duplicate SSR event ID");
        }
        auto& html = builder.html;
        std::set<std::string_view> names;
        for (const auto& [id, callback] : events) {
            const auto metadata = descriptors.extract(id);
            if (metadata.empty())
                throw std::runtime_error("missing SSR DOM event name for event " + number(id));
            const auto* descriptor = metadata.mapped();
            const auto name = descriptor->event_name;
            const auto is_letter = [](char ch) { return ch >= 'a' && ch <= 'z'; };
            if (name.empty() || !is_letter(name.front()) ||
                !std::ranges::all_of(name, [&](char ch) {
                    return is_letter(ch) || (ch >= '0' && ch <= '9') || ch == '-';
                }))
                throw std::runtime_error("invalid SSR DOM event name for event " + number(id));
            require(names.insert(name).second, "duplicate SSR DOM event name");
            html += " data-keel-on-";
            html += name;
            html += "=\"" + number(descriptor->chunk) + ':' + number(callback->callback_id) + ':';
            if (!descriptor->capture.empty())
                emit_value(builder, HoleContext::Capture, descriptor->capture);
            html += '"';
        }
        require(descriptors.empty(), "SSR event metadata refers to an unknown event");
    }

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
            const auto seed = number(variant) + ":" + rule.second;
            css_class = "k_" + common::sha256_hex(seed).substr(0, 8);
            for (uint64_t salt = 1; !css_hashes_.insert(css_class).second; ++salt)
                css_class = "k_" + common::sha256_hex(seed + ":" + number(salt)).substr(0, 8);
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
                      const PropertySet& properties, bool has_direction, bool has_border_width) {
        std::string classes;
        const auto primitive = node.primitive;
        if (primitive == PrimitiveKind::View || has_direction)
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
        if (has_border_width) add_class(classes, "border-style:solid");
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

    void compile_node(TemplateBuild& build, uint32_t index, uint32_t depth) {
        require(build.base_depth + depth <= kMaxViewDepth, "SSR node depth exceeded");
        build.longest = std::max(build.longest, depth);
        ++build.visited;
        auto& builder = build.builder;
        const auto& node = build.view.nodes[index];
        const auto slot = slot_key({build.view.template_id, node.structural_slot_id});
        PropertySet properties;
        if (node.style_idx != kNoIndex) merge_props(properties, style(node.style_idx).props);
        merge_props(properties, node.props);
        for (const auto& bag : node.platform_bags)
            if (bag.platform_mask & PLATFORM_WEB) merge_props(properties, bag.props);

        const Expression* text_binding = nullptr;
        std::map<PropertyId, const Expression*> reactive_attributes;
        std::map<PropertyId, const Expression*> reactive_styles;
        std::map<PropertyId, Literal> folded_styles;
        for (const auto& binding : node.rx_bindings) {
            const auto id = binding.property_id;
            require(property_schema(id), "unknown SSR reactive property");
            if (id == PropertyId::Text) {
                require(!text_binding, "duplicate SSR reactive text binding");
                text_binding = &binding.expression;
            } else if (id == PropertyId::Src || id == PropertyId::Placeholder) {
                require(reactive_attributes.emplace(id, &binding.expression).second,
                        "duplicate SSR reactive attribute binding");
            } else if (!css_property(id).name.empty()) {
                require(reactive_styles.emplace(id, &binding.expression).second,
                        "duplicate SSR reactive CSS binding");
                if (is_constant(binding.expression)) {
                    auto folded = fold_expression(compile_expression(unit_, options_.host_registry,
                                                                      binding.expression));
                    properties[id] = &folded_styles.emplace(id, std::move(folded)).first->second;
                }
            }
        }
        for (const auto& folded : folded_styles) reactive_styles.erase(folded.first);

        const auto explicit_attrs = attributes_.extract(slot);
        std::map<SsrWebAttribute, const Expression*> attrs;
        if (!explicit_attrs.empty()) {
            for (const auto* binding : explicit_attrs.mapped()) {
                require(attrs.emplace(binding->attribute, &binding->expression).second,
                        "duplicate SSR web attribute");
            }
        }

        const auto primitive = static_cast<size_t>(node.primitive);
        constexpr std::array tags{"div"sv, "span"sv, "img"sv, "div"sv, "div"sv,
                                  "input"sv, "canvas"sv, "div"sv};
        require(primitive < tags.size(), "unknown SSR primitive");
        const bool link = attrs.contains(SsrWebAttribute::Href);
        require(!link || node.primitive == PrimitiveKind::View || node.primitive == PrimitiveKind::Text,
                "SSR href requires a view or text node");
        require(!attrs.contains(SsrWebAttribute::Rel) || link, "SSR rel requires href");
        require(!attrs.contains(SsrWebAttribute::Src) || node.primitive == PrimitiveKind::Image,
                "SSR src requires an image node");
        const auto tag = link ? "a"sv : tags[primitive];
        const bool void_element = tag == "img" || tag == "input";
        require(!void_element || node.children.empty(), "SSR void element has children");

        const bool dynamic_text = text_binding && !is_constant(*text_binding);
        const auto event_metadata = events_.find(slot);
        const bool dynamic_capture = event_metadata != events_.end() &&
            std::ranges::any_of(event_metadata->second, [](const auto* event) {
                return !is_constant(event->capture);
            });
        const bool anchor_node = (void_element && dynamic_text) || dynamic_capture || !reactive_styles.empty() ||
            std::ranges::any_of(reactive_attributes, [](const auto& entry) { return !is_constant(*entry.second); }) ||
            std::ranges::any_of(attrs, [](const auto& entry) { return !is_constant(*entry.second); });
        auto& html = builder.html;
        if (anchor_node) html += anchor(node.structural_slot_id);
        html += '<';
        html += tag;
        emit_classes(html, node, slot, properties,
                     properties.contains(PropertyId::Direction) || reactive_styles.contains(PropertyId::Direction),
                     properties.contains(PropertyId::BorderWidth) || reactive_styles.contains(PropertyId::BorderWidth));
        if (anchor_node || dynamic_text || !node.event_bindings.empty())
            html += " data-keel-node=\"" + number(node.structural_slot_id) + '"';
        emit_events(builder, node, slot);
        for (const auto& [attribute, expression] : attrs) {
            html += ' ';
            html += attribute_name(attribute);
            html += "=\"";
            emit_value(builder, attribute_context(attribute), *expression);
            html += '"';
        }
        auto emit_property_attribute = [&](PropertyId id, std::string_view name, HoleContext context) {
            const auto binding = reactive_attributes.find(id);
            const auto property = properties.find(id);
            if (binding == reactive_attributes.end() && property == properties.end()) return;
            html += ' ';
            html += name;
            html += "=\"";
            if (binding != reactive_attributes.end()) {
                emit_value(builder, context, *binding->second);
            } else {
                const auto& literal = *property->second;
                require(literal.codec_id == CodecId::GermanString24 && detail::valid_utf8(literal.text),
                        "invalid SSR attribute literal");
                write_html_string(context, literal.text, append_to(html));
            }
            html += '"';
        };
        if (node.primitive == PrimitiveKind::Image && !attrs.contains(SsrWebAttribute::Src))
            emit_property_attribute(PropertyId::Src, "src", HoleContext::Url);
        if (node.primitive == PrimitiveKind::Input)
            emit_property_attribute(PropertyId::Placeholder, "placeholder", HoleContext::Attribute);
        if (!reactive_styles.empty()) {
            html += " style=\"";
            for (const auto& [id, expression] : reactive_styles) {
                auto compiled = compile_expression(unit_, options_.host_registry, *expression);
                require(compiled.result == property_schema(id)->codec_id, "invalid SSR reactive CSS type");
                builder.emit({HtmlInstruction::CSS_VALUE, {}, add_expression(std::move(compiled)),
                              HoleContext::Attribute, id});
            }
            html += '"';
        }
        if (!void_element) html += '>';
        const auto text = properties.find(PropertyId::Text);
        if (text_binding || text != properties.end()) {
            const bool anchor_text = dynamic_text && !void_element;
            const auto context = void_element ? HoleContext::Attribute : HoleContext::Text;
            if (void_element) html += tag == "img" ? " alt=\"" : " value=\"";
            if (anchor_text) html += anchor(node.structural_slot_id);
            if (text_binding) {
                emit_value(builder, context, *text_binding);
            } else {
                const auto& literal = *text->second;
                require(literal.codec_id == CodecId::GermanString24 && detail::valid_utf8(literal.text),
                        "invalid SSR text literal");
                write_html_string(context, literal.text, append_to(html));
            }
            if (anchor_text) html += anchor(node.structural_slot_id, true);
            if (void_element) html += '"';
        }
        if (void_element) html += '>';
        for (const auto& child : node.children) {
            if (child.kind == ChildKind::Node)
                compile_node(build, child.index, depth + 1);
            else
                compile_child(build, child, depth);
        }
        if (!void_element) {
            html += "</";
            html += tag;
            html += '>';
        }
        if (anchor_node) html += anchor(node.structural_slot_id, true);
    }

    void compile_child(TemplateBuild& build, const ChildBinding& child, uint32_t depth) {
        auto target = [&](uint32_t id) {
            const auto found = template_indices_.find(id);
            require(found != template_indices_.end(), "unknown SSR child template");
            const auto index = found->second;
            compile_template(index, build.base_depth + depth);
            build.longest = std::max(build.longest, depth + depths_[index]);
            return index;
        };

        const SsrSlot slot{build.view.template_id, child.structural_slot_id};
        detail::HtmlChild compiled{child.kind, slot, child.index};
        switch (child.kind) {
            case ChildKind::View:
                require(child.index < unit_.child_imports.size() && child.expression.empty(),
                        "invalid SSR child view import");
                require(build.base_depth + depth < kMaxViewDepth, "SSR child view depth exceeded");
                build.longest = std::max(build.longest, depth + 1);
                break;
            case ChildKind::When: case ChildKind::Each: {
                const bool each = child.kind == ChildKind::Each;
                auto expression = compile_expression(unit_, options_.host_registry, child.expression);
                require(expression.result == (each ? CodecId::U32 : CodecId::Bool),
                        "invalid SSR structural expression type");
                compiled.expression = add_expression(std::move(expression));
                compiled.target = target(child.index);
                if (each) {
                    if (const auto key = keys_.extract(slot_key(slot)); !key.empty()) {
                        auto key_expression = compile_expression(unit_, options_.host_registry,
                                                                 key.mapped()->expression);
                        const auto codec = key_expression.result;
                        require(codec == CodecId::GermanString24 || (codec >= CodecId::I32 && codec <= CodecId::U64),
                                "SSR each keys require strings or integers");
                        compiled.key = add_expression(std::move(key_expression));
                    }
                } else if (child.else_template != kNoIndex) {
                    compiled.alternate = target(child.else_template);
                }
                break;
            }
            default:
                throw std::runtime_error("unknown SSR child kind");
        }
        require(program_->children.size() < kNoIndex, "too many SSR child operations");
        const auto index = static_cast<uint32_t>(program_->children.size());
        program_->children.push_back(compiled);
        build.builder.html += anchor(child.structural_slot_id);
        build.builder.emit({HtmlInstruction::CHILD, {}, index});
        build.builder.html += anchor(child.structural_slot_id, true);
    }

    void compile_template(uint32_t index, uint32_t base_depth) {
        require(!active_[index], "cyclic SSR template graph");
        require(base_depth < kMaxViewDepth, "SSR template depth exceeded");
        if (depths_[index]) {
            require(base_depth + depths_[index] <= kMaxViewDepth, "SSR template depth exceeded");
            return;
        }
        active_[index] = true;
        const auto& view = unit_.templates[index];
        std::vector<bool> has_parent(view.nodes.size());
        for (const auto& node : view.nodes) {
            for (const auto& child : node.children) {
                if (child.kind != ChildKind::Node) continue;
                require(child.index < view.nodes.size() && !has_parent[child.index],
                        "invalid SSR child node");
                has_parent[child.index] = true;
            }
        }
        TemplateBuild build{view, HtmlBuilder(program_->templates[index]), base_depth};
        for (size_t i = 0; i < view.nodes.size(); ++i)
            if (!has_parent[i]) compile_node(build, static_cast<uint32_t>(i), 1);
        require(build.visited == view.nodes.size(), "cyclic SSR node tree");
        build.builder.flush();
        active_[index] = false;
        depths_[index] = build.longest;
    }
};

template<class T>
T load(const std::byte* data) noexcept {
    T value;
    std::memcpy(&value, data, sizeof(value));
    return value;
}

bool read_field(const FieldImport& field, const SsrDataSource& data, const SsrRowScope* row,
                SsrValue& result) noexcept {
    std::span<const std::byte> bytes;
    if (data.read_field) {
        bytes = data.read_field(data.context, field, row);
        if (bytes.size() < field.width) return false;
    } else {
        if (field.offset > data.state.size() || field.width > data.state.size() - field.offset) return false;
        bytes = data.state.subspan(field.offset, field.width);
    }
    const auto* ptr = bytes.data();
    result = {field.codec_id, 0, {}};
    switch (field.width) {
        case 1: result.bits = load<uint8_t>(ptr) != 0; return true;
        case 4: result.bits = load<uint32_t>(ptr); return true;
        case 8: result.bits = load<uint64_t>(ptr); return true;
        case 24: {
            static_assert(sizeof(keel_str_t) == 24);
            const auto meta = load<uint8_t>(ptr + offsetof(keel_str_t, u.sso.meta));
            switch (meta & KEEL_STR_TAG_MASK) {
                case KEEL_STR_TAG_SSO:
                    if (meta > KEEL_STR_INLINE_CAP) return false;
                    result.text = {reinterpret_cast<const char*>(ptr), meta};
                    return true;
                case KEEL_STR_TAG_STATIC: case KEEL_STR_TAG_ISLAND: {
                    const auto len = load<uint32_t>(ptr + offsetof(keel_str_t, u.view.len));
                    const auto* text = load<const char*>(ptr + offsetof(keel_str_t, u.view.ptr));
                    if (len && !text) return false;
                    if (len) result.text = {text, len};
                    return true;
                }
                default: return false;
            }
        }
        default: return false;
    }
}

template<class T>
bool binary_numeric(ExprOp op, uint64_t& lhs_bits, uint64_t rhs_bits) noexcept {
    using Bits = std::conditional_t<sizeof(T) == 4, uint32_t, uint64_t>;
    const T lhs = std::bit_cast<T>(static_cast<Bits>(lhs_bits));
    const T rhs = std::bit_cast<T>(static_cast<Bits>(rhs_bits));
    using enum ExprOp;
    switch (op) {
        case Equal: lhs_bits = lhs == rhs; return true;
        case Less: lhs_bits = lhs < rhs; return true;
        default: break;
    }
    T result;
    if constexpr (std::is_integral_v<T>) {
        constexpr T min = std::numeric_limits<T>::min();
        constexpr T max = std::numeric_limits<T>::max();
        switch (op) {
            case Add:
                if constexpr (std::is_signed_v<T>) {
                    if (rhs > 0 ? lhs > max - rhs : lhs < min - rhs) return false;
                } else if (lhs > max - rhs) return false;
                result = lhs + rhs;
                break;
            case Subtract:
                if constexpr (std::is_signed_v<T>) {
                    if (rhs > 0 ? lhs < min + rhs : lhs > max + rhs) return false;
                } else if (lhs < rhs) return false;
                result = lhs - rhs;
                break;
            case Multiply:
                if constexpr (std::is_signed_v<T>) {
                    if (lhs > 0 ? (rhs > max / lhs || rhs < min / lhs) :
                        lhs < 0 && (rhs > 0 ? lhs < min / rhs : rhs < max / lhs))
                        return false;
                } else if (rhs && lhs > max / rhs) return false;
                result = lhs * rhs;
                break;
            case Divide:
                if (rhs == 0) return false;
                if constexpr (std::is_signed_v<T>)
                    if (lhs == std::numeric_limits<T>::min() && rhs == -1) return false;
                result = lhs / rhs;
                break;
            default: return false;
        }
    } else {
        switch (op) {
            case Add: result = lhs + rhs; break;
            case Subtract: result = lhs - rhs; break;
            case Multiply: result = lhs * rhs; break;
            case Divide: result = lhs / rhs; break;
            default: return false;
        }
    }
    lhs_bits = std::bit_cast<Bits>(result);
    return true;
}

bool binary_value(ExprOp op, CodecId codec, SsrValue& lhs, SsrValue rhs) noexcept {
    using enum CodecId;
    bool ok = true;
    switch (codec) {
        case I32: ok = binary_numeric<int32_t>(op, lhs.bits, rhs.bits); break;
        case I64: ok = binary_numeric<int64_t>(op, lhs.bits, rhs.bits); break;
        case U32: case EnumTag32: ok = binary_numeric<uint32_t>(op, lhs.bits, rhs.bits); break;
        case U64: ok = binary_numeric<uint64_t>(op, lhs.bits, rhs.bits); break;
        case F32: ok = binary_numeric<float>(op, lhs.bits, rhs.bits); break;
        case F64: ok = binary_numeric<double>(op, lhs.bits, rhs.bits); break;
        case Bool: lhs.bits = (lhs.bits != 0) == (rhs.bits != 0); break;
        case GermanString24: lhs.bits = lhs.text == rhs.text; break;
        case SignalHandle8: return false;
    }
    if (op == ExprOp::Equal || op == ExprOp::Less) lhs = {Bool, lhs.bits, {}};
    return ok;
}

class HtmlRenderer {
public:
    HtmlRenderer(const HtmlProgram& program, const SsrDataSource& data, SsrBuffer& out,
                 std::span<char> scratch) noexcept
        : program_(program), data_(data), out_(out), scratch_(scratch) {}

    SsrRenderResult render() noexcept {
        if (render_template(0, nullptr)) return SsrRenderResult::Ok;
        return result_;
    }

    SsrRenderResult evaluate_constant(const detail::HtmlExpression& expression, SsrValue& value) noexcept {
        return evaluate(expression, nullptr, value) ? SsrRenderResult::Ok : result_;
    }

private:
    const HtmlProgram& program_;
    const SsrDataSource& data_;
    SsrBuffer& out_;
    std::span<char> scratch_;
    size_t used_ = 0;
    SsrRenderResult result_ = SsrRenderResult::InvalidData;

    struct KeyEntry {
        uint64_t hash;
        size_t offset;
        size_t length;
    };

    bool write(std::string_view bytes) noexcept {
        if (out_.write(bytes)) return true;
        result_ = SsrRenderResult::OutputRejected;
        return false;
    }

    char* allocate(size_t size) noexcept {
        if (size > scratch_.size() - used_) {
            result_ = SsrRenderResult::ScratchExhausted;
            return nullptr;
        }
        auto* result = scratch_.data() + used_;
        used_ += size;
        return result;
    }

    template<class Entry>
    std::span<char> key_table(uint32_t count) noexcept {
        const size_t space = scratch_.size() - used_;
        if (count > space / sizeof(Entry) / 2) {
            result_ = SsrRenderResult::ScratchExhausted;
            return {};
        }
        const size_t entries = std::bit_ceil(size_t{count} * 2);
        if (entries > space / sizeof(Entry)) {
            result_ = SsrRenderResult::ScratchExhausted;
            return {};
        }
        const size_t size = entries * sizeof(Entry);
        auto* table = allocate(size);
        std::memset(table, 0, size);
        return {table, size};
    }

    static bool remember_integer_key(std::span<char> table, uint64_t key, bool& seen_zero,
                                     unsigned bucket_shift) noexcept {
        if (key == 0) return !std::exchange(seen_zero, true);
        const auto mask = table.size() / sizeof(key) - 1;
        // Fibonacci hashing uses the high product bits so keys with the same
        // low bits still spread across the table.
        auto index = static_cast<size_t>((key * UINT64_C(11400714819323198485)) >> bucket_shift);
        for (;;) {
            auto* cell = table.data() + index * sizeof(key);
            const auto entry = load<uint64_t>(reinterpret_cast<const std::byte*>(cell));
            if (entry == key) return false;
            if (!entry) {
                std::memcpy(cell, &key, sizeof(key));
                return true;
            }
            index = (index + 1) & mask;
        }
    }

    bool remember_key(std::span<char> table, std::string_view key, SsrRowScope& row) noexcept {
        uint64_t hash = UINT64_C(14695981039346656037);
        for (const unsigned char ch : key) hash = (hash ^ ch) * UINT64_C(1099511628211);
        if (hash == 0) hash = 1;
        const auto mask = table.size() / sizeof(KeyEntry) - 1;
        auto index = static_cast<size_t>(hash) & mask;
        char* cell = nullptr;
        for (;;) {
            cell = table.data() + index * sizeof(KeyEntry);
            const auto entry = load<KeyEntry>(reinterpret_cast<const std::byte*>(cell));
            if (entry.hash == 0) break;
            if (entry.hash == hash &&
                std::string_view(scratch_.data() + entry.offset, entry.length) == key) return false;
            index = (index + 1) & mask;
        }
        const KeyEntry entry{hash, used_, key.size()};
        auto* saved = allocate(key.size());
        if (!saved) return false;
        if (!key.empty()) std::memmove(saved, key.data(), key.size());
        row.key = std::string_view(saved, key.size());
        std::memcpy(cell, &entry, sizeof(entry));
        return true;
    }

    bool join(std::string_view left, std::string_view right, SsrValue& result) noexcept {
        if (left.empty() || right.empty()) {
            result = {CodecId::GermanString24, 0, left.empty() ? right : left};
            return true;
        }
        if (right.size() > std::numeric_limits<size_t>::max() - left.size()) return false;
        const auto size = left.size() + right.size();
        auto* bytes = allocate(size);
        if (!bytes) return false;
        std::memcpy(bytes, left.data(), left.size());
        std::memcpy(bytes + left.size(), right.data(), right.size());
        result = {CodecId::GermanString24, 0, {bytes, size}};
        return true;
    }

    bool evaluate_leaf(const detail::ExpressionOp& op, const SsrRowScope* row,
                       SsrValue& result) const noexcept {
        switch (op.op) {
            case ExprOp::Literal: result = {op.codec, op.bits, op.text}; return true;
            case ExprOp::ReadField: return read_field(program_.fields[op.index], data_, row, result);
            case ExprOp::ReadSignal: {
                SsrValue handle;
                return data_.read_signal && read_field(program_.fields[op.index], data_, row, handle) &&
                       data_.read_signal(data_.context, handle.bits, row, result) && result.codec == op.codec;
            }
            default: return false;
        }
    }

    bool evaluate(const detail::HtmlExpression& expression, const SsrRowScope* row,
                  SsrValue& result) noexcept {
        if (expression.code.size() == 1 && expression.code.front().op != ExprOp::DispatchThunk)
            return evaluate_leaf(expression.code.front(), row, result);
        return evaluate_program(expression, row, result);
    }

    KEEL_HTML_NOINLINE bool evaluate_program(const detail::HtmlExpression& expression,
                                             const SsrRowScope* row, SsrValue& result) noexcept {
        std::array<SsrValue, kMaxViewDepth> stack;
        size_t size = 0;
        using enum ExprOp;
        for (const auto& op : expression.code) {
            switch (op.op) {
                case Literal: case ReadField: case ReadSignal:
                    if (!evaluate_leaf(op, row, stack[size++])) return false;
                    break;
                case DispatchThunk: {
                    if (!data_.dispatch_thunk) return false;
                    SsrValue value;
                    size -= op.arity;
                    if (!data_.dispatch_thunk(data_.context, program_.callbacks[op.index], row,
                                              {stack.data() + size, op.arity}, value) || value.codec != op.codec)
                        return false;
                    stack[size++] = value;
                    break;
                }
                case Add: case Subtract: case Multiply: case Divide: case Equal: case Less:
                    --size;
                    if (!binary_value(op.op, op.codec, stack[size - 1], stack[size])) {
                        result_ = SsrRenderResult::ArithmeticError;
                        return false;
                    }
                    break;
                case Not:
                    stack[size - 1].bits = !stack[size - 1].bits;
                    break;
                case And: case Or: {
                    const bool rhs = stack[--size].bits != 0;
                    auto& lhs = stack[size - 1].bits;
                    lhs = op.op == And ? lhs && rhs : lhs || rhs;
                    break;
                }
                case ToString: {
                    auto& value = stack[size - 1];
                    if (value.codec == CodecId::GermanString24) break;
                    char buffer[64];
                    const auto text = format_scalar(buffer, value);
                    auto* bytes = allocate(text.size());
                    if (!bytes) return false;
                    std::memcpy(bytes, text.data(), text.size());
                    value = {CodecId::GermanString24, 0, {bytes, text.size()}};
                    break;
                }
                case Concat: {
                    const auto right = stack[--size].text;
                    auto& left = stack[size - 1];
                    if (!join(left.text, right, left)) return false;
                    break;
                }
            }
        }
        result = stack[0];
        return true;
    }

    KEEL_HTML_NOINLINE bool render_css(const HtmlInstruction& instruction, SsrValue value) noexcept {
        const auto css = css_property(instruction.property);
        bool began = false;
        const bool valid_or_written = write_css_value(css, value.bits, value.text, [&](std::string_view part) {
            if (!began) {
                began = true;
                if (!write(css.name) || !write(":")) return false;
            }
            return write(part);
        });
        // Unrepresentable CSS values leave the base atomic declaration active.
        return !began || (valid_or_written && write(";"));
    }

    static constexpr auto row_prefix = "<!--keel-row:"sv;
    static constexpr auto row_suffix = "-->"sv;
    static constexpr size_t short_key_limit = 32;

    KEEL_HTML_NOINLINE bool write_long_row_start(std::string_view key) noexcept {
        auto sink = [this](std::string_view bytes) { return write(bytes); };
        return write(row_prefix) && encode_bytes<false>(key, sink) && write(row_suffix);
    }

    template<bool StringKeys>
    bool write_row_start(std::string_view key, char* buffer) noexcept {
        if constexpr (StringKeys)
            if (key.size() > short_key_limit) return write_long_row_start(key);
        static constexpr auto pairs = [] {
            constexpr auto hex = "0123456789abcdef"sv;
            std::array<std::array<char, 2>, 256> result{};
            for (size_t i = 0; i < result.size(); ++i) result[i] = {hex[i >> 4], hex[i & 15]};
            return result;
        }();
        char* next = buffer + row_prefix.size();
        for (const unsigned char ch : key) {
            std::memcpy(next, pairs[ch].data(), 2);
            next += 2;
        }
        std::memcpy(next, row_suffix.data(), row_suffix.size());
        return write({buffer, static_cast<size_t>(next - buffer) + row_suffix.size()});
    }

    template<bool StringKeys>
    bool render_keyed_each(const detail::HtmlChild& child, const detail::HtmlExpression& expression,
                           uint32_t count, SsrRowScope& row) noexcept {
        using Key = std::conditional_t<StringKeys, KeyEntry, uint64_t>;
        auto keys = key_table<Key>(count);
        if (keys.empty()) return false;
        bool seen_zero = false;
        const auto bucket_shift = 64u - std::countr_zero(keys.size() / sizeof(Key));
        const auto format_key = scalar_formatter(expression.result);
        const FieldImport* key_field = nullptr;
        if (expression.code.size() == 1 && expression.code.front().op == ExprOp::ReadField)
            key_field = &program_.fields[expression.code.front().index];
        char row_start[row_prefix.size() + short_key_limit * 2 + row_suffix.size()];
        std::memcpy(row_start, row_prefix.data(), row_prefix.size());
        for (; row.index < count; ++row.index) {
            row.key.reset();
            SsrValue key;
            const auto mark = used_;
            if (key_field ? !read_field(*key_field, data_, &row, key) : !evaluate(expression, &row, key))
                return false;
            used_ = mark;
            char buffer[64];
            if constexpr (StringKeys) {
                if (!remember_key(keys, key.text, row)) return false;
            } else {
                if (key.codec == CodecId::I32 || key.codec == CodecId::U32)
                    key.bits = static_cast<uint32_t>(key.bits);
                if (!remember_integer_key(keys, key.bits, seen_zero, bucket_shift)) return false;
                row.key = format_key(buffer, key.bits);
            }
            if (!write_row_start<StringKeys>(*row.key, row_start) ||
                !render_template(child.target, &row) || !write("<!--/keel-row-->")) return false;
        }
        return true;
    }

    bool render_each(const detail::HtmlChild& child, uint32_t count, const SsrRowScope* parent) noexcept {
        if (!count) return true;
        SsrRowScope row{parent, child.slot, 0, std::nullopt};
        if (child.key != kNoIndex) {
            const auto& expression = program_.expressions[child.key];
            if (expression.result == CodecId::GermanString24)
                return render_keyed_each<true>(child, expression, count, row);
            return render_keyed_each<false>(child, expression, count, row);
        }
        if (program_.templates[child.target].empty()) return true;
        for (; row.index < count; ++row.index)
            if (!render_template(child.target, &row)) return false;
        return true;
    }

    KEEL_HTML_NOINLINE bool render_child(const detail::HtmlChild& child, const SsrRowScope* row) noexcept {
        if (child.kind == ChildKind::View) {
            if (!data_.render_child) return false;
            const auto result = data_.render_child(data_.context, program_.child_imports[child.target], row, out_);
            if (result == SsrRenderResult::Ok) return true;
            result_ = result;
            return false;
        }

        const auto mark = used_;
        SsrValue value;
        if (!evaluate(program_.expressions[child.expression], row, value)) return false;
        used_ = mark;
        if (child.kind == ChildKind::Each)
            return render_each(child, static_cast<uint32_t>(value.bits), row);
        const auto selected = value.bits ? child.target : child.alternate;
        return selected == kNoIndex || render_template(selected, row);
    }

    bool render_template(uint32_t index, const SsrRowScope* row) noexcept {
        for (const auto& instruction : program_.templates[index]) {
            if (instruction.kind == HtmlInstruction::STATIC_HTML_CHUNK) {
                if (!write(instruction.html)) return false;
                continue;
            }
            const auto mark = used_;
            if (instruction.kind == HtmlInstruction::CHILD) {
                if (!render_child(program_.children[instruction.operand], row)) return false;
            } else {
                SsrValue value;
                const auto& expression = program_.expressions[instruction.operand];
                if (!evaluate(expression, row, value)) return false;
                if (expression.unescaped) {
                    char buffer[64];
                    if (!write(expression.unescaped(buffer, value.bits))) return false;
                } else if (instruction.kind == HtmlInstruction::CSS_VALUE) {
                    if (!render_css(instruction, value)) return false;
                } else {
                    auto sink = [this](std::string_view bytes) { return write(bytes); };
                    if (!write_html_value(instruction.context, value, sink)) return false;
                }
            }
            used_ = mark;
        }
        return true;
    }
};

Literal fold_expression(const detail::HtmlExpression& expression) {
    if (expression.code.size() == 1) {
        const auto& literal = expression.code.front();
        return {literal.codec, literal.bits, literal.text};
    }
    const HtmlProgram program;
    const SsrDataSource source;
    SsrBuffer unused(std::span<char>{});
    char local_scratch[256];
    std::span<char> scratch(local_scratch);
    std::vector<char> overflow;
    for (;;) {
        SsrValue value;
        const auto result = HtmlRenderer(program, source, unused, scratch).evaluate_constant(expression, value);
        if (result == SsrRenderResult::Ok) return {value.codec, value.bits, std::string(value.text)};
        require(result != SsrRenderResult::ArithmeticError, "constant SSR arithmetic error");
        require(result == SsrRenderResult::ScratchExhausted, "invalid constant SSR expression");
        require(scratch.size() <= overflow.max_size() / 2, "SSR constant scratch allocation failed");
        overflow.resize(scratch.size() * 2);
        scratch = overflow;
    }
}

#undef KEEL_HTML_NOINLINE

} // namespace

bool SsrBuffer::write(std::string_view bytes) noexcept {
    if (bytes.empty()) return true;
    if (callback_) {
        if (bytes.size() > std::numeric_limits<size_t>::max() - size_ || !callback_(context_, bytes))
            return false;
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
    size_t count = 0;
    for (const auto& code : program_->templates)
        count += std::ranges::count(code, HtmlInstruction::STATIC_HTML_CHUNK, &HtmlInstruction::kind);
    return count;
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
    SsgAssets assets{{}, program.css, program.css_filename};
    if (entry.empty()) return assets;
    if (entry.size() == 1 && entry.front().kind == HtmlInstruction::STATIC_HTML_CHUNK) {
        assets.html = entry.front().html;
        return assets;
    }
    SsrBuffer out([](void* context, std::string_view bytes) noexcept {
        try {
            *static_cast<std::string*>(context) += bytes;
            return true;
        } catch (...) {
            return false;
        }
    }, &assets.html);
    SsrDataSource source;
    std::vector<char> scratch;
    for (;;) {
        switch (render_ssr_stream(view, source, out)) {
            case SsrRenderResult::Ok: return assets;
            case SsrRenderResult::InvalidData: throw std::runtime_error("invalid SSG expression");
            case SsrRenderResult::ArithmeticError: throw std::runtime_error("SSG arithmetic error");
            case SsrRenderResult::OutputRejected: throw std::runtime_error("SSG output allocation failed");
            case SsrRenderResult::ScratchExhausted:
                require(scratch.size() <= scratch.max_size() / 2, "SSG scratch allocation failed");
                scratch.resize(scratch.empty() ? 8192 : scratch.size() * 2);
                source.scratch = scratch;
                assets.html.clear();
                out.reset();
                break;
        }
    }
}

SsrRenderResult render_ssr_stream(const SsrCompiledView& view, const SsrDataSource& data,
                                  SsrBuffer& out) noexcept {
    char local_scratch[4096];
    auto scratch = data.scratch.empty() ? std::span<char>(local_scratch) : data.scratch;
    return HtmlRenderer(*view.program_, data, out, scratch).render();
}

} // namespace keel::view_backend
