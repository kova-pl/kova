#include "keel/sema/json.hpp"
#include "keel/sema/bmeta.hpp"
#include "keel/sema/query_engine.hpp"
#include "keel/sema/ffi_syntax.hpp"
#include "keel/common/target.hpp"
#include "keel/frontend/lexer.hpp"
#include "keel/frontend/literals.hpp"
#include "keel/frontend/parser.hpp"

#include <algorithm>
#include <array>
#include <cstdint>
#include <charconv>
#include <cctype>
#include <cmath>
#include <map>
#include <stdexcept>
#include <tuple>
#include <iomanip>
#include <sstream>
#include <vector>

namespace keel::sema {
namespace {

// Self-contained deterministic 256-bit cryptographic digest (SHA-256) for .bmeta Early Cutoff.
std::array<uint8_t, 32> sha256_bytes(std::string_view data) noexcept {
    static constexpr uint32_t k[64] = {
        0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
        0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
        0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
        0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
        0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
        0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
        0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
        0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2
    };
    uint32_t h[8] = {
        0x6a09e667,0xbb67ae85,0x3c6ef372,0xa54ff53a,
        0x510e527f,0x9b05688c,0x1f83d9ab,0x5be0cd19
    };
    auto rotr = [](uint32_t x, uint32_t n) noexcept { return (x >> n) | (x << (32 - n)); };

    std::vector<uint8_t> msg(data.begin(), data.end());
    uint64_t bit_len = static_cast<uint64_t>(msg.size()) * 8ULL;
    msg.push_back(0x80);
    while ((msg.size() % 64) != 56) msg.push_back(0x00);
    for (int i = 7; i >= 0; --i) msg.push_back(static_cast<uint8_t>((bit_len >> (i * 8)) & 0xFF));

    for (size_t off = 0; off < msg.size(); off += 64) {
        uint32_t w[64];
        for (int i = 0; i < 16; ++i) {
            w[i] = (uint32_t(msg[off + i * 4]) << 24) | (uint32_t(msg[off + i * 4 + 1]) << 16) |
                   (uint32_t(msg[off + i * 4 + 2]) << 8) | uint32_t(msg[off + i * 4 + 3]);
        }
        for (int i = 16; i < 64; ++i) {
            uint32_t s0 = rotr(w[i - 15], 7) ^ rotr(w[i - 15], 18) ^ (w[i - 15] >> 3);
            uint32_t s1 = rotr(w[i - 2], 17) ^ rotr(w[i - 2], 19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16] + s0 + w[i - 7] + s1;
        }
        uint32_t a = h[0], b = h[1], c = h[2], d = h[3];
        uint32_t e = h[4], f = h[5], g = h[6], hh = h[7];
        for (int i = 0; i < 64; ++i) {
            uint32_t S1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25);
            uint32_t ch = (e & f) ^ ((~e) & g);
            uint32_t temp1 = hh + S1 + ch + k[i] + w[i];
            uint32_t S0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22);
            uint32_t maj = (a & b) ^ (a & c) ^ (b & c);
            uint32_t temp2 = S0 + maj;
            hh = g; g = f; f = e; e = d + temp1;
            d = c; c = b; b = a; a = temp1 + temp2;
        }
        h[0] += a; h[1] += b; h[2] += c; h[3] += d;
        h[4] += e; h[5] += f; h[6] += g; h[7] += hh;
    }

    std::array<uint8_t, 32> digest{};
    for (int i = 0; i < 8; ++i) {
        digest[i * 4 + 0] = static_cast<uint8_t>((h[i] >> 24) & 0xFF);
        digest[i * 4 + 1] = static_cast<uint8_t>((h[i] >> 16) & 0xFF);
        digest[i * 4 + 2] = static_cast<uint8_t>((h[i] >> 8) & 0xFF);
        digest[i * 4 + 3] = static_cast<uint8_t>(h[i] & 0xFF);
    }
    return digest;
}

std::string qualified(std::string_view owner, std::string_view name) {
    return owner.empty() ? std::string(name) : std::string(owner) + "." + std::string(name);
}

std::string join(const std::vector<std::string>& items, std::string_view separator = ",") {
    std::string result;
    for (size_t i = 0; i < items.size(); ++i) {
        if (i) result += separator;
        result += items[i];
    }
    return result;
}

std::string quote(std::string_view text) {
    constexpr char hex[] = "0123456789abcdef";
    std::string result = "\"";
    for (unsigned char ch : text) {
        if (ch < 32) {
            result += "\\u00";
            result += hex[ch >> 4];
            result += hex[ch & 15];
        } else {
            if (ch == '"' || ch == '\\') result += '\\';
            result += static_cast<char>(ch);
        }
    }
    return result + '"';
}

std::string boolean(bool value) { return value ? "true" : "false"; }
std::string array(const std::vector<std::string>& items) { return "[" + join(items) + "]"; }

std::string strings(const std::vector<std::string>& items) {
    std::vector<std::string> quoted;
    for (const auto& item : items) quoted.push_back(quote(item));
    return array(quoted);
}

std::string flags(const std::vector<bool>& items) {
    std::vector<std::string> values;
    for (const auto item : items) values.push_back(boolean(item));
    return array(values);
}

uint64_t fingerprint(std::string_view body) {
    uint64_t hash = 14695981039346656037ULL;
    for (const unsigned char byte : body) hash = (hash ^ byte) * 1099511628211ULL;
    return hash;
}

std::string hex64(uint64_t value) {
    std::ostringstream out;
    out << std::hex << std::setw(16) << std::setfill('0') << value;
    return out.str();
}

std::string sha256_hex(std::string_view body) {
    std::ostringstream out;
    out << std::hex << std::setfill('0');
    for (const auto byte : sha256_bytes(body)) out << std::setw(2) << static_cast<unsigned>(byte);
    return out.str();
}

std::string effect_annotations(uint8_t mask) {
    std::string text;
    if (mask & Pure) text += "@pure ";
    if (mask & NoAlloc) text += "@no_alloc ";
    if (mask & NoSuspend) text += "@no_suspend ";
    return text;
}

std::string source_scalar(const AstContext& ast, ExprId id) {
    const auto& value = ast.exprs.get(id.index).kind;
    if (const auto* literal = std::get_if<IntExpr>(&value)) return literal->text;
    if (const auto* literal = std::get_if<CharExpr>(&value)) return literal->text;
    if (const auto* literal = std::get_if<BoolExpr>(&value)) return literal->value ? "true" : "false";
    if (const auto* name = std::get_if<IdentExpr>(&value)) return join(name->path, ".");
    if (const auto* unary = std::get_if<UnaryExpr>(&value); unary && unary->op == TokenKind::Minus)
        return "-" + source_scalar(ast, unary->operand);
    return "_";
}

std::string char_scalar(uint64_t value) {
    switch (value) {
        case 0: return "'\\0'";
        case '\n': return "'\\n'";
        case '\r': return "'\\r'";
        case '\t': return "'\\t'";
        case '\'': return "'\\''";
        case '\\': return "'\\\\'";
        default: break;
    }
    std::string encoded = "'";
    if (value < 0x80) {
        encoded += static_cast<char>(value);
    } else {
        const unsigned width = value < 0x800 ? 2 : value < 0x10000 ? 3 : 4;
        const auto head = ((0xffu << (8 - width)) & 0xffu) | (value >> (6 * (width - 1)));
        encoded += static_cast<char>(head);
        for (unsigned i = width - 1; i > 0; --i)
            encoded += static_cast<char>(0x80 | ((value >> (6 * (i - 1))) & 0x3f));
    }
    return encoded + "'";
}

