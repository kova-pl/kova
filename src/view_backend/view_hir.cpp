#include "keel/view_backend/view_hir.hpp"

#include "keel/common/sha256.hpp"
#include "keel/sema/json.hpp"
#include "utf8.hpp"

#include <array>
#include <type_traits>

namespace keel::view_backend {
namespace {

using enum PropertyId;
using enum DirtyTier;
using enum CodecId;

constexpr std::array kProperties{
    PropertySchema{Transform, "transform", DIRTY_COMPOSITE, GermanString24},
    PropertySchema{Opacity, "opacity", DIRTY_COMPOSITE, F32},
    PropertySchema{ScrollX, "scroll_x", DIRTY_COMPOSITE, F32},
    PropertySchema{ScrollY, "scroll_y", DIRTY_COMPOSITE, F32},
    PropertySchema{Bg, "bg", DIRTY_PAINT, U32},
    PropertySchema{Color, "color", DIRTY_PAINT, U32},
    PropertySchema{BorderColor, "border_color", DIRTY_PAINT, U32},
    PropertySchema{Shadow, "shadow", DIRTY_PAINT, EnumTag32},
    PropertySchema{Radius, "radius", DIRTY_PAINT, F32},
    PropertySchema{Text, "text", DIRTY_LAYOUT, GermanString24},
    PropertySchema{Width, "width", DIRTY_LAYOUT, F32},
    PropertySchema{Height, "height", DIRTY_LAYOUT, F32},
    PropertySchema{MinWidth, "min_width", DIRTY_LAYOUT, F32},
    PropertySchema{MinHeight, "min_height", DIRTY_LAYOUT, F32},
    PropertySchema{MaxWidth, "max_width", DIRTY_LAYOUT, F32},
    PropertySchema{MaxHeight, "max_height", DIRTY_LAYOUT, F32},
    PropertySchema{Padding, "padding", DIRTY_LAYOUT, F32},
    PropertySchema{Margin, "margin", DIRTY_LAYOUT, F32},
    PropertySchema{Gap, "gap", DIRTY_LAYOUT, F32},
    PropertySchema{Flex, "flex", DIRTY_LAYOUT, F32},
    PropertySchema{Direction, "direction", DIRTY_LAYOUT, EnumTag32},
    PropertySchema{Align, "align", DIRTY_LAYOUT, EnumTag32},
    PropertySchema{Justify, "justify", DIRTY_LAYOUT, EnumTag32},
    PropertySchema{Font, "font", DIRTY_LAYOUT, EnumTag32},
    PropertySchema{FontSize, "font_size", DIRTY_LAYOUT, F32},
    PropertySchema{BorderWidth, "border_width", DIRTY_LAYOUT, F32},
    PropertySchema{WhenBranch, "when_branch", DIRTY_TREE, Bool},
    PropertySchema{Items, "items", DIRTY_TREE, U32},
    PropertySchema{DynamicChildren, "dynamic_children", DIRTY_TREE, U32},
    PropertySchema{WindowDrag, "window_drag", DIRTY_LAYOUT, Bool},
    PropertySchema{Backdrop, "backdrop", DIRTY_PAINT, EnumTag32},
};

static_assert([] {
    for (size_t i = 0; i < kProperties.size(); ++i) {
        if (static_cast<size_t>(kProperties[i].property_id) != i) return false;
    }
    return true;
}());

using sema::Json;

// One declaration of each JSON object drives both reading and writing.
#define MEMBER(name) field(#name, value.name)
#define OBJECT(Type, ...) \
    void members(auto& value, auto field, std::type_identity<Type>) { __VA_ARGS__ }

OBJECT(FieldImport,
    MEMBER(owner_type_id); MEMBER(field_id); MEMBER(codec_id);
    MEMBER(align); MEMBER(offset); MEMBER(width);)
OBJECT(CallbackImport,
    MEMBER(callback_id); MEMBER(signature_id); MEMBER(role);
    MEMBER(package_callable); MEMBER(name);)
OBJECT(ChildViewImport,
    MEMBER(child_view_id); MEMBER(bmeta_contract_hash); MEMBER(name);)
OBJECT(Literal, MEMBER(codec_id); MEMBER(bits); MEMBER(text);)
OBJECT(PropertyWrite, MEMBER(property_id); MEMBER(dirty_tier); MEMBER(value);)
OBJECT(StyleConstant, MEMBER(props);)
OBJECT(ExprInstruction, MEMBER(op); MEMBER(value); MEMBER(import_idx);)
OBJECT(ReactiveBinding, MEMBER(property_id); MEMBER(dirty_tier); MEMBER(expression);)
OBJECT(EventBinding, MEMBER(event_id); MEMBER(callback_idx);)
OBJECT(PlatformBag, MEMBER(platform_mask); MEMBER(props);)
OBJECT(ChildBinding,
    MEMBER(kind); MEMBER(index); MEMBER(else_template); MEMBER(structural_slot_id);
    MEMBER(expression);)
OBJECT(SourceSpan,
    MEMBER(file); MEMBER(line); MEMBER(col); MEMBER(end_line); MEMBER(end_col);)
OBJECT(AgentBinding, MEMBER(kind); MEMBER(text); MEMBER(field_idx);)
OBJECT(AgentNumericRange, MEMBER(min_bits); MEMBER(max_bits); MEMBER(step_bits);)
OBJECT(AgentValueDomain, MEMBER(kind); MEMBER(numeric_range); MEMBER(closed_items);)
OBJECT(AgentPolicyDescriptor, MEMBER(kind); MEMBER(confirm_expr);)
OBJECT(AgentCapabilityDescriptor, MEMBER(name); MEMBER(flags); MEMBER(policy_idx);)
OBJECT(AgentActionDescriptor,
    MEMBER(name); MEMBER(callback_idx); MEMBER(parameters); MEMBER(capability_idx); MEMBER(policy_idx);)
OBJECT(AgentNodeDescriptor,
    MEMBER(template_id); MEMBER(structural_slot_id); MEMBER(component_kind); MEMBER(label_expr);
    MEMBER(section_chain); MEMBER(row_text_slot); MEMBER(value_domain); MEMBER(policy_kind);
    MEMBER(confirm_expr); MEMBER(agent_flags); MEMBER(shown_predicate); MEMBER(actions);
    MEMBER(capabilities); MEMBER(policies); MEMBER(source_span);)
OBJECT(ViewNode,
    MEMBER(structural_slot_id); MEMBER(primitive); MEMBER(dirty_tier);
    MEMBER(boundary_flags); MEMBER(style_idx); MEMBER(props); MEMBER(rx_bindings);
    MEMBER(event_bindings); MEMBER(platform_bags); MEMBER(children); MEMBER(source_span);)
OBJECT(ViewTemplate, MEMBER(template_id); MEMBER(nodes);)
OBJECT(ViewHirUnit,
    MEMBER(schema); MEMBER(view_id); MEMBER(module); MEMBER(fn_name);
    MEMBER(target_abi_id); MEMBER(state_layout_fingerprint); MEMBER(field_imports);
    MEMBER(callback_imports); MEMBER(child_imports); MEMBER(style_constants); MEMBER(templates);
    if constexpr (std::is_const_v<std::remove_reference_t<decltype(value)>>) {
        if (!value.agent_descriptors.empty()) MEMBER(agent_descriptors);
    } else {
        field("agent_descriptors", value.agent_descriptors, true);
    })

#undef OBJECT
#undef MEMBER

void write_string(std::string& out, std::string_view value) {
    if (!detail::valid_utf8(value)) throw std::runtime_error("invalid ViewHIR UTF-8");
    constexpr char hex[] = "0123456789abcdef";
    out += '"';
    for (const unsigned char ch : value) {
        if (ch < 32) {
            out += "\\u00";
            out += hex[ch >> 4];
            out += hex[ch & 15];
        } else {
            if (ch == '"' || ch == '\\') out += '\\';
            out += static_cast<char>(ch);
        }
    }
    out += '"';
}

template<class T>
void write_json(std::string& out, const T& value) {
    if constexpr (std::is_same_v<T, std::string>) {
        write_string(out, value);
    } else if constexpr (std::is_same_v<T, bool>) {
        out += value ? "true" : "false";
    } else if constexpr (std::is_enum_v<T>) {
        write_json(out, static_cast<std::underlying_type_t<T>>(value));
    } else if constexpr (std::is_integral_v<T>) {
        out += std::to_string(value);
    } else if constexpr (requires { value.has_value(); }) {
        if (value) write_json(out, *value);
        else out += "null";
    } else if constexpr (requires { value.begin(); value.end(); }) {
        out += '[';
        bool first = true;
        for (const auto& item : value) {
            if (!first) out += ',';
            first = false;
            write_json(out, item);
        }
        out += ']';
    } else {
        out += '{';
        bool first = true;
        members(value, [&](std::string_view name, const auto& field) {
            if (!first) out += ',';
            first = false;
            write_string(out, name);
            out += ':';
            write_json(out, field);
        }, std::type_identity<T>{});
        out += '}';
    }
}

template<class T>
void read_json(const Json& json, T& value) {
    if constexpr (std::is_same_v<T, std::string> || std::is_same_v<T, bool>) {
        if (const auto* parsed = std::get_if<T>(&json.value)) {
            value = *parsed;
            return;
        }
    } else if constexpr (std::is_enum_v<T>) {
        std::underlying_type_t<T> parsed{};
        read_json(json, parsed);
        value = static_cast<T>(parsed);
        return;
    } else if constexpr (std::is_integral_v<T>) {
        if (const auto parsed = json.number<T>()) {
            value = *parsed;
            return;
        }
    } else if constexpr (requires { value.has_value(); }) {
        if (std::holds_alternative<std::monostate>(json.value)) value.reset();
        else read_json(json, value.emplace());
        return;
    } else if constexpr (requires { value.emplace_back(); }) {
        if (const auto* array = std::get_if<Json::Array>(&json.value)) {
            value.reserve(array->size());
            for (const auto& item : *array) read_json(item, value.emplace_back());
            return;
        }
    } else if (const auto* object = std::get_if<Json::Object>(&json.value)) {
        size_t count = 0;
        members(value, [&](std::string_view name, auto& field, bool optional = false) {
            const auto it = object->find(name);
            if (it == object->end()) {
                if (optional) return;
                throw std::runtime_error("missing ViewHIR field: " + std::string(name));
            }
            read_json(it->second, field);
            ++count;
        }, std::type_identity<T>{});
        if (count != object->size()) throw std::runtime_error("unknown ViewHIR field");
        return;
    }
    throw std::runtime_error("invalid ViewHIR JSON value");
}

} // namespace

std::span<const PropertySchema> property_schemas() noexcept { return kProperties; }

const PropertySchema* property_schema(PropertyId id) noexcept {
    const auto index = static_cast<size_t>(id);
    return index < kProperties.size() ? &kProperties[index] : nullptr;
}

uint32_t codec_width(CodecId codec) noexcept {
    switch (codec) {
        case Bool: return 1;
        case I32: case U32: case F32: case EnumTag32: return 4;
        case I64: case U64: case F64: case SignalHandle8: return 8;
        case GermanString24: return 24;
    }
    return 0;
}

ViewHirUnit parse_view_hir_json(std::string_view json) {
    if (!detail::valid_utf8(json)) throw std::runtime_error("invalid ViewHIR UTF-8");
    for (const unsigned char ch : json) {
        if (ch < 32 && ch != '\r' && ch != '\n' && ch != '\t')
            throw std::runtime_error("invalid ViewHIR JSON control character");
    }
    auto root = sema::JsonReader(json).read();
    if (auto* object = std::get_if<Json::Object>(&root.value)) {
        // The compiler includes a state catalog for the migration host.
        // View compilation only needs its state_layout_fingerprint.
        const auto catalog = object->find("ui_state_schemas");
        if (catalog != object->end()) {
            if (!std::holds_alternative<Json::Array>(catalog->second.value))
                throw std::runtime_error("invalid ViewHIR state catalog");
            object->erase(catalog);
        }
    }
    ViewHirUnit unit;
    read_json(root, unit);
    if (unit.schema != kViewHirSchema) throw std::runtime_error("unsupported ViewHIR schema");
    return unit;
}

std::string serialize_view_hir_json(const ViewHirUnit& unit) {
    if (unit.schema != kViewHirSchema) throw std::runtime_error("unsupported ViewHIR schema");
    std::string json;
    write_json(json, unit);
    return json;
}

std::string compute_view_hir_digest(const ViewHirUnit& unit) {
    return common::sha256_hex(serialize_view_hir_json(unit));
}

} // namespace keel::view_backend
