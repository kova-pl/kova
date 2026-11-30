#include "keel/build/bmeta_bin.hpp"

#include "keel/build/registry.hpp"
#include "keel/common/json.hpp"

#include <algorithm>
#include <array>
#include <charconv>
#include <cstdlib>
#include <cstring>
#include <map>
#include <stdexcept>
#include <string>
#include <string_view>
#include <vector>

namespace keel::build {
namespace {

constexpr size_t kFixedHeaderSize = 84;
constexpr uint16_t kFlagTemplate = 1u << 0;
constexpr uint16_t kFlagComptime = 1u << 1;

void append_u16(std::string& out, uint16_t value) {
    out.push_back(static_cast<char>(value & 0xFF));
    out.push_back(static_cast<char>((value >> 8) & 0xFF));
}

void append_u32(std::string& out, uint32_t value) {
    for (int shift = 0; shift < 32; shift += 8)
        out.push_back(static_cast<char>((value >> shift) & 0xFF));
}

std::string frame(std::initializer_list<std::string_view> parts) {
    std::string out;
    for (const auto part : parts) {
        append_u32(out, static_cast<uint32_t>(part.size()));
        out.append(part);
    }
    return out;
}

bool valid_hex_digest(std::string_view value, size_t size = kBmetaDigestHexLength) {
    if (value.size() != size) return false;
    for (const char ch : value) {
        const bool digit = ch >= '0' && ch <= '9';
        const bool lower = ch >= 'a' && ch <= 'f';
        if (!digit && !lower) return false;
    }
    return true;
}

bool decode_hex_digest(std::string_view value, std::array<uint8_t, kBmetaDigestBytes>& out) {
    if (value.empty()) return false;
    if (value.size() != kBmetaDigestHexLength) return false;
    const auto digit = [](char ch) -> int {
        if (ch >= '0' && ch <= '9') return ch - '0';
        if (ch >= 'a' && ch <= 'f') return ch - 'a' + 10;
        if (ch >= 'A' && ch <= 'F') return ch - 'A' + 10;
        return -1;
    };
    for (size_t i = 0; i < kBmetaDigestBytes; ++i) {
        const int high = digit(value[i * 2]);
        const int low = digit(value[i * 2 + 1]);
        if (high < 0 || low < 0) return false;
        out[i] = static_cast<uint8_t>((high << 4) | low);
    }
    return true;
}

std::string encode_hex_digest(const uint8_t* bytes) {
    static constexpr char kHex[] = "0123456789abcdef";
    std::string out(kBmetaDigestHexLength, '0');
    for (size_t i = 0; i < kBmetaDigestBytes; ++i) {
        out[i * 2] = kHex[bytes[i] >> 4];
        out[i * 2 + 1] = kHex[bytes[i] & 0x0F];
    }
    return out;
}

std::string digest_or_zero(const std::string& value) {
    return value.empty() ? std::string(kBmetaDigestHexLength, '0') : value;
}

// ---------------------------------------------------------------------------
// Canonical JSON rendering. Objects are emitted with sorted keys because the
// shared Json model stores objects in a std::map, which also makes the payload
// stable for identical semantic content.
// ---------------------------------------------------------------------------

void render_json_string(std::string& out, std::string_view text) {
    out.push_back('"');
    for (const char raw : text) {
        const auto ch = static_cast<unsigned char>(raw);
        switch (ch) {
            case '"': out += "\\\""; break;
            case '\\': out += "\\\\"; break;
            case '\b': out += "\\b"; break;
            case '\f': out += "\\f"; break;
            case '\n': out += "\\n"; break;
            case '\r': out += "\\r"; break;
            case '\t': out += "\\t"; break;
            default:
                if (ch < 0x20) {
                    static constexpr char kHex[] = "0123456789abcdef";
                    out += "\\u00";
                    out.push_back(kHex[ch >> 4]);
                    out.push_back(kHex[ch & 0x0F]);
                } else {
                    out.push_back(static_cast<char>(ch));
                }
        }
    }
    out.push_back('"');
}

void render_json(std::string& out, const sema::Json& value) {
    if (std::holds_alternative<std::monostate>(value.value)) {
        out += "null";
    } else if (const auto* flag = std::get_if<bool>(&value.value)) {
        out += *flag ? "true" : "false";
    } else if (const auto* number = std::get_if<sema::Json::Number>(&value.value)) {
        out.append(number->text);
    } else if (const auto* text = std::get_if<std::string>(&value.value)) {
        render_json_string(out, *text);
    } else if (const auto* array = std::get_if<sema::Json::Array>(&value.value)) {
        out.push_back('[');
        bool first = true;
        for (const auto& item : *array) {
            if (!first) out.push_back(',');
            first = false;
            render_json(out, item);
        }
        out.push_back(']');
    } else if (const auto* object = std::get_if<sema::Json::Object>(&value.value)) {
        out.push_back('{');
        bool first = true;
        for (const auto& [key, item] : *object) {
            if (!first) out.push_back(',');
            first = false;
            render_json_string(out, key);
            out.push_back(':');
            render_json(out, item);
        }
        out.push_back('}');
    }
}

std::string canonicalize_json(std::string_view text) {
    const auto root = sema::JsonReader(text).read();
    std::string out;
    render_json(out, root);
    return out;
}

std::string json_text(const sema::Json& value, std::string_view key) {
    return value.at(key).text();
}

std::string join_strings(const std::vector<std::string>& items, std::string_view separator) {
    std::string out;
    for (size_t i = 0; i < items.size(); ++i) {
        if (i) out.append(separator);
        out += items[i];
    }
    return out;
}

std::vector<std::string> string_items(const sema::Json& array) {
    std::vector<std::string> out;
    for (const auto& item : array.items()) {
        if (const auto* text = std::get_if<std::string>(&item.value)) out.push_back(*text);
        else throw std::runtime_error("expected a string array element");
    }
    return out;
}

std::string function_signature(const sema::Json& fn) {
    std::string signature = "pub fn " + json_text(fn, "name");
    const auto type_params = string_items(fn.at("type_params"));
    if (!type_params.empty()) signature += "[" + join_strings(type_params, ",") + "]";
    signature += "(" + join_strings(string_items(fn.at("params")), ", ") + ")";
    const auto ret = json_text(fn, "ret");
    if (!ret.empty() && ret != "void") signature += " -> " + ret;
    return signature;
}

std::string nominal_signature(std::string_view keyword, const sema::Json& nominal) {
    std::string signature = "pub " + std::string(keyword) + " " + json_text(nominal, "name");
    const auto type_params = string_items(nominal.at("type_params"));
    if (!type_params.empty()) signature += "[" + join_strings(type_params, ",") + "]";
    return signature;
}

std::string json_number_text(const sema::Json& value, std::string_view key) {
    const auto& field = value.at(key);
    if (const auto* number = std::get_if<sema::Json::Number>(&field.value))
        return std::string(number->text);
    return {};
}

// Per-symbol digests must cover the canonical target layout, not just the
// nominal declaration. Otherwise changing an exported struct field from i32 to
// i64 leaves the symbol digest unchanged and a consumer can hit a stale
// Level-2 Early Cutoff record.
std::string type_layout_metadata(std::string_view collection, const sema::Json& item) {
    std::string layout = "layout;collection=";
    layout += collection;
    layout += ";repr_c=";
    layout += item.at("repr_c").flag() ? "true" : "false";
    layout += ";repr=";
    layout += json_text(item, "repr");
    layout += ";align=";
    layout += json_number_text(item, "align");
    layout += ";layout_fingerprint=";
    layout += json_text(item, "layout_fingerprint");
    layout += ";has_private_fields=";
    layout += item.at("has_private_fields").flag() ? "true" : "false";

    layout += ";fields=[";
    const auto& layout_fields = item.at("layout");
    const bool has_layout = std::holds_alternative<sema::Json::Array>(layout_fields.value) &&
                            !layout_fields.items().empty();
    const auto& fields = has_layout ? layout_fields.items() : item.at("pub_fields").items();
    for (size_t i = 0; i < fields.size(); ++i) {
        if (i) layout.push_back(',');
        layout += json_text(fields[i], "name");
        layout.push_back(':');
        layout += json_text(fields[i], "type");
        layout.push_back(':');
        layout += has_layout && !fields[i].at("public").flag() ? "priv" : "pub";
        layout.push_back(':');
        layout += json_number_text(fields[i], "align");
    }
    layout += "]";

    layout += ";variants=[";
    const auto& variants = item.at("variants").items();
    for (size_t i = 0; i < variants.size(); ++i) {
        if (i) layout.push_back(',');
        const auto name = variants[i].text();
        layout += name;
        if (const auto disc = item.at("variant_discriminants").at(name).number<int64_t>()) {
            layout.push_back('=');
            layout += std::to_string(*disc);
        }
        layout += ":[";
        const auto& payloads = item.at("variant_payloads").at(name).items();
        for (size_t j = 0; j < payloads.size(); ++j) {
            if (j) layout.push_back(',');
            layout += payloads[j].text();
        }
        layout += "]";
    }
    layout += "]";
    return layout;
}

std::string compute_symbol_digest_with_layout(ExportKind kind, std::string_view name,
                                              std::string_view signature, bool is_template,
                                              bool is_comptime, std::string_view body,
                                              std::string_view layout) {
    std::string framed = "keel.sym.v2";
    framed += frame({
        export_kind_name(kind),
        name,
        signature,
        is_template ? "template" : "plain",
        is_comptime ? "comptime" : "runtime",
        body,
        layout,
    });
    return blake3_hex(framed);
}

void add_synthesized_symbols(const sema::Json& summary, std::vector<ExportedSymbol>& out) {
    const auto add = [&](std::string_view key, ExportKind kind, std::string_view keyword) {
        for (const auto& item : summary.at(key).items()) {
            const auto name = json_text(item, "name");
            const bool is_comptime = item.at("comptime").flag();
            if (name.empty()) continue;
            std::string signature;
            if (kind == ExportKind::Function || kind == ExportKind::Method) {
                signature = function_signature(item);
            } else if (kind == ExportKind::Impl) {
                signature = "impl " + json_text(item, "trait") + " for " + json_text(item, "type");
            } else if (kind == ExportKind::Const) {
                signature = "pub const " + name;
            } else {
                signature = nominal_signature(keyword, item);
            }
            const bool is_template =
                !item.at("type_params").items().empty() || (kind == ExportKind::Impl && name.find('<') != std::string::npos);
            // The rendered signature is for display. Hash the canonical
            // record so defaults, receiver modes, and effect annotations
            // also invalidate consumers that used this symbol.
            const std::string layout = (key == "structs" || key == "enums")
                ? type_layout_metadata(key, item)
                : std::string{};
            ExportedSymbol symbol;
            symbol.kind = kind;
            symbol.name = name;
            symbol.signature = signature;
            symbol.is_template = is_template;
            symbol.is_comptime = is_comptime;
            symbol.symbol_digest = compute_symbol_digest_with_layout(
                kind, name, signature, is_template, is_comptime, item.source, layout);
            out.push_back(std::move(symbol));
        }
    };
    add("fns", ExportKind::Function, "fn");
    add("methods", ExportKind::Method, "fn");
    add("structs", ExportKind::Type, "struct");
    add("enums", ExportKind::Type, "enum");
    add("traits", ExportKind::Trait, "trait");
    add("aliases", ExportKind::Alias, "type");
    add("keys", ExportKind::Const, "const");
    add("consts", ExportKind::Const, "const");
    add("impls", ExportKind::Impl, "impl");
}

}  // namespace

std::string_view export_kind_name(ExportKind kind) noexcept {
    switch (kind) {
        case ExportKind::Function: return "function";
        case ExportKind::Type: return "type";
        case ExportKind::Trait: return "trait";
        case ExportKind::Alias: return "alias";
        case ExportKind::Const: return "const";
        case ExportKind::Key: return "key";
        case ExportKind::Method: return "method";
        case ExportKind::Impl: return "impl";
        case ExportKind::Unknown: break;
    }
    return "unknown";
}

ExportKind export_kind_from_name(std::string_view name) noexcept {
    if (name == "function" || name == "fn") return ExportKind::Function;
    if (name == "type" || name == "struct" || name == "enum") return ExportKind::Type;
    if (name == "trait") return ExportKind::Trait;
    if (name == "alias") return ExportKind::Alias;
    if (name == "const") return ExportKind::Const;
    if (name == "key") return ExportKind::Key;
    if (name == "method") return ExportKind::Method;
    if (name == "impl") return ExportKind::Impl;
    return ExportKind::Unknown;
}

std::string compute_symbol_digest(ExportKind kind, std::string_view name,
                                  std::string_view signature, bool is_template,
                                  bool is_comptime, std::string_view body) {
    return compute_symbol_digest_with_layout(kind, name, signature, is_template, is_comptime,
                                             body, {});
}

ExportedSymbol make_exported_symbol(ExportKind kind, std::string name, std::string signature,
                                    bool is_template, bool is_comptime, std::string_view body) {
    ExportedSymbol symbol;
    symbol.kind = kind;
    symbol.name = std::move(name);
    symbol.signature = std::move(signature);
    symbol.is_template = is_template;
    symbol.is_comptime = is_comptime;
    symbol.symbol_digest = compute_symbol_digest(symbol.kind, symbol.name, symbol.signature,
                                                 is_template, is_comptime, body);
    return symbol;
}

void UsedSymbols::normalize() {
    std::ranges::sort(referenced, [](const UsedSymbol& left, const UsedSymbol& right) {
        return left.name < right.name;
    });
    referenced.erase(std::unique(referenced.begin(), referenced.end(),
                                 [](const UsedSymbol& left, const UsedSymbol& right) {
                                     return left.name == right.name;
                                 }),
                     referenced.end());
    std::ranges::sort(negative);
    negative.erase(std::unique(negative.begin(), negative.end()), negative.end());
}

const ExportedSymbol* HostBmeta::find_symbol(std::string_view name) const {
    const auto it = std::ranges::lower_bound(symbols, name, std::less<>{}, &ExportedSymbol::name);
    if (it == symbols.end() || it->name != name) return nullptr;
    return &*it;
}

void HostBmeta::sort_symbols() {
    std::ranges::sort(symbols, [](const ExportedSymbol& left, const ExportedSymbol& right) {
        return left.name < right.name;
    });
}

std::string compute_semantic_fingerprint(std::string_view pkg, std::vector<ExportedSymbol> symbols) {
    std::ranges::sort(symbols, [](const ExportedSymbol& left, const ExportedSymbol& right) {
        return left.name < right.name;
    });
    std::string framed = "keel.bmeta.semantic.v1";
    framed += frame({pkg, std::to_string(symbols.size())});
    for (const auto& symbol : symbols) {
        framed += frame({
            export_kind_name(symbol.kind),
            symbol.name,
            symbol.signature,
            symbol.is_template ? "template" : "plain",
            symbol.is_comptime ? "comptime" : "runtime",
            digest_or_zero(symbol.symbol_digest),
        });
    }
    return blake3_hex(framed);
}

std::string compute_link_fingerprint(std::string_view semantic_fingerprint,
                                     std::string_view artifact_digest) {
    std::string framed = "keel.bmeta.link.v1";
    framed += frame({digest_or_zero(std::string(semantic_fingerprint)),
                     digest_or_zero(std::string(artifact_digest))});
    return blake3_hex(framed);
}

std::string render_bmeta_json(const HostBmeta& meta) {
    // Keys are emitted in sorted order so this is already canonical and
    // `encode(decode(bytes))` reproduces the exact same envelope.
    std::string out = "{\"link_fingerprint\":";
    render_json_string(out, meta.link_fingerprint);
    out += ",\"pkg\":";
    render_json_string(out, meta.pkg_name);
    out += ",\"semantic_fingerprint\":";
    render_json_string(out, meta.semantic_fingerprint);
    out += ",\"symbols\":[";
    for (size_t i = 0; i < meta.symbols.size(); ++i) {
        const auto& symbol = meta.symbols[i];
        if (i) out.push_back(',');
        out += "{\"is_comptime\":";
        out += symbol.is_comptime ? "true" : "false";
        out += ",\"is_template\":";
        out += symbol.is_template ? "true" : "false";
        out += ",\"kind\":";
        render_json_string(out, export_kind_name(symbol.kind));
        out += ",\"name\":";
        render_json_string(out, symbol.name);
        out += ",\"signature\":";
        render_json_string(out, symbol.signature);
        out += ",\"symbol_digest\":";
        render_json_string(out, symbol.symbol_digest);
        out += "}";
    }
    out += "],\"version\":" + std::to_string(kBmetaBinVersion) + "}";
    return out;
}

HostBmeta finalize_bmeta(HostBmeta meta, std::string_view artifact_digest) {
    for (auto& symbol : meta.symbols) {
        if (!valid_hex_digest(symbol.symbol_digest)) {
            symbol.symbol_digest = compute_symbol_digest(symbol.kind, symbol.name, symbol.signature,
                                                         symbol.is_template, symbol.is_comptime);
        }
    }
    meta.sort_symbols();
    if (!valid_hex_digest(meta.semantic_fingerprint)) {
        meta.semantic_fingerprint = compute_semantic_fingerprint(meta.pkg_name, meta.symbols);
    }
    if (!valid_hex_digest(meta.link_fingerprint)) {
        meta.link_fingerprint =
            compute_link_fingerprint(meta.semantic_fingerprint, artifact_digest);
    }
    meta.json_payload = render_bmeta_json(meta);
    return meta;
}

bool parse_bmeta_json(std::string_view json, HostBmeta& out, std::string& err) {
    err.clear();
    try {
        const auto root = sema::JsonReader(json).read();
        if (!std::holds_alternative<sema::Json::Object>(root.value)) {
            err = "bmeta JSON root is not an object";
            return false;
        }
        HostBmeta meta;
        meta.json_payload = canonicalize_json(json);
        const auto& summary = root.at("summary");
        meta.pkg_name = json_text(summary, "package");
        if (meta.pkg_name.empty()) meta.pkg_name = json_text(root, "pkg");
        if (meta.pkg_name.empty()) meta.pkg_name = json_text(root, "package");
        if (meta.pkg_name.empty()) meta.pkg_name = json_text(root, "name");
        meta.semantic_fingerprint = json_text(root, "semantic_fingerprint");
        if (meta.semantic_fingerprint.empty()) meta.semantic_fingerprint = json_text(root, "fingerprint");
        meta.link_fingerprint = json_text(root, "link_fingerprint");
        if (valid_hex_digest(meta.semantic_fingerprint, 16) &&
            root.at("version").number<unsigned>() == 1 &&
            std::holds_alternative<sema::Json::Object>(summary.value)) {
            meta.semantic_fingerprint = blake3_hex(summary.source);
        }
        if (!meta.semantic_fingerprint.empty() && !valid_hex_digest(meta.semantic_fingerprint)) {
            err = "bmeta semantic fingerprint is not 64 lowercase hex characters";
            return false;
        }
        if (!meta.link_fingerprint.empty() && !valid_hex_digest(meta.link_fingerprint)) {
            err = "bmeta link fingerprint is not 64 lowercase hex characters";
            return false;
        }
        const auto& symbols = root.at("symbols");
        if (std::holds_alternative<sema::Json::Array>(symbols.value)) {
            for (const auto& item : symbols.items()) {
                ExportedSymbol symbol;
                symbol.kind = export_kind_from_name(json_text(item, "kind"));
                symbol.name = json_text(item, "name");
                symbol.signature = json_text(item, "signature");
                symbol.symbol_digest = json_text(item, "symbol_digest");
                symbol.is_template = item.at("is_template").flag();
                symbol.is_comptime = item.at("is_comptime").flag();
                if (symbol.name.empty()) {
                    err = "bmeta symbol is missing a name";
                    return false;
                }
                if (!symbol.symbol_digest.empty() && !valid_hex_digest(symbol.symbol_digest)) {
                    err = "bmeta symbol `" + symbol.name + "` has a malformed digest";
                    return false;
                }
                if (!valid_hex_digest(symbol.symbol_digest)) {
                    symbol.symbol_digest = compute_symbol_digest(
                        symbol.kind, symbol.name, symbol.signature, symbol.is_template,
                        symbol.is_comptime, item.at("body").text());
                }
                meta.symbols.push_back(std::move(symbol));
            }
        } else {
            if (!std::holds_alternative<sema::Json::Object>(summary.value)) {
                err = "legacy bmeta is missing its summary object";
                return false;
            }
            add_synthesized_symbols(summary, meta.symbols);
            if (meta.pkg_name.empty()) {
                err = "legacy bmeta is missing its package name";
                return false;
            }
        }
        meta.sort_symbols();
        for (size_t i = 1; i < meta.symbols.size(); ++i) {
            if (meta.symbols[i].name == meta.symbols[i - 1].name) {
                err = "bmeta contains duplicate symbol `" + meta.symbols[i].name + "`";
                return false;
            }
        }
        if (!valid_hex_digest(meta.semantic_fingerprint)) {
            meta.semantic_fingerprint = compute_semantic_fingerprint(meta.pkg_name, meta.symbols);
        }
        if (!valid_hex_digest(meta.link_fingerprint)) {
            const auto artifact = json_text(root, "artifact_digest");
            meta.link_fingerprint = compute_link_fingerprint(
                meta.semantic_fingerprint, valid_hex_digest(artifact) ? artifact : meta.semantic_fingerprint);
        }
        out = std::move(meta);
        return true;
    } catch (const std::exception& error) {
        err = std::string("invalid bmeta JSON: ") + error.what();
        return false;
    }
}

bool is_bmeta_bin(std::string_view bytes) noexcept {
    return bytes.size() >= kBmetaBinMagic.size() &&
           std::memcmp(bytes.data(), kBmetaBinMagic.data(), kBmetaBinMagic.size()) == 0;
}

namespace {

class Reader {
public:
    explicit Reader(std::string_view bytes) : bytes_(bytes) {}