std::string source_type(const AstContext& ast, TypeId id) {
    if (!id.valid()) return "void";
    return std::visit([&](const auto& type) -> std::string {
        using T = std::decay_t<decltype(type)>;
        if constexpr (std::is_same_v<T, NamedType>) {
            if (type.path.size() == 1 && type.type_args.size() == 1 &&
                (type.path.front() == raw_pointer_name || type.path.front() == mut_raw_pointer_name)) {
                return std::string(type.path.front() == mut_raw_pointer_name ? "*mut " : "*") +
                    source_type(ast, type.type_args.front());
            }
            std::vector<std::string> args;
            for (const auto arg : type.type_args) args.push_back(source_type(ast, arg));
            return join(type.path, ".") + (args.empty() ? "" : "[" + join(args) + "]");
        } else if constexpr (std::is_same_v<T, RefType>) {
            return std::string(ref_prefix(type.cap)) + source_type(ast, type.inner);
        } else if constexpr (std::is_same_v<T, DynType>) {
            return std::string(type.is_own ? "own dyn " : "dyn ") + source_type(ast, type.trait_type);
        } else if constexpr (std::is_same_v<T, AssociatedArgumentType>) {
            return type.name + "=" + source_type(ast, type.value);
        } else if constexpr (std::is_same_v<T, SliceType>) {
            return std::string(type.is_mut ? "[]mut " : "[]") + source_type(ast, type.elem);
        } else if constexpr (std::is_same_v<T, FixedArrayType>) {
            return "[" + source_scalar(ast, type.length) + "]" + source_type(ast, type.element);
        } else if constexpr (std::is_same_v<T, ConstArgumentType>) {
            return source_scalar(ast, type.value);
        } else if constexpr (std::is_same_v<T, UnionType>) {
            std::vector<std::string> members;
            for (const auto member : type.members) members.push_back(source_type(ast, member));
            std::ranges::sort(members);
            return join(members, "|");
        } else if constexpr (std::is_same_v<T, FnType>) {
            std::vector<std::string> params;
            for (const auto param : type.params) params.push_back(source_type(ast, param));
            return effect_annotations(type.effects) + "fn(" + join(params) + ")->" + source_type(ast, type.ret);
        }
        return "void";
    }, ast.types.get(id.index).kind);
}

std::string semantic_type(const TypePool& types, SemTypeId id, bool package_header = false) {
    if (id >= types.size()) return "void";
    const auto inner = [&](auto type) { return semantic_type(types, type, package_header); };
    return std::visit([&](const auto& type) -> std::string {
        using T = std::decay_t<decltype(type)>;
        if constexpr (std::is_same_v<T, StructTypeSem> || std::is_same_v<T, EnumTypeSem>) {
            if (type.generic_name.empty()) return type.name;
            std::vector<std::string> args;
            for (auto param : type.type_arguments) args.push_back(inner(param));
            return type.generic_name + "[" + join(args) + "]";
        } else if constexpr (std::is_same_v<T, ConstScalarSem>) {
            if (type.declared_type == types.char_type()) return char_scalar(type.value);
            return types.to_string(id);
        } else if constexpr (std::is_same_v<T, FixedArraySem>) {
            return "[" + std::to_string(type.length) + "]" + inner(type.element);
        } else if constexpr (std::is_same_v<T, HeapRefSem>) {
            return std::string(ref_prefix(type.cap)) + inner(type.inner);
        } else if constexpr (std::is_same_v<T, RawPointerSem>) {
            return std::string(type.is_mut ? "*mut " : "*") + inner(type.pointee);
        } else if constexpr (std::is_same_v<T, DynTraitSem>) {
            std::vector<std::string> args;
            for (auto arg : type.arguments) args.push_back(inner(arg));
            for (const auto& [name, binding] : type.associated) args.push_back(name + "=" + inner(binding));
            const auto separator = type.trait_name.find_last_of('.');
            const auto name = package_header && separator != std::string::npos
                ? type.trait_name.substr(separator + 1) : type.trait_name;
            return std::string(type.is_own ? "own dyn " : "dyn ") + name +
                (args.empty() ? "" : "[" + join(args) + "]");
        } else if constexpr (std::is_same_v<T, OptionTypeSem>) {
            return "Option[" + inner(type.inner) + "]";
        } else if constexpr (std::is_same_v<T, KeyTypeSem>) {
            return "Key[" + inner(type.payload) + "]";
        } else if constexpr (std::is_same_v<T, ResultTypeSem>) {
            return "Result[" + inner(type.ok) + "," + inner(type.err) + "]";
        } else if constexpr (std::is_same_v<T, ErrorUnionTypeSem>) {
            std::vector<std::string> members;
            for (auto member : type.members) members.push_back(inner(member));
            std::ranges::sort(members);
            return join(members, "|");
        } else if constexpr (std::is_same_v<T, FnTypeSem>) {
            std::vector<std::string> params;
            for (auto param : type.params) params.push_back(inner(param));
            return effect_annotations(type.effects) + "fn(" + join(params) + ")->" + inner(type.ret);
        }
        return types.to_string(id);
    }, types.get(id).kind);
}

std::vector<std::string> type_params(const AstContext& ast, const std::vector<TypeParam>& params) {
    std::vector<std::string> items;
    for (const auto& param : params) {
        if (param.const_type.valid()) {
            items.push_back("const " + param.name + ":" + source_type(ast, param.const_type));
            continue;
        }
        std::vector<std::string> bounds;
        for (auto bound : param.bounds) bounds.push_back(source_type(ast, bound));
        items.push_back(param.name + (bounds.empty() ? "" : ":" + join(bounds, "+")));
    }
    return items;
}

void set_effects(BmetaFnContract& fn, uint8_t effects, bool may_suspend) {
    fn.effect_mask = effects;
    fn.is_pure = effects & Pure;
    fn.is_no_alloc = effects & NoAlloc;
    fn.is_may_suspend = may_suspend;
}

std::vector<BmetaAnnotation> explicit_annotations(const std::vector<Annotation>& annotations) {
    static constexpr std::string_view encoded[] = {
        "pure", "no_alloc", "no_suspend", "effects_of", "deprecated", "must_use",
        "repr", "align", "annotation", "unique", "view"
    };
    std::vector<BmetaAnnotation> result;
    for (const auto& annotation : annotations) {
        if (std::ranges::find(encoded, annotation.name) != std::end(encoded)) continue;
        BmetaAnnotation contract{annotation.name, {}};
        const SourceFile source("<metadata annotation>", join(annotation.args));
        DiagEngine diagnostics;
        for (const auto& token : Lexer(source, diagnostics).tokenize()) {
            if (token.kind == TokenKind::Eof || token.kind == TokenKind::Semi ||
                token.kind == TokenKind::DocComment) continue;
            const auto text = source.slice(token.span());
            if (token.kind == TokenKind::CharLit) {
                if (const auto value = decode_character_literal(text)) {
                    contract.args.push_back(char_scalar(*value));
                    continue;
                }
            }
            contract.args.emplace_back(text);
        }
        result.push_back(std::move(contract));
    }
    return result;
}

std::string render_annotations(const std::vector<BmetaAnnotation>& annotations) {
    if (annotations.empty()) return {};
    std::vector<std::string> records;
    for (const auto& item : annotations)
        records.push_back("{\"name\":" + quote(item.name) + ",\"args\":" + strings(item.args) + "}");
    return ",\"annotations\":" + array(records);
}

std::vector<BmetaAnnotation> parse_annotations(const Json& item) {
    std::vector<BmetaAnnotation> records;
    for (const auto& entry : item.at("annotations").items()) {
        BmetaAnnotation annotation{entry.at("name").text(), {}};
        for (const auto& arg : entry.at("args").items()) annotation.args.push_back(arg.text());
        records.push_back(std::move(annotation));
    }
    return records;
}

BmetaFnContract signature(const AstContext& ast, const TypePool& types, const FnDecl& fn,
                          std::string name, const FnSymbol* symbol) {
    BmetaFnContract result;
    result.name = std::move(name);
    result.lifecycle = lifecycle_annotations(ast, fn.annotations);
    result.annotations = explicit_annotations(fn.annotations);
    if (fn.is_extern) result.extern_abi = fn.extern_abi;
    result.is_comptime = fn.is_comptime;
    for (const auto& annotation : fn.annotations) {
        if (annotation.name != "effects_of") continue;
        for (const auto& arg : annotation.arguments) {
            if (arg.value.valid()) result.effects_of.push_back(source_scalar(ast, arg.value));
        }
    }
    if (!result.effects_of.empty()) {
        for (const auto& param : fn.params) result.param_names.push_back(param.name);
    }
    result.receiver = !fn.params.empty() && fn.params.front().name == "self";
    const auto effects = effect_mask(fn.annotations);
    set_effects(result, effects, !(effects & NoSuspend));
    result.type_params = type_params(ast, fn.type_params);
    result.ret_type = symbol ? semantic_type(types, symbol->ret_type, true) : source_type(ast, fn.ret_type);
    for (size_t i = 0; i < fn.params.size(); ++i) {
        const auto& param = fn.params[i];
        result.param_types.push_back(symbol ? semantic_type(types, symbol->param_types[i], true)
            : param.name == "self" && !param.type.valid() ? "Self" : source_type(ast, param.type));
        result.param_mut.push_back(param.is_mut);
        result.param_move.push_back(param.is_move || param.is_own);
    }
    return result;
}

