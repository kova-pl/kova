#pragma once

#include "keel/sema/json.hpp"
#include "keel/view_backend/view_hir.hpp"

#include <map>
#include <span>

namespace keel::ui_tool {

struct Diagnostic {
    std::string code;
    std::string message;
    std::string file;
    uint32_t line = 0, col = 0, end_line = 0, end_col = 0;
    std::string severity = "error";
};

struct StateCatalogResult {
    std::string schemas_json;
    std::string catalog_jsonl;
    uint64_t state_layout_fingerprint = 0;
    uint32_t target_abi_id = 0;
    std::vector<Diagnostic> diagnostics;
};

struct LowerOptions {
    bool emit_state_schemas = true;
    bool check_policy = true;
    bool emit_view_hir_jsonl = true;
    std::optional<std::span<const int64_t>> legacy_bundled_sources = {};
};

struct InitialViewValues {
    std::vector<view_backend::Literal> fields;
    std::map<uint32_t, view_backend::Literal> signals;
};

struct LowerResult {
    std::vector<view_backend::ViewHirUnit> views;
    std::map<uint64_t, InitialViewValues> initial_values;
    std::vector<std::pair<std::string, std::string>> bare_view_functions; // Analysis file and function name.
    std::string view_hir_jsonl;
    StateCatalogResult state_catalog;
    std::vector<Diagnostic> diagnostics;
    bool ok() const { return diagnostics.empty(); }
};

namespace detail {

using sema::Json;

inline const Json& operand(const Json& term, size_t index) {
    const auto& items = term.items();
    static const Json empty;
    return index < items.size() ? items[index] : empty;
}

inline const Json* annotation(const Json& declaration, std::string_view identity) {
    for (const auto& item : declaration.at("annotations").items()) {
        if (item.at("qualified_name").text() == identity) return &item;
    }
    return nullptr;
}

inline view_backend::SourceSpan source_span(const Json& span) {
    return {span.at("file").text(), span.at("line").number<uint32_t>().value_or(0),
            span.at("col").number<uint32_t>().value_or(0),
            span.at("end_line").number<uint32_t>().value_or(0),
            span.at("end_col").number<uint32_t>().value_or(0)};
}

inline Diagnostic diagnostic(std::string code, std::string message, const view_backend::SourceSpan& span) {
    return {std::move(code), std::move(message), span.file, span.line, span.col, span.end_line, span.end_col};
}

inline uint64_t fingerprint(std::string_view bytes) {
    uint64_t hash = 14695981039346656037ull;
    for (unsigned char byte : bytes) hash = (hash ^ byte) * 1099511628211ull;
    return hash;
}

inline std::string quote(std::string_view text) {
    constexpr char hex[] = "0123456789abcdef";
    std::string result = "\"";
    for (unsigned char byte : text) {
        if (byte < 32) {
            result += "\\u00";
            result += hex[byte >> 4];
            result += hex[byte & 15];
        } else {
            if (byte == '"' || byte == '\\') result += '\\';
            result += static_cast<char>(byte);
        }
    }
    return result + '"';
}

inline void comma_append(std::string& list, std::string_view item) {
    if (!list.empty()) list += ',';
    list += item;
}

inline std::optional<std::string> decode_kir_string(std::string_view atom) {
    if (atom.size() < 2 || atom.front() != '"' || atom.back() != '"') return {};
    atom.remove_prefix(1);
    atom.remove_suffix(1);
    std::string value;
    value.reserve(atom.size());
    for (size_t i = 0; i < atom.size(); ++i) {
        switch (const auto byte = atom[i]) {
            case '"': return {};
            case '\\':
                if (++i == atom.size()) return {};
                switch (atom[i]) {
                    case '0': value += '\0'; break;
                    case 'n': value += '\n'; break;
                    case 'r': value += '\r'; break;
                    case 't': value += '\t'; break;
                    case '"': case '\\': value += atom[i]; break;
                    default: return {};
                }
                break;
            default: value += byte;
        }
    }
    return value;
}

inline uint32_t target_abi(const Json& document) {
    return 65536 + document.at("pointer_bytes").number<uint32_t>().value_or(0);
}

inline std::optional<view_backend::CodecId> field_codec(std::string_view type_ref,
                                                       bool ui_signal_handle) {
    using enum view_backend::CodecId;
    if (type_ref == "bool") return Bool;
    if (type_ref == "i32") return I32;
    if (type_ref == "i64") return I64;
    if (type_ref == "u32") return U32;
    if (type_ref == "u64") return U64;
    if (type_ref == "f32") return F32;
    if (type_ref == "f64") return F64;
    if (type_ref == "str" || type_ref == "string") return GermanString24;
    if (ui_signal_handle) return SignalHandle8;
    return {};
}

inline uint32_t codec_alignment(view_backend::CodecId codec) {
    const auto width = view_backend::codec_width(codec);
    if (codec == view_backend::CodecId::SignalHandle8) return 4;
    return width > 8 ? 8 : width;
}

inline uint32_t align_up(uint32_t offset, uint32_t align) {
    return (offset + align - 1) / align * align;
}

} // namespace detail
} // namespace keel::ui_tool
