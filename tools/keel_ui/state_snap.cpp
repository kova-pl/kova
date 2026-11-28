#include "state_snap.hpp"

#include <algorithm>
#include <bit>
#include <cstdlib>

namespace keel::ui_tool {
namespace {

using namespace detail;
using view_backend::CodecId;
using view_backend::SourceSpan;

struct Layout {
    std::string schema;
    uint64_t hash = 0;
    uint32_t width = 0, align = 1;
};

std::string snapshot_bytes(uint64_t bits, uint32_t width) {
    std::string bytes;
    for (uint32_t i = 0; i < width; ++i) {
        comma_append(bytes, std::to_string(bits & 255));
        bits >>= 8;
    }
    return '[' + bytes + ']';
}

std::string snapshot_string(std::string_view text) {
    std::string bytes;
    for (unsigned char byte : text) comma_append(bytes, std::to_string(byte));
    return '[' + bytes + ']';
}

uint32_t enum_width(const Json& enumeration) {
    if (enumeration.at("align").number<uint32_t>()) return 0;
    for (const auto& variant : enumeration.at("variants").items()) {
        if (!variant.at("payload_types").items().empty()) return 0;
    }
    const auto repr = enumeration.at("repr").text("native");
    if (repr == "native") return 36;
    if (repr == "u8") return 1;
    if (repr == "u16") return 2;
    if (repr == "u64") return 0;
    return 4;
}

class Catalog {
public:
    explicit Catalog(const Json& document) {
        result_.target_abi_id = target_abi(document);
        for (const auto& record : document.at("structs").items()) {
            types_[record.at("type_ref").text()] = &record;
            if (annotation(record, "state", "x.ui.state"))
                roots_[record.at("qualified_name").text()] = &record;
        }
        for (const auto& record : document.at("enums").items()) {
            const auto width = enum_width(record);
            if (width) enum_widths_[record.at("type_ref").text()] = width;
        }
    }

    StateCatalogResult build() {
        std::string schemas, hashes;
        for (const auto& [name, record] : roots_) {
            const auto& layout = describe(*record);
            if (layout.schema.empty()) continue;
            comma_append(schemas, layout.schema);
            comma_append(hashes, std::to_string(layout.hash));
        }
        if (roots_.empty() || !result_.diagnostics.empty()) return std::move(result_);
        const auto abi = std::to_string(result_.target_abi_id);
        result_.state_layout_fingerprint = fingerprint("keel.state_catalog.v1:" + abi + ':' + hashes);
        result_.schemas_json = '[' + schemas + ']';
        result_.catalog_jsonl = "{\"schema\":\"keel.ui_state_schemas.v1\",\"target_abi_id\":" + abi
            + ",\"state_layout_fingerprint\":" + std::to_string(result_.state_layout_fingerprint)
            + ",\"ui_state_schemas\":" + result_.schemas_json + "}\n";
        return std::move(result_);
    }

private:
    struct FieldType {
        std::optional<CodecId> codec;
        const Json* nested = nullptr;
        uint32_t enum_width = 0;
    };

    FieldType field_type(const Json& field) const {
        const auto ref = field.at("type_ref").text();
        if (const auto it = enum_widths_.find(ref); it != enum_widths_.end())
            return {CodecId::EnumTag32, nullptr, it->second};
        const auto it = types_.find(ref);
        const auto name = it == types_.end() ? std::string{} : it->second->at("qualified_name").text();
        if (const auto codec = field_codec(ref, name == "x.ui.SignalHandle")) return {codec};
        if (const auto nested = roots_.find(name); nested != roots_.end()) return {{}, nested->second};
        return {};
    }

    std::optional<std::string> encode(const Json& field, const Json& term, unsigned depth = 0) const {
        if (depth >= 96) return {};
        const auto type = field_type(field);
        const auto op = operand(term, 0).text();
        if (type.nested) {
            if (op != "struct" || operand(term, 1).text() != type.nested->at("link_name").text()) return {};
            std::string fields;
            for (const auto& member : type.nested->at("fields").items()) {
                const auto name = member.at("name").text();
                std::optional<std::string> value;
                for (size_t i = 2; i + 1 < term.items().size(); i += 2) {
                    if (operand(term, i).text() == name + '=') {
                        value = encode(member, operand(term, i + 1), depth + 1);
                        break;
                    }
                }
                if (!value) return {};
                comma_append(fields, quote(name) + ':' + *value);
            }
            return '{' + fields + '}';
        }
        if (!type.codec || *type.codec == CodecId::SignalHandle8) return {};
        if (*type.codec == CodecId::GermanString24 && op == "str") {
            const auto quoted = operand(term, 1).text();
            try {
                const auto value = sema::JsonReader(quoted).read();
                if (std::holds_alternative<std::string>(value.value)) return snapshot_string(value.text());
            } catch (const std::runtime_error&) {
                return {};
            }
            return {};
        }
        if (op != "int" && op != "scalar" && op != "bool" && op != "enum") return {};
        const auto text = operand(term, op == "enum" ? 3 : op == "scalar" ? 2 : 1).text();
        const auto start = text.c_str();
        char* end = nullptr;
        uint64_t bits;
        if (*type.codec == CodecId::F32) bits = std::bit_cast<uint32_t>(std::strtof(start, &end));
        else if (*type.codec == CodecId::F64) bits = std::bit_cast<uint64_t>(std::strtod(start, &end));
        else bits = std::strtoull(start, &end, 10);
        if (end == start || *end) return {};
        return snapshot_bytes(bits, view_backend::codec_width(*type.codec));
    }