// Trait slot order is a declaration property, including methods whose
// associated types will be substituted when a dyn value is instantiated.
bool contains_bare_self(const AstContext& ast, TypeId id) {
    if (!id.valid()) return false;
    const auto has_self = [&](TypeId child) { return contains_bare_self(ast, child); };
    return std::visit([&](const auto& type) {
        using T = std::decay_t<decltype(type)>;
        if constexpr (std::is_same_v<T, NamedType>) {
            return (type.path.size() == 1 && type.path.front() == "Self") ||
                std::ranges::any_of(type.type_args, has_self);
        } else if constexpr (std::is_same_v<T, RefType>) {
            return has_self(type.inner);
        } else if constexpr (std::is_same_v<T, DynType>) {
            return has_self(type.trait_type);
        } else if constexpr (std::is_same_v<T, SliceType>) {
            return has_self(type.elem);
        } else if constexpr (std::is_same_v<T, FixedArrayType>) {
            return has_self(type.element);
        } else if constexpr (std::is_same_v<T, AssociatedArgumentType>) {
            return has_self(type.value);
        } else if constexpr (std::is_same_v<T, UnionType>) {
            return std::ranges::any_of(type.members, has_self);
        } else if constexpr (std::is_same_v<T, FnType>) {
            return has_self(type.ret) || std::ranges::any_of(type.params, has_self);
        }
        return false;
    }, ast.types.get(id.index).kind);
}

bool has_trait_slot(const AstContext& ast, const FnDecl& method) {
    if (!method.type_params.empty() || method.params.empty()) return false;
    const auto& receiver = method.params.front();
    if (receiver.name != "self" || receiver.is_move || receiver.is_own || receiver.type.valid()) return false;
    return !contains_bare_self(ast, method.ret_type) &&
        std::none_of(method.params.begin() + 1, method.params.end(),
            [&](const Param& param) { return contains_bare_self(ast, param.type); });
}

std::string render(const LifecycleAnnotations& annotations) {
    std::string out;
    if (annotations.must_use) out += ",\"must_use\":" + quote(*annotations.must_use);
    if (const auto& deprecated = annotations.deprecated) {
        std::vector<std::string> fields;
        if (deprecated->note) fields.push_back("\"note\":" + quote(*deprecated->note));
        if (deprecated->replacement) fields.push_back("\"replace_with\":" + quote(*deprecated->replacement));
        if (deprecated->since) fields.push_back("\"since\":" + quote(*deprecated->since));
        out += ",\"deprecated\":{" + join(fields) + "}";
    }
    return out;
}

std::string render_layout_field(const BmetaField& field) {
    std::string text = "{\"name\":" + quote(field.name) + ",\"type\":" + quote(field.type) +
        ",\"public\":" + boolean(field.is_public);
    if (field.align) text += ",\"align\":" + std::to_string(field.align);
    if (!field.default_source.empty()) text += ",\"default\":" + quote(field.default_source);
    return text + "}";
}

std::string render_layout(const BmetaNominal& nominal) {
    std::string result = render(nominal.lifecycle);
    if (!nominal.repr.empty()) result += ",\"repr\":" + quote(nominal.repr);
    if (nominal.align) result += ",\"align\":" + std::to_string(nominal.align);
    const auto* fields = nominal.annotation_schema ? &nominal.annotation_schema->fields : &nominal.layout;
    if (nominal.annotation_schema || !fields->empty()) {
        std::vector<std::string> entries;
        for (const auto& field : *fields) entries.push_back(render_layout_field(field));
        if (const auto& schema = nominal.annotation_schema) {
            result += ",\"annotation_schema\":{\"fields\":" + array(entries) +
                ",\"repeatable\":" + boolean(schema->repeatable) + ",\"targets\":" + strings(schema->targets) + "}";
        } else {
            result += ",\"layout\":" + array(entries);
        }
    }
    return result;
}

std::string render(const BmetaFnContract& fn, bool trait_member = false) {
    return "{\"name\":" + quote(fn.name) +
        ",\"pure\":" + boolean(fn.is_pure) + ",\"no_alloc\":" + boolean(fn.is_no_alloc) +
        ",\"no_suspend\":" + boolean(fn.effect_mask & NoSuspend) + ",\"may_suspend\":" + boolean(fn.is_may_suspend) +
        ",\"effect_mask\":" + std::to_string(fn.effect_mask) + ",\"receiver\":" + boolean(fn.receiver) +
        ",\"type_params\":" + strings(fn.type_params) + ",\"params\":" + strings(fn.param_types) +
        ",\"param_mut\":" + flags(fn.param_mut) + ",\"param_move\":" + flags(fn.param_move) +
        ",\"ret\":" + quote(fn.ret_type) +
        (fn.extern_abi.empty() ? "" : ",\"extern_abi\":" + quote(fn.extern_abi)) +
        render(fn.lifecycle) +
        (fn.effects_of.empty() ? "" : ",\"effects_of\":" + strings(fn.effects_of) +
            ",\"param_names\":" + strings(fn.param_names)) +
        (fn.is_comptime ? ",\"comptime\":true" : "") + render_annotations(fn.annotations) +
        (trait_member ? ",\"slot\":" + std::to_string(fn.slot) : "") + "}";
}

std::string render(const BmetaNominal& type) {
    const auto prefix = "{\"name\":" + quote(type.name) +
        (type.is_enum ? "" : ",\"repr_c\":" + boolean(type.is_repr_c)) +
        ",\"owner\":" + quote(type.owner) + ",\"unique\":" + boolean(type.is_unique) +
        ",\"view\":" + boolean(type.is_view) + ",\"type_params\":" + strings(type.type_params);
    if (type.is_enum) {
        std::vector<std::string> names;
        std::vector<std::string> payloads;
        for (const auto& variant : type.variants) {
            names.push_back(variant.name);
            payloads.push_back(quote(variant.name) + ":" + strings(variant.payload));
        }
        return prefix + ",\"variants\":" + strings(names) + ",\"variant_payloads\":{" + join(payloads) + "}" + render_layout(type) + render_annotations(type.annotations) + "}";
    }
    const auto render_field = [](const BmetaField& field) {
        std::string text = "{" + (field.name.empty() ? "" : "\"name\":" + quote(field.name) + ",") +
            "\"type\":" + quote(field.type);
        if (!field.default_source.empty()) text += ",\"default\":" + quote(field.default_source);
        return text + render_annotations(field.annotations) + "}";
    };
    std::vector<std::string> fields;
    for (const auto& field : type.fields) fields.push_back(render_field(field));
    return prefix + ",\"has_private_fields\":" + boolean(type.has_private_fields) +
        ",\"layout_fingerprint\":" + quote(type.layout_fingerprint) + ",\"pub_fields\":" + array(fields) + render_layout(type) + render_annotations(type.annotations) + "}";
}

std::string render(const BmetaTrait& trait) {
    std::vector<std::string> methods;
    std::vector<std::string> associated;
    for (const auto& method : trait.methods) methods.push_back(render(method, true));
    for (const auto& type : trait.associated) {
        associated.push_back("{\"name\":" + quote(type.name) +
            (type.type.empty() ? "" : ",\"bound\":" + quote(type.type)) + "}");
    }
    return "{\"name\":" + quote(trait.name) + ",\"owner\":" + quote(trait.owner) +
        ",\"associated_types\":" + array(associated) + ",\"methods\":" + array(methods) +
        (trait.supertraits.empty() ? "" : ",\"supertraits\":" + strings(trait.supertraits)) +
        (trait.type_params.empty() ? "" : ",\"type_params\":" + strings(trait.type_params)) +
        render_annotations(trait.annotations) + "}";
}

std::string string_source(std::string_view text) {
    std::string result = "\"";
    for (const auto byte : text) {
        switch (byte) {
            case '\n': result += "\\n"; break;
            case '\r': result += "\\r"; break;
            case '\t': result += "\\t"; break;
            case '"': result += "\\\""; break;
            case '\\': result += "\\\\"; break;
            case '\0': result += "\\0"; break;
            default: result += byte; break;
        }
    }
    return result + '"';
}

