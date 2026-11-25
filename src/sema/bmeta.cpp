#include "keel/sema/bmeta.hpp"
#include "keel/sema/query_engine.hpp"
#include "keel/sema/ffi_syntax.hpp"
#include "keel/common/target.hpp"
#include "keel/frontend/lexer.hpp"
#include "keel/frontend/parser.hpp"

#include <algorithm>
#include <array>
#include <cstdint>
#include <charconv>
#include <cctype>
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
            return "ref " + source_type(ast, type.inner);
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
        } else if constexpr (std::is_same_v<T, YieldType>) {
            return "yield " + source_type(ast, type.element);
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

std::string semantic_type(const TypePool& types, SemTypeId id) {
    if (id >= types.size()) return "void";
    const auto inner = [&](auto type) { return semantic_type(types, type); };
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
            return "ref " + inner(type.inner);
        } else if constexpr (std::is_same_v<T, RawPointerSem>) {
            return std::string(type.is_mut ? "*mut " : "*") + inner(type.pointee);
        } else if constexpr (std::is_same_v<T, DynTraitSem>) {
            std::vector<std::string> args;
            for (auto arg : type.arguments) args.push_back(inner(arg));
            for (const auto& [name, binding] : type.associated) args.push_back(name + "=" + inner(binding));
            return std::string(type.is_own ? "own dyn " : "dyn ") + type.trait_name +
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

BmetaFnContract signature(const AstContext& ast, const TypePool& types, const FnDecl& fn,
                          std::string name, const FnSymbol* symbol) {
    BmetaFnContract result;
    result.name = std::move(name);
    result.lifecycle = lifecycle_annotations(ast, fn.annotations);
    if (fn.is_extern) result.extern_abi = fn.extern_abi;
    result.is_comptime = fn.is_comptime;
    result.comptime_body = fn.comptime_source;
    if (result.is_comptime) for (const auto& param : fn.params) result.param_names.push_back(param.name);
    result.receiver = !fn.params.empty() && fn.params.front().name == "self";
    const auto effects = effect_mask(fn.annotations);
    set_effects(result, effects, !(effects & NoSuspend));
    result.type_params = type_params(ast, fn.type_params);
    result.ret_type = symbol ? semantic_type(types, symbol->ret_type) : source_type(ast, fn.ret_type);
    for (size_t i = 0; i < fn.params.size(); ++i) {
        const auto& param = fn.params[i];
        result.param_types.push_back(symbol ? semantic_type(types, symbol->param_types[i])
            : param.name == "self" && !param.type.valid() ? "Self" : source_type(ast, param.type));
        result.param_mut.push_back(param.is_mut);
        result.param_move.push_back(param.is_move || param.is_own);
    }
    return result;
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
    std::string comptime;
    if (fn.is_comptime) {
        comptime = ",\"comptime\":true";
        if (!fn.comptime_body.empty()) comptime += ",\"comptime_body\":" + quote(fn.comptime_body) +
            ",\"param_names\":" + strings(fn.param_names);
    }
    return "{\"name\":" + quote(fn.name) +
        ",\"pure\":" + boolean(fn.is_pure) + ",\"no_alloc\":" + boolean(fn.is_no_alloc) +
        ",\"no_suspend\":" + boolean(fn.effect_mask & NoSuspend) + ",\"may_suspend\":" + boolean(fn.is_may_suspend) +
        ",\"effect_mask\":" + std::to_string(fn.effect_mask) + ",\"receiver\":" + boolean(fn.receiver) +
        ",\"type_params\":" + strings(fn.type_params) + ",\"params\":" + strings(fn.param_types) +
        ",\"param_mut\":" + flags(fn.param_mut) + ",\"param_move\":" + flags(fn.param_move) +
        ",\"ret\":" + quote(fn.ret_type) + (trait_member ? ",\"slot\":" + std::to_string(fn.slot) : "") +
        render(fn.lifecycle) + comptime +
        (fn.extern_abi.empty() ? "" : ",\"extern_abi\":" + quote(fn.extern_abi)) + "}";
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
        return prefix + ",\"variants\":" + strings(names) + ",\"variant_payloads\":{" + join(payloads) + "}" + render_layout(type) + "}";
    }
    const auto render_field = [](const BmetaField& field) {
        return "{" + (field.name.empty() ? "" : "\"name\":" + quote(field.name) + ",") +
            "\"type\":" + quote(field.type) + "}";
    };
    std::vector<std::string> fields;
    for (const auto& field : type.fields) fields.push_back(render_field(field));
    return prefix + ",\"has_private_fields\":" + boolean(type.has_private_fields) +
        ",\"layout_fingerprint\":" + quote(type.layout_fingerprint) + ",\"pub_fields\":" + array(fields) + render_layout(type) + "}";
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
        (trait.type_params.empty() ? "" : ",\"type_params\":" + strings(trait.type_params)) + "}";
}

struct Json {
    struct Number { std::string_view text; };
    using Object = std::map<std::string, Json, std::less<>>;
    using Array = std::vector<Json>;
    std::variant<std::monostate, bool, Number, std::string, Object, Array> value;
    std::string_view source;

    const Json& at(std::string_view key) const {
        if (const auto* object = std::get_if<Object>(&value)) {
            if (auto it = object->find(key); it != object->end()) return it->second;
        }
        static const Json empty;
        return empty;
    }

    std::string text(std::string fallback = {}) const {
        if (const auto* str = std::get_if<std::string>(&value)) return *str;
        return fallback;
    }

    bool flag() const {
        if (const auto* result = std::get_if<bool>(&value)) return *result;
        return false;
    }

    template<class T> std::optional<T> number() const {
        const auto* number = std::get_if<Number>(&value);
        if (!number) return {};
        T result{};
        const auto begin = number->text.data();
        const auto end = begin + number->text.size();
        const auto parsed = std::from_chars(begin, end, result);
        if (parsed.ec == std::errc{} && parsed.ptr == end) return result;
        return {};
    }

    const Array& items() const {
        if (const auto* array = std::get_if<Array>(&value)) return *array;
        static const Array empty;
        return empty;
    }
};

class JsonReader {
public:
    explicit JsonReader(std::string_view text) : text_(text) {}

    Json read() {
        auto root = value(0);
        if (!remaining().empty()) fail("trailing content");
        return root;
    }

private:
    std::string_view text_;
    size_t pos_ = 0;

    [[noreturn]] static void fail(std::string_view message) { throw std::runtime_error(std::string(message)); }

    std::string_view remaining() {
        while (pos_ < text_.size() && std::isspace(static_cast<unsigned char>(text_[pos_]))) ++pos_;
        return text_.substr(pos_);
    }

    bool take(char ch) {
        const auto rest = remaining();
        if (rest.empty() || rest.front() != ch) return false;
        ++pos_;
        return true;
    }

    void expect(char ch) {
        if (!take(ch)) fail(std::string("expected '") + ch + "'");
    }

    unsigned hex_codepoint() {
        if (pos_ + 4 > text_.size()) fail("short Unicode escape");
        const auto begin = text_.data() + pos_;
        unsigned code = 0;
        const auto parsed = std::from_chars(begin, begin + 4, code, 16);
        if (parsed.ec != std::errc{} || parsed.ptr != begin + 4) fail("invalid Unicode escape");
        pos_ += 4;
        return code;
    }

    void unicode(std::string& out) {
        auto code = hex_codepoint();
        if (code >= 0xd800 && code <= 0xdbff) {
            if (text_.substr(pos_, 2) != "\\u") fail("missing low surrogate");
            pos_ += 2;
            const auto low = hex_codepoint();
            if (low < 0xdc00 || low > 0xdfff) fail("invalid low surrogate");
            code = 0x10000 + ((code - 0xd800) << 10) + (low - 0xdc00);
        } else if (code >= 0xdc00 && code <= 0xdfff) {
            fail("unpaired surrogate");
        }
        if (code < 0x80) {
            out += static_cast<char>(code);
            return;
        }
        const unsigned bytes = code < 0x800 ? 2 : code < 0x10000 ? 3 : 4;
        const unsigned first = (0xf00 >> bytes) & 0xff;
        out += static_cast<char>(first | (code >> (6 * (bytes - 1))));
        for (unsigned i = bytes - 1; i > 0; --i) out += static_cast<char>(0x80 | ((code >> (6 * (i - 1))) & 63));
    }

    std::string string() {
        expect('"');
        std::string result;
        while (pos_ < text_.size()) {
            const unsigned char ch = text_[pos_++];
            if (ch == '"') return result;
            if (ch < 32) fail("control character in string");
            if (ch != '\\') {
                result += static_cast<char>(ch);
                continue;
            }
            if (pos_ == text_.size()) fail("incomplete escape");
            switch (const char escape = text_[pos_++]) {
                case '"': case '\\': case '/': result += escape; break;
                case 'b': result += '\b'; break;
                case 'f': result += '\f'; break;
                case 'n': result += '\n'; break;
                case 'r': result += '\r'; break;
                case 't': result += '\t'; break;
                case 'u': unicode(result); break;
                default: fail("unknown escape");
            }
        }
        fail("unterminated string");
    }

    void digits() {
        const auto start = pos_;
        while (pos_ < text_.size() && std::isdigit(static_cast<unsigned char>(text_[pos_]))) ++pos_;
        if (start == pos_) fail("expected a digit");
    }

    Json value(unsigned depth) {
        const auto rest = remaining();
        if (rest.empty() || depth > 128) fail("missing value or excessive nesting");
        const auto start = pos_;
        Json result;
        if (rest.front() == '"') {
            result.value = string();
        } else if (take('{')) {
            Json::Object object;
            if (!take('}')) {
                do {
                    auto key = string();
                    expect(':');
                    if (!object.emplace(std::move(key), value(depth + 1)).second) fail("duplicate object key");
                } while (take(','));
                expect('}');
            }
            result.value = std::move(object);
        } else if (take('[')) {
            Json::Array array;
            if (!take(']')) {
                do { array.push_back(value(depth + 1)); } while (take(','));
                expect(']');
            }
            result.value = std::move(array);
        } else if (rest.starts_with("true")) {
            result.value = true;
            pos_ += 4;
        } else if (rest.starts_with("false")) {
            result.value = false;
            pos_ += 5;
        } else if (rest.starts_with("null")) {
            pos_ += 4;
        } else {
            auto next_is = [&](char ch) { return pos_ < text_.size() && text_[pos_] == ch; };
            if (next_is('-')) ++pos_;
            if (next_is('0')) ++pos_;
            else digits();
            if (next_is('.')) { ++pos_; digits(); }
            if (next_is('e') || next_is('E')) {
                ++pos_;
                if (next_is('+') || next_is('-')) ++pos_;
                digits();
            }
            result.value = Json::Number{text_.substr(start, pos_ - start)};
        }
        result.source = text_.substr(start, pos_ - start);
        return result;
    }
};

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
    result.is_comptime = item.at("comptime").flag();
    result.comptime_body = item.at("comptime_body").text();
    result.param_names = string_array(item.at("param_names"));
    result.extern_abi = item.at("extern_abi").text();
    return result;
}

}  // namespace