    bool u8(uint8_t& out) {
        if (pos_ + 1 > bytes_.size()) return false;
        out = static_cast<uint8_t>(bytes_[pos_++]);
        return true;
    }
    bool u16(uint16_t& out) {
        if (pos_ + 2 > bytes_.size()) return false;
        out = static_cast<uint16_t>(static_cast<unsigned char>(bytes_[pos_]) |
                                    (static_cast<uint16_t>(static_cast<unsigned char>(bytes_[pos_ + 1])) << 8));
        pos_ += 2;
        return true;
    }
    bool u32(uint32_t& out) {
        if (pos_ + 4 > bytes_.size()) return false;
        out = static_cast<uint32_t>(static_cast<unsigned char>(bytes_[pos_])) |
              (static_cast<uint32_t>(static_cast<unsigned char>(bytes_[pos_ + 1])) << 8) |
              (static_cast<uint32_t>(static_cast<unsigned char>(bytes_[pos_ + 2])) << 16) |
              (static_cast<uint32_t>(static_cast<unsigned char>(bytes_[pos_ + 3])) << 24);
        pos_ += 4;
        return true;
    }
    bool bytes(size_t count, std::string_view& out) {
        if (pos_ + count > bytes_.size()) return false;
        out = bytes_.substr(pos_, count);
        pos_ += count;
        return true;
    }
    [[nodiscard]] size_t position() const noexcept { return pos_; }
    [[nodiscard]] size_t remaining() const noexcept { return bytes_.size() - pos_; }

private:
    std::string_view bytes_;
    size_t pos_ = 0;
};

}  // namespace

bool encode_bmeta_bin(const HostBmeta& meta, std::string& out, std::string& err) {
    err.clear();
    out.clear();
    if (meta.pkg_name.size() > 0xFFFF) {
        err = "bmeta package name is too long";
        return false;
    }
    std::vector<ExportedSymbol> symbols = meta.symbols;
    std::ranges::sort(symbols, [](const ExportedSymbol& left, const ExportedSymbol& right) {
        return left.name < right.name;
    });
    if (symbols.size() > 0xFFFFFFFFu) {
        err = "bmeta symbol table is too large";
        return false;
    }
    for (size_t i = 0; i < symbols.size(); ++i) {
        const auto& symbol = symbols[i];
        if (symbol.name.empty() || symbol.name.size() > 0xFFFF || symbol.signature.size() > 0xFFFF) {
            err = "bmeta symbol name or signature is empty or too long";
            return false;
        }
        if (symbol.kind == ExportKind::Unknown) {
            err = "bmeta symbol `" + symbol.name + "` has an unknown kind";
            return false;
        }
        if (i && symbols[i - 1].name == symbol.name) {
            err = "bmeta contains duplicate symbol `" + symbol.name + "`";
            return false;
        }
        if (!symbol.symbol_digest.empty() && !valid_hex_digest(symbol.symbol_digest)) {
            err = "bmeta symbol `" + symbol.name + "` has a malformed digest";
            return false;
        }
        if (symbol.symbol_digest.empty()) {
            symbols[i].symbol_digest = compute_symbol_digest(
                symbol.kind, symbol.name, symbol.signature, symbol.is_template, symbol.is_comptime);
        }
    }
    HostBmeta normalized = meta;
    normalized.symbols = symbols;
    if (!valid_hex_digest(normalized.semantic_fingerprint)) {
        normalized.semantic_fingerprint =
            compute_semantic_fingerprint(normalized.pkg_name, normalized.symbols);
    }
    if (!valid_hex_digest(normalized.link_fingerprint)) {
        normalized.link_fingerprint = compute_link_fingerprint(
            normalized.semantic_fingerprint,
            valid_hex_digest(meta.link_fingerprint) ? meta.link_fingerprint
                                                   : normalized.semantic_fingerprint);
    }
    std::string payload;
    if (meta.json_payload.empty()) {
        payload = render_bmeta_json(normalized);
    } else {
        try {
            payload = canonicalize_json(meta.json_payload);
            const auto root = sema::JsonReader(payload).read();
            const bool legacy = std::holds_alternative<sema::Json::Object>(root.value) &&
                                std::holds_alternative<sema::Json::Object>(root.at("summary").value);
            // Legacy envelopes keep their full summary losslessly; canonical v2
            // payloads are re-rendered so header and payload never disagree.
            if (!legacy) payload = render_bmeta_json(normalized);
        } catch (const std::exception& error) {
            err = std::string("bmeta JSON payload is not canonical JSON: ") + error.what();
            return false;
        }
    }
    if (payload.size() > 0xFFFFFFFFu) {
        err = "bmeta JSON payload exceeds the binary envelope limit";
        return false;
    }
    std::array<uint8_t, kBmetaDigestBytes> semantic{};
    std::array<uint8_t, kBmetaDigestBytes> link{};
    if (!decode_hex_digest(normalized.semantic_fingerprint, semantic) ||
        !decode_hex_digest(normalized.link_fingerprint, link)) {
        err = "bmeta fingerprints are not valid hex digests";
        return false;
    }

    out.reserve(kFixedHeaderSize + normalized.pkg_name.size() + payload.size() + 4096);
    out.append(kBmetaBinMagic);
    append_u16(out, kBmetaBinVersion);
    append_u16(out, 0);
    append_u32(out, static_cast<uint32_t>(symbols.size()));
    append_u16(out, static_cast<uint16_t>(normalized.pkg_name.size()));
    append_u16(out, 0);
    append_u32(out, static_cast<uint32_t>(payload.size()));
    out.append(reinterpret_cast<const char*>(semantic.data()), semantic.size());
    out.append(reinterpret_cast<const char*>(link.data()), link.size());
    out.append(normalized.pkg_name);
    for (const auto& symbol : symbols) {
        std::array<uint8_t, kBmetaDigestBytes> digest{};
        if (!decode_hex_digest(symbol.symbol_digest, digest)) {
            err = "bmeta symbol `" + symbol.name + "` has a malformed digest";
            return false;
        }
        out.push_back(static_cast<char>(static_cast<uint8_t>(symbol.kind)));
        uint16_t flags = 0;
        if (symbol.is_template) flags |= kFlagTemplate;
        if (symbol.is_comptime) flags |= kFlagComptime;
        append_u16(out, flags);
        append_u16(out, static_cast<uint16_t>(symbol.name.size()));
        append_u16(out, static_cast<uint16_t>(symbol.signature.size()));
        out.append(reinterpret_cast<const char*>(digest.data()), digest.size());
        out.append(symbol.name);
        out.append(symbol.signature);
    }
    out.append(payload);
    std::array<uint8_t, kBmetaDigestBytes> checksum{};
    if (!decode_hex_digest(blake3_hex(out), checksum)) {
        err = "failed to compute the bmeta checksum";
        return false;
    }
    out.append(reinterpret_cast<const char*>(checksum.data()), checksum.size());
    return true;
}

std::string encode_bmeta_bin(const HostBmeta& meta) {
    std::string out;
    std::string err;
    if (!encode_bmeta_bin(meta, out, err)) return {};
    return out;
}

bool decode_bmeta_bin(std::string_view bytes, HostBmeta& out, std::string& err) {
    err.clear();
    out = HostBmeta{};
    if (bytes.size() < kFixedHeaderSize + kBmetaDigestBytes) {
        err = "bmeta binary is truncated";
        return false;
    }
    Reader reader(bytes);
    std::string_view magic;
    if (!reader.bytes(kBmetaBinMagic.size(), magic) || magic != kBmetaBinMagic) {
        err = "bmeta binary has bad magic (expected KBM2)";
        return false;
    }
    uint16_t version = 0;
    uint16_t flags = 0;
    uint32_t symbol_count = 0;
    uint16_t pkg_len = 0;
    uint16_t reserved = 0;
    uint32_t json_len = 0;
    if (!reader.u16(version) || !reader.u16(flags) || !reader.u32(symbol_count) ||
        !reader.u16(pkg_len) || !reader.u16(reserved) || !reader.u32(json_len)) {
        err = "bmeta binary header is truncated";
        return false;
    }
    if (version != kBmetaBinVersion) {
        err = "unsupported bmeta binary version " + std::to_string(version);
        return false;
    }
    if (flags != 0 || reserved != 0) {
        err = "unsupported bmeta binary flags";
        return false;
    }
    std::string_view semantic_bytes;
    std::string_view link_bytes;
    if (!reader.bytes(kBmetaDigestBytes, semantic_bytes) || !reader.bytes(kBmetaDigestBytes, link_bytes)) {
        err = "bmeta binary fingerprint section is truncated";
        return false;
    }
    std::string_view pkg;
    if (!reader.bytes(pkg_len, pkg)) {
        err = "bmeta binary package name is truncated";
        return false;
    }
    HostBmeta meta;
    meta.pkg_name.assign(pkg);
    meta.semantic_fingerprint =
        encode_hex_digest(reinterpret_cast<const uint8_t*>(semantic_bytes.data()));
    meta.link_fingerprint = encode_hex_digest(reinterpret_cast<const uint8_t*>(link_bytes.data()));
    std::string previous_name;
    for (uint32_t index = 0; index < symbol_count; ++index) {
        uint8_t kind = 0;
        uint16_t symbol_flags = 0;
        uint16_t name_len = 0;
        uint16_t signature_len = 0;
        std::string_view digest;
        std::string_view name;
        std::string_view signature;
        if (!reader.u8(kind) || !reader.u16(symbol_flags) || !reader.u16(name_len) ||
            !reader.u16(signature_len) || !reader.bytes(kBmetaDigestBytes, digest) ||
            !reader.bytes(name_len, name) || !reader.bytes(signature_len, signature)) {
            err = "bmeta binary symbol table is truncated";
            return false;
        }
        if ((symbol_flags & ~(kFlagTemplate | kFlagComptime)) != 0) {
            err = "bmeta binary symbol has unsupported flags";
            return false;
        }
        if (kind > static_cast<uint8_t>(ExportKind::Impl)) {
            err = "bmeta binary symbol has an unknown kind";
            return false;
        }
        ExportedSymbol symbol;
        symbol.kind = static_cast<ExportKind>(kind);
        symbol.name.assign(name);
        symbol.signature.assign(signature);
        symbol.symbol_digest = encode_hex_digest(reinterpret_cast<const uint8_t*>(digest.data()));
        symbol.is_template = (symbol_flags & kFlagTemplate) != 0;
        symbol.is_comptime = (symbol_flags & kFlagComptime) != 0;
        if (symbol.name.empty() || (!previous_name.empty() && symbol.name <= previous_name)) {
            err = "bmeta binary symbol table is not strictly sorted";
            return false;
        }
        previous_name = symbol.name;
        meta.symbols.push_back(std::move(symbol));
    }
    std::string_view payload;
    if (!reader.bytes(json_len, payload)) {
        err = "bmeta binary JSON payload is truncated";
        return false;
    }
    if (reader.remaining() != kBmetaDigestBytes) {
        err = "bmeta binary has trailing bytes";
        return false;
    }
    const auto checksum_offset = bytes.size() - kBmetaDigestBytes;
    const auto expected = encode_hex_digest(
        reinterpret_cast<const uint8_t*>(bytes.data() + checksum_offset));
    if (blake3_hex(bytes.substr(0, checksum_offset)) != expected) {
        err = "bmeta binary checksum mismatch (corrupted file)";
        return false;
    }
    if (payload.empty() || payload.front() != '{' || payload.back() != '}') {
        err = "bmeta binary JSON payload is malformed";
        return false;
    }
    meta.json_payload.assign(payload);
    out = std::move(meta);
    return true;
}

bool decode_bmeta(std::string_view bytes, HostBmeta& out, BmetaEncoding* encoding,
                  std::string& err) {
    if (is_bmeta_bin(bytes)) {
        if (encoding) *encoding = BmetaEncoding::Binary;
        return decode_bmeta_bin(bytes, out, err);
    }
    if (encoding) *encoding = BmetaEncoding::LegacyJson;
    return parse_bmeta_json(bytes, out, err);
}

EarlyCutoffVerdict evaluate_early_cutoff(const HostBmeta& previous, const HostBmeta& current,
                                         const UsedSymbols& used, bool used_recorded) {
    if (current.pkg_name.empty()) {
        return {EarlyCutoffVerdictKind::Rebuild, "upstream package identity is missing"};
    }
    if (!previous.semantic_fingerprint.empty() &&
        previous.semantic_fingerprint == current.semantic_fingerprint) {
        return {EarlyCutoffVerdictKind::Level1,
                "semantic fingerprint unchanged; only link output was recompiled"};
    }
    if (!used_recorded) {
        return {EarlyCutoffVerdictKind::Rebuild, "consumer has no recorded symbol usage"};
    }
    if (used.upstream_package != current.pkg_name) {
        return {EarlyCutoffVerdictKind::Rebuild, "recorded symbol usage belongs to another package"};
    }
    const bool sorted = std::ranges::is_sorted(current.symbols, {}, &ExportedSymbol::name);
    const auto find = [&](std::string_view name) -> const ExportedSymbol* {
        if (sorted) return current.find_symbol(name);
        const auto it = std::ranges::find(current.symbols, name, &ExportedSymbol::name);
        return it == current.symbols.end() ? nullptr : &*it;
    };
    for (const auto& reference : used.referenced) {
        const auto* symbol = find(reference.name);
        if (!symbol) {
            return {EarlyCutoffVerdictKind::Rebuild,
                    "referenced symbol `" + reference.name + "` disappeared"};
        }
        if (reference.symbol_digest.empty() || symbol->symbol_digest != reference.symbol_digest) {
            return {EarlyCutoffVerdictKind::Rebuild,
                    "referenced symbol `" + reference.name + "` changed"};
        }
    }
    for (const auto& name : used.negative) {
        if (const auto* symbol = find(name); symbol != nullptr) {
            return {EarlyCutoffVerdictKind::Rebuild,
                    "negative lookup `" + name + "` is now shadowed by " +
                        std::string(export_kind_name(symbol->kind))};
        }
    }
    return {EarlyCutoffVerdictKind::Level2,
            "all referenced symbols and negative lookups are unchanged"};
}

}  // namespace keel::build