// Convert the binary significand to its exact decimal value. Both stages
// use the same spelling, independent of libc formatting and locale.
std::string float_source(double value) {
    const bool negative = std::signbit(value);
    if (value == 0.0) return negative ? "-0.0" : "0.0";
    const double magnitude = std::abs(value);
    int exponent = std::ilogb(magnitude) - 52;
    auto mantissa = static_cast<uint64_t>(std::scalbn(magnitude, -exponent));
    while (exponent < 0 && mantissa % 2 == 0) {
        mantissa /= 2;
        ++exponent;
    }
    std::string digits = std::to_string(mantissa);
    const int factor = exponent < 0 ? 5 : 2;
    for (int i = 0; i < std::abs(exponent); ++i) {
        int carry = 0;
        for (auto digit = digits.rbegin(); digit != digits.rend(); ++digit) {
            const auto n = (*digit - '0') * factor + carry;
            *digit = static_cast<char>('0' + n % 10);
            carry = n / 10;
        }
        if (carry) digits.insert(digits.begin(), static_cast<char>('0' + carry));
    }
    const auto fraction = static_cast<size_t>(std::max(0, -exponent));
    if (fraction == 0) {
        digits += ".0";
    } else {
        if (digits.size() <= fraction) digits.insert(0, fraction + 1 - digits.size(), '0');
        digits.insert(digits.size() - fraction, 1, '.');
    }
    return negative ? "-" + digits : digits;
}

std::string scalar_literal(const ConstantValue& value, std::string_view type = {}) {
    if (const auto* number = std::get_if<int64_t>(&value)) {
        if (type == "char") return char_scalar(static_cast<uint64_t>(*number));
        if (type.starts_with('u')) return std::to_string(static_cast<uint64_t>(*number));
        return std::to_string(*number);
    }
    if (const auto* number = std::get_if<double>(&value)) return float_source(*number);
    if (const auto* boolean = std::get_if<bool>(&value)) return *boolean ? "true" : "false";
    if (const auto* text = std::get_if<std::string>(&value)) return string_source(*text);
    return {};
}

std::string default_source(const SemaResult& sema, const FieldDecl& field) {
    const auto folded = sema.folded_field_defaults.find(field.default_value.index);
    if (folded == sema.folded_field_defaults.end()) return field.default_source;
    const auto literal = scalar_literal(folded->second);
    return literal.empty() ? field.default_source : literal;
}

std::vector<std::string> string_array(const Json& json) {
    std::vector<std::string> values;
    for (const auto& item : json.items()) {
        if (!std::holds_alternative<std::string>(item.value)) throw std::runtime_error("expected string in array");
        values.push_back(item.text());
    }
    return values;
}

std::vector<std::string> parameter_array(const Json& json) {
    std::vector<std::string> values;
    for (const auto& item : json.items()) {
        if (auto parameter = item.text(item.at("name").text()); !parameter.empty()) {
            values.push_back(std::move(parameter));
        } else {
            throw std::runtime_error("invalid type parameter");
        }
    }
    return values;
}

std::vector<bool> flag_array(const Json& json) {
    std::vector<bool> values;
    for (const auto& item : json.items()) values.push_back(item.flag());
    return values;
}

std::optional<std::string> optional_text(const Json& value) {
    if (const auto* string = std::get_if<std::string>(&value.value)) return *string;
    return std::nullopt;
}

LifecycleAnnotations parse_lifecycle(const Json& item) {
    LifecycleAnnotations result;
    result.must_use = optional_text(item.at("must_use"));
    if (const auto& deprecated = item.at("deprecated"); std::holds_alternative<Json::Object>(deprecated.value)) {
        result.deprecated = Deprecation{optional_text(deprecated.at("note")), optional_text(deprecated.at("replace_with")),
                                        optional_text(deprecated.at("since"))};
    }
    return result;
}

BmetaField parse_layout_field(const Json& item) {
    const auto name = item.at("name").text();
    const auto& visibility = item.at("public");
    return {name, item.at("type").text(), visibility.source.empty() ? !name.empty() : visibility.flag(),
        item.at("default").text(), item.at("align").number<unsigned>().value_or(0)};
}

bool valid_signature_record(const Json& item) {
    const auto& params = item.at("params");
    const auto& result = item.at("ret");
    const auto& effects = item.at("effect_mask");
    const auto& abi = item.at("extern_abi");
    if (!optional_text(item.at("name")) || item.at("name").text().empty() ||
        (!params.source.empty() && (!std::holds_alternative<Json::Array>(params.value) ||
            std::ranges::any_of(params.items(), [](const Json& type) { return !optional_text(type) || type.text().empty(); }))) ||
        (!result.source.empty() && (!optional_text(result) || result.text().empty())) ||
        (!effects.source.empty() && effects.number<unsigned>().value_or(8) > 7) ||
        (!abi.source.empty() && abi.text() != "c")) return false;
    const auto valid_flags = [&](const Json& field) {
        return field.source.empty() || (std::holds_alternative<Json::Array>(field.value) &&
            (field.items().empty() || field.items().size() == params.items().size()) &&
            std::ranges::all_of(field.items(), [](const Json& value) { return std::holds_alternative<bool>(value.value); }));
    };
    return valid_flags(item.at("param_mut")) && valid_flags(item.at("param_move"));
}

bool valid_slots(const std::vector<BmetaFnContract>& methods) {
    std::unordered_set<std::string> names;
    std::vector<int64_t> slots;
    for (const auto& method : methods) {
        if (method.name.empty() || !names.insert(method.name).second || method.slot < -1) return false;
        if (method.slot >= 0) slots.push_back(method.slot);
    }
    std::ranges::sort(slots);
    for (size_t i = 0; i < slots.size(); ++i)
        if (slots[i] != static_cast<int64_t>(i)) return false;
    return true;
}

BmetaFnContract parse_signature(const Json& item) {
    BmetaFnContract result;
    result.name = item.at("name").text();
    const auto mask = item.at("effect_mask").number<unsigned>();
    const unsigned legacy = (item.at("no_suspend").flag() ? NoSuspend : 0) |
        (item.at("no_alloc").flag() ? NoAlloc : 0) | (item.at("pure").flag() ? Pure : 0);
    set_effects(result, static_cast<uint8_t>(mask.value_or(legacy)),
        mask ? !(*mask & NoSuspend) : item.at("may_suspend").flag());
    result.receiver = item.at("receiver").flag();
    result.slot = item.at("slot").number<int64_t>().value_or(-1);
    result.ret_type = item.at("ret").text("void");
    result.type_params = parameter_array(item.at("type_params"));
    result.param_types = string_array(item.at("params"));
    result.param_mut = flag_array(item.at("param_mut"));
    result.param_move = flag_array(item.at("param_move"));
    result.lifecycle = parse_lifecycle(item);
    result.annotations = parse_annotations(item);
    result.is_comptime = item.at("comptime").flag();
    result.comptime_body = item.at("comptime_body").text();
    result.effects_of = string_array(item.at("effects_of"));
    result.param_names = string_array(item.at("param_names"));
    result.extern_abi = item.at("extern_abi").text();
    return result;
}

// The canonical header supplies the trait declarations and concrete type
// uses. Reconstruct local normalized vtables for readers of the structured
// API, which also accepts explicit vtable records in older archives.
void derive_local_dyn_contracts(BmetaSummary& summary) {
    if (summary.traits.empty() || !summary.dynamic_contracts.empty() ||
        summary.canonical_json.find("dyn ") == std::string::npos) return;
    AstContext ast;
    FileAst file;
    DiagEngine diagnostics;
    if (!BmetaReader::import(summary, ast, file, diagnostics)) return;
    const auto checked = Checker(ast, diagnostics).check(file);
    if (diagnostics.has_errors()) return;

    for (const auto& [type, methods] : checked.dynamic_methods) {
        BmetaDynContract contract{semantic_type(checked.types, type), {}};
        for (const auto& method : methods) {
            BmetaFnContract slot;
            slot.name = method.name;
            slot.slot = static_cast<int64_t>(contract.slots.size());
            slot.receiver = true;
            slot.param_types.push_back("Self");
            slot.param_mut.push_back(method.mut_receiver);
            for (const auto param : method.param_types)
                slot.param_types.push_back(semantic_type(checked.types, param));
            slot.param_mut.resize(slot.param_types.size(), false);
            slot.param_move.resize(slot.param_types.size(), false);
            slot.ret_type = semantic_type(checked.types, method.ret_type);
            set_effects(slot, method.effects, !(method.effects & NoSuspend));
            contract.slots.push_back(std::move(slot));
        }
        summary.dynamic_contracts.push_back(std::move(contract));
    }
    std::ranges::sort(summary.dynamic_contracts, {}, &BmetaDynContract::type);
}

}  // namespace

std::string content_hash(std::string_view bytes) { return sha256_hex(bytes); }

std::string spell_type(const AstContext& ast, TypeId type) { return source_type(ast, type); }

std::string spell_type(const TypePool& types, SemTypeId type) { return semantic_type(types, type); }