    SourceSpan location(const Json& record, const Json* field = nullptr) const {
        for (const auto& item : (field ? *field : record).at("annotations").items()) {
            const auto span = source_span(item.at("span"));
            if (!span.file.empty()) return span;
        }
        if (auto* state = annotation(record, "state", "x.ui.state"))
            return source_span(state->at("span"));
        return {record.at("file").text()};
    }

    const Layout& describe(const Json& record) {
        const auto name = record.at("qualified_name").text();
        const auto [entry, inserted] = layouts_.try_emplace(name);
        auto& layout = entry->second;
        if (!inserted) return layout;
        const auto& fields = record.at("fields").items();
        if (record.at("is_generic").flag()) {
            result_.diagnostics.push_back(diagnostic("E_UI_STATE_LAYOUT",
                "`@state` requires a concrete struct layout", location(record)));
            return layout;
        }
        const auto repr = record.at("repr").text("native");
        if ((repr != "native" && repr != "c") || annotation(record, "align")
            || std::ranges::any_of(fields, [](const Json& field) { return annotation(field, "align"); })) {
            result_.diagnostics.push_back(diagnostic("E_UI_STATE_LAYOUT",
                "`@state` requires a plain struct layout", location(record)));
            return layout;
        }
        const auto identity = quote(name);
        std::string hash_input = "keel.state_layout.v1:" + identity;
        std::string descriptors;
        uint32_t offset = 0;
        for (const auto& field : fields) {
            const auto type = field_type(field);
            const auto field_name = quote(field.at("name").text());
            std::string dependency, reference, codec = "null";
            uint32_t width, align;
            if (type.codec) {
                codec = std::to_string(static_cast<uint16_t>(*type.codec));
                width = type.enum_width ? type.enum_width : view_backend::codec_width(*type.codec);
                align = type.enum_width ? std::min(width, 4u) : codec_alignment(*type.codec);
            } else if (type.nested) {
                const auto& child = describe(*type.nested);
                if (child.schema.empty()) {
                    if (result_.diagnostics.empty())
                        result_.diagnostics.push_back(diagnostic("E_UI_STATE_LAYOUT",
                            "recursive state layout", location(record, &field)));
                    return layout;
                }
                width = child.width;
                align = child.align;
                reference = ",\"nested_type\":" + quote(type.nested->at("qualified_name").text());
                dependency = ",\"nested_fingerprint\":" + std::to_string(child.hash);
            } else {
                result_.diagnostics.push_back(diagnostic("E_UI_STATE_LAYOUT",
                    "state field " + field_name + " has no snapshot codec for " + field.at("type").text(),
                    location(record, &field)));
                return layout;
            }
            offset = align_up(offset, align);
            const auto descriptor = "{\"declaring_type\":" + identity + ",\"field_name\":" + field_name
                + ",\"codec_id\":" + codec + ",\"offset\":" + std::to_string(offset)
                + ",\"width\":" + std::to_string(width) + ",\"align\":" + std::to_string(align) + reference;
            hash_input += descriptor + dependency + '}';
            const bool has_default = field.at("has_default").flag();
            std::string default_value = "null";
            if (has_default) {
                const auto value = encode(field, field.at("default_value"));
                if (!value || !field.at("default_eval_error").text().empty()) {
                    result_.diagnostics.push_back(diagnostic("E_UI_STATE_DEFAULT",
                        "state default cannot be encoded as snapshot bytes", location(record, &field)));
                } else {
                    default_value = *value;
                }
            }
            comma_append(descriptors, descriptor + ",\"is_signal\":"
                + (type.codec == CodecId::SignalHandle8 ? "true" : "false")
                + ",\"required\":true,\"has_default\":" + (has_default ? "true" : "false")
                + ",\"default_value\":" + default_value + '}');
            offset += width;
            layout.align = std::max(layout.align, align);
        }
        layout.width = align_up(offset, layout.align);
        layout.hash = fingerprint(hash_input);
        layout.schema = "{\"declaring_type\":" + identity + ",\"state_layout_fingerprint\":"
            + std::to_string(layout.hash) + ",\"width\":" + std::to_string(layout.width)
            + ",\"align\":" + std::to_string(layout.align) + ",\"fields\":[" + descriptors + "]}";
        return layout;
    }

    StateCatalogResult result_;
    std::map<std::string, const Json*, std::less<>> types_, roots_;
    std::map<std::string, uint32_t, std::less<>> enum_widths_;
    std::map<std::string, Layout, std::less<>> layouts_;
};

} // namespace

StateCatalogResult build_state_catalog(const sema::Json& analysis_doc) {
    return Catalog(analysis_doc).build();
}

} // namespace keel::ui_tool