namespace {

thread_local int64_t g_bmeta_error_code = 0;
thread_local std::string g_bmeta_error_message;

const char* bmeta_fail(std::string_view message) {
    g_bmeta_error_code = 1;
    g_bmeta_error_message.assign(message);
    return nullptr;
}

const char* bmeta_ok(std::string bytes, size_t* out_len) {
    auto* buffer = static_cast<char*>(std::malloc(bytes.size() + 1));
    if (!buffer) return bmeta_fail("out of memory");
    std::memcpy(buffer, bytes.data(), bytes.size());
    buffer[bytes.size()] = '\0';
    if (out_len) *out_len = bytes.size();
    return buffer;
}

}  // namespace

extern "C" const char* keel_host_bmeta_encode_bin(const char* json, size_t json_len, size_t* out_len) {
    g_bmeta_error_code = 0;
    g_bmeta_error_message.clear();
    if ((!json && json_len != 0) || !out_len) return bmeta_fail("invalid encode arguments");
    try {
        keel::build::HostBmeta meta;
        std::string err;
        if (!keel::build::parse_bmeta_json(std::string_view(json ? json : "", json_len), meta, err))
            return bmeta_fail(err);
        std::string bytes;
        if (!keel::build::encode_bmeta_bin(meta, bytes, err)) return bmeta_fail(err);
        return bmeta_ok(std::move(bytes), out_len);
    } catch (const std::exception& error) {
        return bmeta_fail(error.what());
    } catch (...) {
        return bmeta_fail("unknown bmeta encode failure");
    }
}