static std::string_view inline_mode(const BmetaAnnotation& annotation) {
    if (annotation.args.empty()) return "hint";
    if (annotation.args.size() == 1 ||
        (annotation.args.size() == 2 && annotation.args.front() == "."))
        return annotation.args.back();
    return {};
}

bool BmetaFnContract::can_inline_accessor(size_t kir_ops, bool public_layout_only) const {
    return kir_ops <= 16 && public_layout_only &&
        std::ranges::any_of(annotations, [](const auto& annotation) {
            if (annotation.name != "inline") return false;
            const auto mode = inline_mode(annotation);
            return mode == "always" || mode == "hint";
        });
}

BmetaSummary BmetaEmitter::emit(const FileAst& file, const AstContext& ast, const SemaResult& sema) {
    BmetaSummary out;
    out.package_name = join(file.package_path, ".");
    for (const auto& source : ast.source_imports) {
        if (source.package_path != file.package_path) continue;
        for (const auto& import : source.imports) {
            if (import.is_lazy) out.lazy_imports.push_back(join(import.path, "."));
        }
    }
    std::ranges::sort(out.lazy_imports);
    out.lazy_imports.erase(std::unique(out.lazy_imports.begin(), out.lazy_imports.end()), out.lazy_imports.end());
    for (const auto id : file.decls) {
        const auto& node = ast.decls.get(id.index);
        if (node.package_name != out.package_name) continue;
        if (const auto* decl = std::get_if<StructDecl>(&node.kind); decl && decl->is_pub) {
            BmetaNominal type;
            type.name = decl->name;
            type.owner = node.package_name;
            type.type_params = type_params(ast, decl->type_params);
            type.is_unique = std::ranges::any_of(decl->annotations, [](const auto& a) { return a.name == "unique"; });
            type.is_view = std::ranges::any_of(decl->annotations, [](const auto& a) { return a.name == "view"; });
            const auto repr = representation(ast, decl->annotations);
            type.is_repr_c = repr == "c";
            if (!type.is_repr_c) type.repr = repr;
            type.align = explicit_alignment(ast, decl->annotations);
            type.lifecycle = lifecycle_annotations(ast, decl->annotations);
            type.annotations = explicit_annotations(decl->annotations);
            if (const auto* schema = find_annotation(decl->annotations, "annotation")) {
                type.annotation_schema.emplace();
                auto& output = *type.annotation_schema;
                if (const auto* arg = annotation_argument(ast, *schema, "repeatable")) {
                    if (const auto* flag = std::get_if<BoolExpr>(&arg->kind)) output.repeatable = flag->value;
                }
                if (const auto* arg = annotation_argument(ast, *schema, "targets")) {
                    if (const auto* list = std::get_if<ArrayLitExpr>(&arg->kind)) {
                        for (auto item : list->elems) output.targets.emplace_back(annotation_word(&ast.exprs.get(item.index)));
                    } else output.targets.emplace_back(annotation_word(arg));
                }
                std::ranges::sort(output.targets);
            }
            const auto tid = sema.symbols.lookup_type(qualified(type.owner, type.name));
            const auto* resolved = tid && decl->type_params.empty()
                ? std::get_if<StructTypeSem>(&sema.types.get(*tid).kind) : nullptr;
            if (resolved) type.is_unique = sema.types.is_unique(*tid);
            std::vector<std::string> layout;
            const bool emit_layout = type.align || !type.repr.empty() || std::ranges::any_of(decl->fields, [](const auto& field) {
                return find_annotation(field.annotations, "align") != nullptr;
            });
            for (size_t i = 0; i < decl->fields.size(); ++i) {
                const auto& field = decl->fields[i];
                auto field_type = resolved ? semantic_type(sema.types, resolved->fields[i].type, true)
                                           : source_type(ast, field.type);
                layout.push_back(field_type);
                const auto alignment = explicit_alignment(ast, field.annotations);
                const auto field_default = default_source(sema, field);
                if (type.annotation_schema) {
                    type.annotation_schema->fields.push_back({field.name, field_type, field.is_pub, field_default, alignment});
                } else if (emit_layout) {
                    type.layout.push_back({field.is_pub ? field.name : "", field_type, field.is_pub,
                                           field.is_pub ? field_default : std::string{}, alignment});
                }
                if (field.is_pub) {
                    type.fields.push_back({field.name, std::move(field_type), true, field_default, 0,
                                           explicit_annotations(field.annotations)});
                }
                else type.has_private_fields = true;
            }
            type.layout_fingerprint = hex64(fingerprint(strings(layout)));
            out.nominals.push_back(std::move(type));
        } else if (const auto* decl = std::get_if<EnumDecl>(&node.kind); decl && decl->is_pub) {
            BmetaNominal type;
            type.name = decl->name;
            type.owner = node.package_name;
            type.is_enum = true;
            type.repr = representation(ast, decl->annotations);
            type.align = explicit_alignment(ast, decl->annotations);
            type.lifecycle = lifecycle_annotations(ast, decl->annotations);
            type.annotations = explicit_annotations(decl->annotations);
            type.type_params = type_params(ast, decl->type_params);
            const auto tid = sema.symbols.lookup_type(qualified(type.owner, type.name));
            const auto* resolved = tid ? std::get_if<EnumTypeSem>(&sema.types.get(*tid).kind) : nullptr;
            type.is_unique = tid ? sema.types.is_unique(*tid) :
                std::ranges::any_of(decl->annotations, [](const auto& a) { return a.name == "unique"; });
            for (size_t i = 0; i < decl->variants.size(); ++i) {
                const auto& variant = decl->variants[i];
                BmetaVariant item{variant.name, {}};
                if (resolved) {
                    for (auto payload : resolved->variants[i].payload_types) item.payload.push_back(semantic_type(sema.types, payload, true));
                } else {
                    for (auto payload : variant.tuple_fields) item.payload.push_back(source_type(ast, payload));
                    for (const auto& field : variant.struct_fields) item.payload.push_back(source_type(ast, field.type));
                }
                type.variants.push_back(std::move(item));
            }
            out.nominals.push_back(std::move(type));
        } else if (const auto* decl = std::get_if<TypeAliasDecl>(&node.kind); decl && decl->is_pub) {
            const auto tid = sema.symbols.lookup_type(qualified(node.package_name, decl->name));
            out.aliases.push_back({decl->name, tid && decl->type_params.empty() ? semantic_type(sema.types, *tid, true)
                                                                            : source_type(ast, decl->target),
                                   type_params(ast, decl->type_params)});
        } else if (const auto* decl = std::get_if<TraitDecl>(&node.kind); decl && decl->is_pub) {
            BmetaTrait trait{decl->name, node.package_name, {}, {}};
            trait.type_params = type_params(ast, decl->type_params);
            trait.annotations = explicit_annotations(decl->annotations);
            for (auto bound : decl->supertraits) trait.supertraits.push_back(source_type(ast, bound));
            int64_t next_slot = 0;
            for (const auto& assoc : decl->associated_types) {
                trait.associated.push_back({assoc.name, assoc.bound.valid() ? source_type(ast, assoc.bound) : ""});
            }
            for (const auto method : decl->methods) {
                const auto& fn = std::get<FnDecl>(ast.decls.get(method.index).kind);
                auto contract = signature(ast, sema.types, fn, fn.name, nullptr);
                if (has_trait_slot(ast, fn)) contract.slot = next_slot++;
                trait.methods.push_back(std::move(contract));
            }
            std::ranges::sort(trait.associated, {}, &BmetaField::name);
            std::ranges::sort(trait.methods, {}, &BmetaFnContract::name);
            out.traits.push_back(std::move(trait));
        } else if (const auto* decl = std::get_if<FnDecl>(&node.kind); decl && decl->is_pub && !decl->from_metadata) {
            const auto* symbol = decl->type_params.empty() ? sema.symbols.lookup_fn(decl->name) : nullptr;
            out.pub_fns.push_back(signature(ast, sema.types, *decl, decl->name, symbol));
        } else if (const auto* decl = std::get_if<ImplDecl>(&node.kind); decl && !decl->trait_type.valid()) {
            const auto owner = source_type(ast, decl->target_type);
            for (const auto id : decl->methods) {
                const auto& fn = std::get<FnDecl>(ast.decls.get(id.index).kind);
                if (!fn.is_pub || fn.from_metadata) continue;
                const auto* symbol = decl->type_params.empty() && fn.type_params.empty()
                    ? sema.symbols.lookup_fn(owner + "__" + fn.name) : nullptr;
                auto method = signature(ast, sema.types, fn, owner + "." + fn.name, symbol);
                if (!decl->type_params.empty()) method.type_params = type_params(ast, decl->type_params);
                out.methods.push_back(std::move(method));
            }
        } else if (const auto* decl = std::get_if<GlobalDecl>(&node.kind); decl && decl->is_pub) {
            const auto name = qualified(node.package_name, decl->binding.name);
            if (auto type = sema.global_keys.find(name); type != sema.global_keys.end()) {
                const auto& key = *sema.types.key(type->second);
                out.keys.push_back({decl->binding.name, node.package_name, key.nominal_id,
                    semantic_type(sema.types, key.payload, true)});
            } else if (decl->is_const && decl->binding.init.valid()) {
                const auto& initializer = ast.exprs.get(decl->binding.init.index).kind;
                if (const auto* folded = std::get_if<ConstantExpr>(&initializer)) {
                    const auto type = semantic_type(sema.types, sema.type_of(decl->binding.init));
                    const auto value = scalar_literal(folded->value, type);
                    if (!value.empty()) out.constants.push_back({decl->binding.name, type, value});
                }
            }
        }
    }
    for (const auto& impl : sema.impl_heads) if (impl.owner == out.package_name) out.impls.push_back(impl);
    std::ranges::sort(out.aliases, {}, &BmetaAlias::name);
    std::ranges::sort(out.nominals, {}, &BmetaNominal::name);
    std::ranges::sort(out.traits, {}, &BmetaTrait::name);
    std::ranges::sort(out.pub_fns, {}, &BmetaFnContract::name);
    std::ranges::sort(out.methods, {}, &BmetaFnContract::name);
    std::ranges::sort(out.keys, {}, &BmetaKey::name);
    std::ranges::sort(out.constants, {}, &BmetaConstant::name);
    std::ranges::sort(out.impls, [](const auto& left, const auto& right) {
        return std::tie(left.trait, left.receiver) < std::tie(right.trait, right.receiver);
    });

    std::vector<std::string> aliases, structs, enums, traits, methods, functions, impls, keys;
    for (const auto& alias : out.aliases) {
        aliases.push_back("{\"name\":" + quote(alias.name) + ",\"type_params\":" + strings(alias.type_params) +
                          ",\"target\":" + quote(alias.target) + "}");
    }
    for (const auto& type : out.nominals) (type.is_enum ? enums : structs).push_back(render(type));
    for (const auto& trait : out.traits) traits.push_back(render(trait));
    for (const auto& method : out.methods) methods.push_back(render(method));
    for (const auto& function : out.pub_fns) functions.push_back(render(function));
    for (const auto& impl : out.impls) {
        impls.push_back("{\"name\":" + quote("impl " + impl.trait + " for " + impl.receiver) +
            ",\"trait\":" + quote(impl.trait) + ",\"type\":" + quote(impl.receiver) + "}");
    }
    for (const auto& key : out.keys) {
        keys.push_back("{\"name\":" + quote(key.name) + ",\"owner\":" + quote(key.owner) +
            ",\"id\":" + std::to_string(key.nominal_id) + ",\"payload\":" + quote(key.payload) + "}");
    }
    std::string constants_extension;
    if (!out.constants.empty()) {
        std::vector<std::string> constants;
        for (const auto& item : out.constants) {
            constants.push_back("{\"name\":" + quote(item.name) + ",\"type\":" + quote(item.type) +
                                ",\"value\":" + quote(item.value) + "}");
        }
        constants_extension = ",\"consts\":" + array(constants);
    }
    std::string target_extension;
    if (std::ranges::any_of(out.nominals, [](const auto& nominal) {
        const auto aligned = [](const auto& field) { return field.align != 0; };
        return nominal.align != 0 || !nominal.repr.empty() || std::ranges::any_of(nominal.layout, aligned) ||
            (nominal.annotation_schema && std::ranges::any_of(nominal.annotation_schema->fields, aligned));
    })) {
        out.required_features.push_back("target_layout");
        out.target_layout = BmetaTargetLayout{std::string(native_target_os), std::string(native_target_arch),
            native_pointer_width};
        target_extension = ",\"target_layout\":{\"pointer_width\":" + std::to_string(native_pointer_width) +
            ",\"target_arch\":" + quote(native_target_arch) + ",\"target_os\":" + quote(native_target_os) + "}";
    }
    if (!out.required_features.empty())
        target_extension = ",\"required_features\":" + strings(out.required_features) + target_extension;
    const auto lazy_extension = out.lazy_imports.empty() ? "" : ",\"lazy_imports\":" + strings(out.lazy_imports);
    const std::string body = "{\"package\":" + quote(out.package_name) + ",\"aliases\":" + array(aliases) +
        ",\"structs\":" + array(structs) + ",\"enums\":" + array(enums) + ",\"traits\":" + array(traits) +
        ",\"methods\":" + array(methods) + ",\"fns\":" + array(functions) +
        ",\"impls\":" + array(impls) + ",\"keys\":" + array(keys) + constants_extension + lazy_extension + target_extension + "}";
    out.semantic_fingerprint = fingerprint(body);
    out.semantic_hash_hex = content_hash(body);
    const auto digest = quote(hex64(out.semantic_fingerprint));
    out.canonical_json = "{\"version\":1,\"fingerprint\":" + digest +
        ",\"semantic_fingerprint\":" + digest + ",\"summary\":" + body + "}\n";
    derive_local_dyn_contracts(out);
    return out;
}