std::string content_hash(std::string_view bytes) { return sha256_hex(bytes); }

std::string spell_type(const AstContext& ast, TypeId type) { return source_type(ast, type); }

std::string spell_type(const TypePool& types, SemTypeId type) { return semantic_type(types, type); }

BmetaSummary BmetaEmitter::emit(const FileAst& file, const AstContext& ast, const SemaResult& sema) {
    BmetaSummary out;
    out.package_name = join(file.package_path, ".");
    bool uses_const_generics = false;
    std::unordered_set<SemTypeId> scanned;
    const auto record_type = [&](auto&& record, SemTypeId id) -> void {
        if (id >= sema.types.size() || !scanned.insert(id).second) return;
        const auto nested = [&](SemTypeId type) { record(record, type); };
        const auto& storage = sema.types.get(id).kind;
        if (const auto* dyn = std::get_if<DynTraitSem>(&storage)) {
            if (const auto methods = sema.dynamic_methods.find(id); methods != sema.dynamic_methods.end()) {
                BmetaDynContract contract{semantic_type(sema.types, id), {}};
                for (const auto& method : methods->second) {
                    BmetaFnContract slot;
                    slot.name = method.name;
                    slot.slot = static_cast<int64_t>(contract.slots.size());
                    slot.receiver = true;
                    slot.param_types.push_back("Self");
                    slot.param_move.push_back(false);
                    slot.param_mut.push_back(method.mut_receiver);
                    for (const auto param : method.param_types) {
                        slot.param_types.push_back(semantic_type(sema.types, param));
                        slot.param_move.push_back(false);
                        slot.param_mut.push_back(false);
                        nested(param);
                    }
                    slot.ret_type = semantic_type(sema.types, method.ret_type);
                    nested(method.ret_type);
                    set_effects(slot, method.effects, !(method.effects & NoSuspend));
                    contract.slots.push_back(std::move(slot));
                }
                out.dynamic_contracts.push_back(std::move(contract));
            }
            for (const auto arg : dyn->arguments) nested(arg);
            for (const auto& [name, binding] : dyn->associated) nested(binding);
        } else if (const auto* fixed = std::get_if<FixedArraySem>(&storage)) {
            uses_const_generics = true;
            nested(fixed->element);
        } else if (const auto* record = std::get_if<StructTypeSem>(&storage)) {
            for (const auto arg : record->type_arguments) nested(arg);
        } else if (const auto* enumeration = std::get_if<EnumTypeSem>(&storage)) {
            for (const auto arg : enumeration->type_arguments) nested(arg);
        } else if (const auto* slice = std::get_if<SliceTypeSem>(&storage)) {
            nested(slice->element);
        } else if (const auto* ref = std::get_if<HeapRefSem>(&storage)) {
            nested(ref->inner);
        } else if (const auto* option = std::get_if<OptionTypeSem>(&storage)) {
            nested(option->inner);
        } else if (const auto* result = std::get_if<ResultTypeSem>(&storage)) {
            nested(result->ok);
            nested(result->err);
        } else if (const auto* function = std::get_if<FnTypeSem>(&storage)) {
            for (const auto arg : function->params) nested(arg);
            nested(function->ret);
        } else if (const auto* errors = std::get_if<ErrorUnionTypeSem>(&storage)) {
            for (const auto member : errors->members) nested(member);
        } else if (std::holds_alternative<ConstScalarSem>(storage)) {
            uses_const_generics = true;
        }
    };
    const auto record = [&](SemTypeId id) { record_type(record_type, id); };
    for (const auto id : file.decls) {
        const auto& node = ast.decls.get(id.index);
        if (node.package_name != out.package_name) continue;
        std::visit([&](const auto& decl) {
            if constexpr (requires { decl.is_pub; decl.type_params; }) {
                if (decl.is_pub && std::ranges::any_of(decl.type_params,
                    [](const auto& parameter) { return parameter.const_type.valid(); })) uses_const_generics = true;
            }
        }, node.kind);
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
            if (resolved) for (const auto& field : resolved->fields) record(field.type);
            if (resolved) type.is_unique = sema.types.is_unique(*tid);
            std::vector<std::string> layout;
            const bool emit_layout = type.align || !type.repr.empty() || std::ranges::any_of(decl->fields, [](const auto& field) {
                return find_annotation(field.annotations, "align") != nullptr;
            });
            for (size_t i = 0; i < decl->fields.size(); ++i) {
                const auto& field = decl->fields[i];
                auto field_type = resolved ? semantic_type(sema.types, resolved->fields[i].type)
                                           : source_type(ast, field.type);
                layout.push_back(field_type);
                const auto alignment = explicit_alignment(ast, field.annotations);
                if (type.annotation_schema) {
                    type.annotation_schema->fields.push_back({field.name, field_type, field.is_pub, field.default_source, alignment});
                } else if (emit_layout) {
                    type.layout.push_back({field.is_pub ? field.name : "", field_type, field.is_pub, {}, alignment});
                }
                if (field.is_pub) type.fields.push_back({field.name, std::move(field_type)});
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
            type.type_params = type_params(ast, decl->type_params);
            const auto tid = sema.symbols.lookup_type(qualified(type.owner, type.name));
            const auto* resolved = tid ? std::get_if<EnumTypeSem>(&sema.types.get(*tid).kind) : nullptr;
            type.is_unique = tid ? sema.types.is_unique(*tid) :
                std::ranges::any_of(decl->annotations, [](const auto& a) { return a.name == "unique"; });
            for (size_t i = 0; i < decl->variants.size(); ++i) {
                const auto& variant = decl->variants[i];
                BmetaVariant item{variant.name, {}};
                if (resolved) {
                    for (auto payload : resolved->variants[i].payload_types) item.payload.push_back(semantic_type(sema.types, payload));
                } else {
                    for (auto payload : variant.tuple_fields) item.payload.push_back(source_type(ast, payload));
                    for (const auto& field : variant.struct_fields) item.payload.push_back(source_type(ast, field.type));
                }
                type.variants.push_back(std::move(item));
            }
            out.nominals.push_back(std::move(type));
        } else if (const auto* decl = std::get_if<TypeAliasDecl>(&node.kind); decl && decl->is_pub) {
            const auto tid = sema.symbols.lookup_type(qualified(node.package_name, decl->name));
            if (tid) record(*tid);
            out.aliases.push_back({decl->name, tid && decl->type_params.empty() ? semantic_type(sema.types, *tid)
                                                                            : source_type(ast, decl->target),
                                   type_params(ast, decl->type_params)});
        } else if (const auto* decl = std::get_if<TraitDecl>(&node.kind); decl && decl->is_pub) {
            BmetaTrait trait{decl->name, node.package_name, {}, {}};
            trait.type_params = type_params(ast, decl->type_params);
            for (auto bound : decl->supertraits) trait.supertraits.push_back(source_type(ast, bound));
            const auto trait_name = qualified(node.package_name, decl->name);
            const auto dynamic = sema.traits.find(trait_name);
            const std::vector<TraitMethodSig>* slots = dynamic != sema.traits.end() ? &dynamic->second : nullptr;
            for (const auto& [type, methods] : sema.dynamic_methods) {
                if (std::get<DynTraitSem>(sema.types.get(type).kind).trait_name == trait_name) {
                    slots = &methods;
                    break;
                }
            }
            for (const auto& assoc : decl->associated_types) {
                trait.associated.push_back({assoc.name, assoc.bound.valid() ? source_type(ast, assoc.bound) : ""});
            }
            for (const auto method : decl->methods) {
                const auto& fn = std::get<FnDecl>(ast.decls.get(method.index).kind);
                auto contract = signature(ast, sema.types, fn, fn.name, nullptr);
                if (slots) {
                    if (const auto m = std::ranges::find(*slots, fn.name, &TraitMethodSig::name); m != slots->end())
                        contract.slot = m - slots->begin();
                }
                trait.methods.push_back(std::move(contract));
            }
            std::ranges::sort(trait.associated, {}, &BmetaField::name);
            std::ranges::sort(trait.methods, {}, &BmetaFnContract::name);
            out.traits.push_back(std::move(trait));
        } else if (const auto* decl = std::get_if<FnDecl>(&node.kind); decl && decl->is_pub && !decl->from_metadata) {
            const auto* symbol = decl->type_params.empty() ? sema.symbols.lookup_fn(decl->name) : nullptr;
            if (symbol) {
                for (const auto param : symbol->param_types) record(param);
                record(symbol->ret_type);
            }
            out.pub_fns.push_back(signature(ast, sema.types, *decl, decl->name, symbol));
        } else if (const auto* decl = std::get_if<ImplDecl>(&node.kind); decl && !decl->trait_type.valid()) {
            const auto owner = source_type(ast, decl->target_type);
            for (const auto id : decl->methods) {
                const auto& fn = std::get<FnDecl>(ast.decls.get(id.index).kind);
                if (!fn.is_pub || fn.from_metadata) continue;
                const auto* symbol = decl->type_params.empty() && fn.type_params.empty()
                    ? sema.symbols.lookup_fn(owner + "__" + fn.name) : nullptr;
                if (symbol) {
                    for (const auto param : symbol->param_types) record(param);
                    record(symbol->ret_type);
                }
                auto method = signature(ast, sema.types, fn, owner + "." + fn.name, symbol);
                if (!decl->type_params.empty()) method.type_params = type_params(ast, decl->type_params);
                out.methods.push_back(std::move(method));
            }
        } else if (const auto* decl = std::get_if<GlobalDecl>(&node.kind); decl && decl->is_pub) {
            const auto name = qualified(node.package_name, decl->binding.name);
            if (auto type = sema.global_keys.find(name); type != sema.global_keys.end()) {
                const auto& key = *sema.types.key(type->second);
                out.keys.push_back({decl->binding.name, node.package_name, key.nominal_id,
                    semantic_type(sema.types, key.payload)});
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
    std::string target_extension;
    if (uses_const_generics) out.required_features.push_back("const_generics");
    if (!out.dynamic_contracts.empty()) out.required_features.push_back("dyn_trait");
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
    if (!out.dynamic_contracts.empty()) {
        std::ranges::sort(out.dynamic_contracts, {}, &BmetaDynContract::type);
        std::vector<std::string> contracts;
        for (const auto& contract : out.dynamic_contracts) {
            std::vector<std::string> slots;
            for (const auto& slot : contract.slots) slots.push_back(render(slot, true));
            contracts.push_back("{\"type\":" + quote(contract.type) + ",\"slots\":" + array(slots) + "}");
        }
        target_extension += ",\"dyn_contracts\":" + array(contracts);
    }
    const std::string body = "{\"package\":" + quote(out.package_name) + ",\"aliases\":" + array(aliases) +
        ",\"structs\":" + array(structs) + ",\"enums\":" + array(enums) + ",\"traits\":" + array(traits) +
        ",\"methods\":" + array(methods) + ",\"fns\":" + array(functions) +
        ",\"impls\":" + array(impls) + ",\"keys\":" + array(keys) + target_extension + "}";
    out.semantic_fingerprint = fingerprint(body);
    out.semantic_hash_hex = content_hash(body);
    const auto digest = quote(hex64(out.semantic_fingerprint));
    out.canonical_json = "{\"version\":1,\"fingerprint\":" + digest +
        ",\"semantic_fingerprint\":" + digest + ",\"summary\":" + body + "}\n";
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
                    type.fields.push_back({field.at("name").text(), field.at("type").text()});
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