extern "C" const char* keel_host_bmeta_decode_json(const char* bytes, size_t len, size_t* out_len) {
    g_bmeta_error_code = 0;
    g_bmeta_error_message.clear();
    if ((!bytes && len != 0) || !out_len) return bmeta_fail("invalid decode arguments");
    try {
        keel::build::HostBmeta meta;
        keel::build::BmetaEncoding encoding = keel::build::BmetaEncoding::Binary;
        std::string err;
        if (!keel::build::decode_bmeta(std::string_view(bytes ? bytes : "", len), meta, &encoding, err))
            return bmeta_fail(err);
        const auto payload = meta.json_payload.empty() ? keel::build::render_bmeta_json(meta)
                                                       : meta.json_payload;
        return bmeta_ok(payload, out_len);
    } catch (const std::exception& error) {
        return bmeta_fail(error.what());
    } catch (...) {
        return bmeta_fail("unknown bmeta decode failure");
    }
}

extern "C" const char* keel_host_bmeta_symbol_digests(const char* bytes, size_t len, size_t* out_len) {
    g_bmeta_error_code = 0;
    g_bmeta_error_message.clear();
    if ((!bytes && len != 0) || !out_len) return bmeta_fail("invalid symbol digest arguments");
    try {
        keel::build::HostBmeta meta;
        keel::build::BmetaEncoding encoding = keel::build::BmetaEncoding::Binary;
        std::string err;
        if (!keel::build::decode_bmeta(std::string_view(bytes ? bytes : "", len), meta, &encoding, err))
            return bmeta_fail(err);
        std::string out = "{\"pkg\":";
        out.push_back('"');
        for (const char ch : meta.pkg_name) {
            if (ch == '"' || ch == '\\') out.push_back('\\');
            out.push_back(ch);
        }
        out += "\",\"semantic_fingerprint\":\"" + meta.semantic_fingerprint +
               "\",\"link_fingerprint\":\"" + meta.link_fingerprint + "\",\"symbols\":[";
        for (size_t i = 0; i < meta.symbols.size(); ++i) {
            if (i) out.push_back(',');
            const auto& symbol = meta.symbols[i];
            out += "{\"name\":\"";
            for (const char ch : symbol.name) {
                if (ch == '"' || ch == '\\') out.push_back('\\');
                out.push_back(ch);
            }
            out += "\",\"digest\":\"" + symbol.symbol_digest + "\",\"kind\":\"" +
                   std::string(keel::build::export_kind_name(symbol.kind)) + "\",\"is_template\":";
            out += symbol.is_template ? "true" : "false";
            out += ",\"is_comptime\":";
            out += symbol.is_comptime ? "true" : "false";
            out += "}";
        }
        out += "]}";
        return bmeta_ok(std::move(out), out_len);
    } catch (const std::exception& error) {
        return bmeta_fail(error.what());
    } catch (...) {
        return bmeta_fail("unknown bmeta symbol digest failure");
    }
}

extern "C" void keel_host_bmeta_free(const char* buffer) { std::free(const_cast<char*>(buffer)); }

extern "C" int64_t keel_host_bmeta_last_error_code() { return g_bmeta_error_code; }

extern "C" const char* keel_host_bmeta_last_error_message() { return g_bmeta_error_message.c_str(); }