bool BmetaReader::parse(std::string_view json, BmetaSummary& out, std::string& err) {
    try {
        const auto root = JsonReader(json).read();
        const auto& summary = root.at("summary");
        if (!std::holds_alternative<Json::Object>(summary.value)) throw std::runtime_error("missing summary object");
        auto digest = root.at("fingerprint").text(root.at("semantic_fingerprint").text());
        BmetaSummary result;
        const auto& version = root.at("version");
        result.unsupported_version = !version.source.empty() && version.number<unsigned>() != 1;
        const auto parsed = std::from_chars(digest.data(), digest.data() + digest.size(), result.semantic_fingerprint, 16);
        if (parsed.ec != std::errc{} || parsed.ptr != digest.data() + digest.size()) {
            throw std::runtime_error("missing or malformed fingerprint");
        }
        result.semantic_hash_hex = root.at("sha256").text();
        if (result.semantic_hash_hex.empty()) result.semantic_hash_hex = content_hash(summary.source);
        result.package_name = summary.at("package").text();
        for (const auto& path : summary.at("lazy_imports").items())
            result.lazy_imports.push_back(path.text());
        result.canonical_json = json;
        for (const auto* source : {&root, &summary}) {
            for (const auto* key : {"required_features", "required_extensions"}) {
                const auto& required = source->at(key);
                if (required.source.empty()) continue;
                if (!std::holds_alternative<Json::Array>(required.value)) result.invalid_features = true;
                else for (const auto& item : required.items()) {
                    if (const auto feature = optional_text(item)) result.required_features.push_back(*feature);
                    else result.invalid_features = true;
                }
            }
        }
        const auto& target = summary.at("target_layout").source.empty() ? root.at("target_layout") : summary.at("target_layout");
        if (!target.source.empty()) {
            const auto& os = target.at("target_os");
            const auto& arch = target.at("target_arch");
            const auto& width = target.at("pointer_width");
            result.target_layout = BmetaTargetLayout{optional_text(os), optional_text(arch), width.number<unsigned>(),
                !std::holds_alternative<Json::Object>(target.value)};
            auto& layout = *result.target_layout;
            layout.malformed |= (!os.source.empty() && !layout.os) || (!arch.source.empty() && !layout.arch) ||
                (!width.source.empty() && !layout.pointer_width);
        }
        for (const auto& item : summary.at("consts").items()) {
            result.constants.push_back({item.at("name").text(), item.at("type").text(), item.at("value").text()});
        }
        for (const auto& item : summary.at("aliases").items()) {
            result.aliases.push_back({item.at("name").text(), item.at("target").text(), parameter_array(item.at("type_params"))});
        }
        for (const bool is_enum : {false, true}) {
            for (const auto& item : summary.at(is_enum ? "enums" : "structs").items()) {
                BmetaNominal type;
                type.name = item.at("name").text();
                type.owner = item.at("owner").text(result.package_name);
                type.is_enum = is_enum;
                type.is_unique = item.at("unique").flag();
                type.is_view = item.at("view").flag();
                type.is_repr_c = item.at("repr_c").flag();
                type.has_private_fields = item.at("has_private_fields").flag();
                type.layout_fingerprint = item.at("layout_fingerprint").text();
                type.repr = item.at("repr").text();
                type.align = item.at("align").number<unsigned>().value_or(0);
                type.lifecycle = parse_lifecycle(item);
                type.annotations = parse_annotations(item);
                if (const auto& schema = item.at("annotation_schema"); !schema.source.empty()) {
                    BmetaAnnotationSchema parsed_schema;
                    parsed_schema.targets = string_array(schema.at("targets"));
                    parsed_schema.repeatable = schema.at("repeatable").flag();
                    for (const auto& field : schema.at("fields").items())
                        parsed_schema.fields.push_back(parse_layout_field(field));
                    type.annotation_schema = std::move(parsed_schema);
                }
                type.type_params = parameter_array(item.at("type_params"));
                for (const auto& field : item.at("pub_fields").items()) {
                    type.fields.push_back({field.at("name").text(), field.at("type").text(), true,
                                           field.at("default").text(), 0, parse_annotations(field)});
                }
                for (const auto& field : item.at("layout").items()) {
                    type.layout.push_back(parse_layout_field(field));
                }
                for (const auto& variant : string_array(item.at("variants"))) {
                    type.variants.push_back({variant, string_array(item.at("variant_payloads").at(variant))});
                }
                result.nominals.push_back(std::move(type));
            }
        }
        for (const auto& item : summary.at("traits").items()) {
            BmetaTrait trait{item.at("name").text(), item.at("owner").text(result.package_name), {}, {}};
            trait.supertraits = string_array(item.at("supertraits"));
            trait.annotations = parse_annotations(item);
            trait.type_params = parameter_array(item.at("type_params"));
            for (const auto& assoc : item.at("associated_types").items()) {
                trait.associated.push_back({assoc.at("name").text(), assoc.at("bound").text()});
            }
            for (const auto& method : item.at("methods").items()) {
                result.invalid_contract |= !valid_signature_record(method);
                auto signature = parse_signature(method);
                if (method.at("receiver").source.empty() && !signature.param_types.empty()) {
                    signature.receiver = signature.param_types.front() == "Self" ||
                        signature.param_types.front() == "dyn " + trait.name;
                }
                trait.methods.push_back(std::move(signature));
            }
            result.invalid_contract |= !valid_slots(trait.methods);
            result.traits.push_back(std::move(trait));
        }
        for (const auto& item : summary.at("fns").items()) {
            result.invalid_contract |= !valid_signature_record(item);
            result.pub_fns.push_back(parse_signature(item));
        }
        for (const auto& item : summary.at("methods").items()) {
            result.invalid_contract |= !valid_signature_record(item);
            result.methods.push_back(parse_signature(item));
        }
        const auto& dynamic = summary.at("dyn_contracts");
        result.invalid_contract |= !dynamic.source.empty() && !std::holds_alternative<Json::Array>(dynamic.value);
        std::unordered_set<std::string> dynamic_types;
        for (const auto& item : dynamic.items()) {
            BmetaDynContract contract{item.at("type").text(), {}};
            result.invalid_contract |= contract.type.empty() || !dynamic_types.insert(contract.type).second;
            for (const auto& slot : item.at("slots").items()) {
                result.invalid_contract |= !valid_signature_record(slot);
                auto sig = parse_signature(slot);
                result.invalid_contract |= !sig.receiver || sig.param_types.empty() ||
                    sig.param_types.front() != "Self" || sig.slot < 0;
                contract.slots.push_back(std::move(sig));
            }
            result.invalid_contract |= contract.slots.empty() || !valid_slots(contract.slots);
            std::ranges::sort(contract.slots, {}, &BmetaFnContract::slot);
            result.dynamic_contracts.push_back(std::move(contract));
        }
        for (const auto& item : summary.at("impls").items()) {
            const auto trait = item.at("trait").text();
            const auto receiver = item.at("type").text();
            if (trait.empty() || receiver.empty()) throw std::runtime_error("incomplete trait implementation head");
            result.impls.push_back({trait, receiver, item.at("owner").text(result.package_name)});
        }
        for (const auto& item : summary.at("keys").items()) {
            auto id = item.at("id").number<uint64_t>();
            if (!id) id = item.at("nominal_id").number<uint64_t>();
            result.keys.push_back({item.at("name").text(), item.at("owner").text(result.package_name), id.value_or(0),
                item.at("payload").text(item.at("payload_type").text())});
        }
        if (dynamic.source.empty()) derive_local_dyn_contracts(result);
        err.clear();
        out = std::move(result);
        return true;
    } catch (const std::runtime_error& ex) {
        err = "invalid .bmeta: " + std::string(ex.what());
        return false;
    }
}

bool BmetaReader::import(const BmetaSummary& summary, AstContext& ast, FileAst& file, DiagEngine& diag) {
    if (summary.unsupported_version) {
        diag.error("E0890", {}, "unsupported metadata version");
        return false;
    }
    if (summary.invalid_features) {
        diag.error("E0890", {}, "invalid required metadata extensions list");
        return false;
    }
    for (const auto& feature : summary.required_features) {
        if (feature != "target_layout" && feature != "annotations" && feature != "comptime" &&
            feature != "const_generics" && feature != "dyn_trait") {
            diag.error("E0890", {}, "unsupported required metadata extension `" + feature + "`");
            return false;
        }
    }
    if (const auto& layout = summary.target_layout; layout && (layout->malformed ||
        (layout->os && *layout->os != native_target_os) || (layout->arch && *layout->arch != native_target_arch) ||
        (layout->pointer_width && *layout->pointer_width != native_pointer_width))) {
        diag.error("E0891", {}, "imported metadata uses an incompatible target layout");
        return false;
    }
    if (summary.invalid_contract) {
        diag.error("E0891", {}, "imported metadata contains an incompatible signature or dynamic slot table");
        return false;
    }
    const auto parse_expression = [&](const std::string& spelling) {
        SourceFile source(".bmeta expression", spelling);
        auto tokens = Lexer(source, diag).tokenize();
        return Parser(source, tokens, ast, diag).parse_expression_fragment();
    };
    const auto add_string = [&](Annotation& annotation, std::string name, const std::string& value) {
        annotation.arguments.push_back({std::move(name), ast.add_expr({{}, ConstantExpr{value}})});
    };
    const auto add_lifecycle = [&](std::vector<Annotation>& annotations, const LifecycleAnnotations& value) {
        if (value.must_use) {
            Annotation annotation{{}, "must_use", {}};
            add_string(annotation, {}, *value.must_use);
            annotations.push_back(std::move(annotation));
        }
        if (const auto& deprecated = value.deprecated) {
            Annotation annotation{{}, "deprecated", {}};
            if (deprecated->note) add_string(annotation, "note", *deprecated->note);
            if (deprecated->replacement) add_string(annotation, "replace_with", *deprecated->replacement);
            if (deprecated->since) add_string(annotation, "since", *deprecated->since);
            annotations.push_back(std::move(annotation));
        }
    };
    const auto parse_type = [&](std::string spelling) {
        if (spelling.starts_with("heap[") && spelling.ends_with(']')) {
            spelling = "ref " + spelling.substr(5, spelling.size() - 6);
        } else if (spelling.starts_with("new ")) {
            spelling.replace(0, 4, "ref ");
        }
        SourceFile source(".bmeta type", std::move(spelling));
        DiagEngine parsed;
        auto tokens = Lexer(source, parsed).tokenize();
        const auto type = parse_ffi_type(source, std::move(tokens), ast, parsed);
        if (parsed.has_errors()) diag.error("E0891", {}, "incompatible imported type: " + std::string(source.text()));
        return type;
    };
    const auto params = [&](const std::vector<std::string>& list) {
        std::vector<TypeParam> result;
        for (const auto& param : list) {
            const auto split = param.find(':');
            TypeParam item{{}, param.substr(0, split), {}};
            if (split != std::string::npos && param.starts_with("const ")) {
                item.name.erase(0, 6);
                item.const_type = parse_type(param.substr(split + 1));
            } else if (split != std::string::npos) {
                auto start = split + 1;
                while (start < param.size()) {
                    const auto end = param.find('+', start);
                    item.bounds.push_back(parse_type(param.substr(start, end - start)));
                    if (end == std::string::npos) break;
                    start = end + 1;
                }
            }
            result.push_back(std::move(item));
        }
        return result;
    };
    const auto function = [&](const BmetaFnContract& contract, std::string name, bool trait_member) {
        FnDecl fn;
        fn.name = std::move(name);
        fn.is_pub = true;
        fn.is_extern = !trait_member;
        fn.from_metadata = true;
        fn.extern_abi = contract.extern_abi;
        fn.is_comptime = contract.is_comptime;
        fn.comptime_source = contract.comptime_body;
        if (fn.is_comptime && !fn.comptime_source.empty()) {
            fn.body = parse_expression(fn.comptime_source);
            if (!std::holds_alternative<BlockExpr>(ast.exprs.get(fn.body.index).kind))
                diag.error("E0151", {}, "comptime metadata must contain a function body");
            else fn.is_extern = false;
        }
        add_lifecycle(fn.annotations, contract.lifecycle);
        if (contract.effect_mask & Pure) fn.annotations.push_back({{}, "pure", {}});
        if (contract.effect_mask & NoAlloc) fn.annotations.push_back({{}, "no_alloc", {}});
        if (contract.effect_mask & NoSuspend) fn.annotations.push_back({{}, "no_suspend", {}});
        for (const auto& annotation : contract.annotations) {
            if (annotation.name != "inline") continue;
            const auto mode = inline_mode(annotation);
            if (mode != "hint" && mode != "always" && mode != "never") continue;
            Annotation restored{{}, "inline", {}};
            if (!annotation.args.empty()) {
                restored.args.push_back(join(annotation.args, ""));
                restored.arguments.push_back({{}, ast.add_expr({{}, InferredVariantExpr{std::string(mode)}})});
            }
            fn.annotations.push_back(std::move(restored));
        }
        for (const auto& effect_param : contract.effects_of) {
            Annotation annotation{{}, "effects_of", {effect_param}};
            annotation.arguments.push_back({{}, parse_expression(effect_param)});
            fn.annotations.push_back(std::move(annotation));
        }
        fn.type_params = params(contract.type_params);
        fn.ret_type = parse_type(contract.ret_type);
        for (size_t i = 0; i < contract.param_types.size(); ++i) {
            const bool self = i == 0 && contract.receiver;
            Param param;
            param.name = self ? "self" : i < contract.param_names.size() ? contract.param_names[i] : "p" + std::to_string(i);
            param.is_move = i < contract.param_move.size() && contract.param_move[i];
            param.is_mut = i < contract.param_mut.size() && contract.param_mut[i];
            if (!self) param.type = parse_type(contract.param_types[i]);
            fn.params.push_back(std::move(param));
        }
        return fn;
    };
    const auto append = [&](auto decl, const std::string& owner) {
        file.decls.push_back(ast.add_decl(DeclNode{{}, std::move(decl), {}, owner}));
    };

    for (const auto& alias : summary.aliases) {
        TypeAliasDecl decl;
        decl.name = alias.name;
        decl.is_pub = true;
        decl.type_params = params(alias.type_params);
        decl.target = parse_type(alias.target);
        append(std::move(decl), summary.package_name);
    }
    for (const auto& type : summary.nominals) {
        std::vector<Annotation> annotations;
        if (type.is_unique) annotations.push_back({{}, "unique", {}});
        if (type.is_view) annotations.push_back({{}, "view", {}});
        if (type.is_repr_c || !type.repr.empty()) annotations.push_back({{}, "repr", {type.is_repr_c ? "c" : type.repr}});
        if (type.align) {
            const auto text = std::to_string(type.align);
            annotations.push_back({{}, "align", {text}, {{{}, ast.add_expr({{}, IntExpr{text}})}}});
        }
        add_lifecycle(annotations, type.lifecycle);
        if (const auto& schema = type.annotation_schema) {
            ArrayLitExpr targets;
            for (const auto& target : schema->targets)
                targets.elems.push_back(ast.add_expr({{}, InferredVariantExpr{target}}));
            annotations.push_back({{}, "annotation", {}, {
                {"targets", ast.add_expr({{}, std::move(targets)})},
                {"repeatable", ast.add_expr({{}, BoolExpr{schema->repeatable}})},
            }});
        }
        if (type.is_enum) {
            EnumDecl decl;
            decl.name = type.name;
            decl.is_pub = true;
            decl.annotations = std::move(annotations);
            decl.type_params = params(type.type_params);
            for (const auto& variant : type.variants) {
                EnumVariant item;
                item.name = variant.name;
                for (const auto& payload : variant.payload) item.tuple_fields.push_back(parse_type(payload));
                decl.variants.push_back(std::move(item));
            }
            append(std::move(decl), type.owner);
        } else {
            StructDecl decl;
            decl.name = type.name;
            decl.is_pub = true;
            decl.annotations = std::move(annotations);
            decl.type_params = params(type.type_params);
            const auto& fields = type.annotation_schema ? type.annotation_schema->fields :
                type.layout.empty() ? type.fields : type.layout;
            for (size_t i = 0; i < fields.size(); ++i) {
                const auto& field = fields[i];
                FieldDecl item;
                item.is_pub = field.is_public && !field.name.empty();
                item.name = !field.name.empty() ? field.name : "__bmeta_private_" + std::to_string(i);
                item.type = parse_type(field.type);
                if (field.align) {
                    const auto text = std::to_string(field.align);
                    item.annotations.push_back({{}, "align", {text}, {{{}, ast.add_expr({{}, IntExpr{text}})}}});
                }
                if (!field.default_source.empty()) {
                    item.default_source = field.default_source;
                    item.default_value = parse_expression(field.default_source);
                }
                decl.fields.push_back(std::move(item));
            }
            if (!type.annotation_schema && type.layout.empty() && type.has_private_fields) {
                FieldDecl placeholder;
                placeholder.name = "__bmeta_private";
                placeholder.type = parse_type("i64");
                decl.fields.push_back(std::move(placeholder));
            }
            append(std::move(decl), type.owner);
        }
    }
    for (const auto& trait : summary.traits) {
        TraitDecl decl;
        decl.name = trait.name;
        decl.is_pub = true;
        decl.type_params = params(trait.type_params);
        for (const auto& bound : trait.supertraits) decl.supertraits.push_back(parse_type(bound));
        for (const auto& assoc : trait.associated) {
            decl.associated_types.push_back({assoc.name, {}, assoc.type.empty() ? TypeId{} : parse_type(assoc.type), {}});
        }
        auto methods = trait.methods;
        std::stable_sort(methods.begin(), methods.end(), [](const auto& a, const auto& b) { return a.slot < b.slot; });
        for (const auto& method : methods) {
            decl.methods.push_back(ast.add_decl(DeclNode{{}, function(method, method.name, true), {}, trait.owner}));
        }
        append(std::move(decl), trait.owner);
    }
    for (const auto& contract : summary.dynamic_contracts) {
        ImportedDynContract item{summary.package_name, parse_type(contract.type), {}};
        for (const auto& slot : contract.slots)
            item.slots.push_back(ast.add_decl(DeclNode{{}, function(slot, slot.name, true), {}, summary.package_name}));
        file.imported_dyn_contracts.push_back(std::move(item));
    }
    for (const auto& contract : summary.pub_fns) {
        if (contract.type_params.empty()) append(function(contract, contract.name, false), summary.package_name);
    }
    std::map<std::string, ImplDecl> methods;
    for (const auto& contract : summary.methods) {
        const auto member = contract.name.find_last_of('.');
        if (member == std::string::npos || !contract.type_params.empty()) continue;
        const auto owner = contract.name.substr(0, member);
        auto& impl = methods[owner];
        if (!impl.target_type.valid()) impl.target_type = parse_type(owner);
        auto fn = function(contract, contract.name.substr(member + 1), false);
        impl.methods.push_back(ast.add_decl(DeclNode{{}, std::move(fn), {}, summary.package_name}));
    }
    for (auto& [owner, impl] : methods) append(std::move(impl), summary.package_name);
    for (const auto& constant : summary.constants) {
        GlobalDecl decl;
        decl.is_pub = true;
        decl.is_const = true;
        decl.binding.name = constant.name;
        decl.binding.type = parse_type(constant.type);
        decl.binding.init = parse_expression(constant.value);
        append(std::move(decl), summary.package_name);
    }
    for (const auto& key : summary.keys) {
        GlobalDecl decl;
        decl.is_pub = true;
        decl.context_id = key.nominal_id;
        decl.binding.name = key.name;
        const auto payload = parse_type(key.payload);
        decl.binding.type = ast.add_type(TypeNode{{}, NamedType{{"Key"}, {payload}}});
        decl.binding.init = ast.add_expr(ExprNode{{}, StructLitExpr{{"Key"}, {payload}, {}, {}}});
        append(std::move(decl), key.owner);
    }
    return !diag.has_errors();
}

}  // namespace keel::sema
