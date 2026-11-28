#pragma once

#include "keel/common/source.hpp"

#include <charconv>
#include <limits>
#include <optional>
#include <system_error>

namespace keel::build::detail {

// Tokenize build data and scripts without constructing compiler tokens or syntax trees.
enum class TokenKind : uint8_t {
    Eof, Invalid, Newline, Semi, DocComment, Ident, IntLit, FloatLit,
    StringLit, CharLit, TemplateStart, TemplateHole, TemplateSpec, TemplateClose, TemplateEnd,
    KwPackage, KwImport, KwLazy, KwPub,
    KwStruct, KwEnum, KwTrait, KwImpl, KwFn, KwType, KwComptime,
    KwLet, KwConst, KwRef, KwMut, KwMove, KwNew, KwReturn,
    KwIf, KwElse, KwMatch, KwSelect, KwFor, KwIn, KwWhile,
    KwBreak, KwContinue, KwDefer, KwErrdefer, KwUsing, KwWith, KwTry,
    KwCatch, KwOrelse, KwContext, KwTrue, KwFalse, KwVoid, KwDyn,
    KwOwn, KwAs, KwTest, KwExtern, KwUnsafe, KwFuzz, KwBench,
    LParen, RParen, LBracket, RBracket, LBrace, RBrace, Comma,
    Colon, ColonColon, Dot, DotDot, DotDotEq, Arrow, FatArrow,
    At, Underscore, Plus, PlusPlus, Minus, Star, Slash,
    Percent, Bang, Tilde, Amp, AmpAmp, Pipe, PipePipe,
    Caret, Lt, Le, Shl, Gt, Ge, Shr,
    Eq, EqEq, BangEq, PlusEq, MinusEq, StarEq, SlashEq,
    PercentEq, AmpEq, PipeEq, CaretEq, ShlEq, ShrEq,
};

inline constexpr std::string_view token_kind_name(TokenKind kind) {
    constexpr std::string_view names[] = {
        "EOF", "INVALID", "NEWLINE", ";", "DOC", "IDENT", "INT", "FLOAT", "STRING", "CHAR",
        "template", "template hole", "format specification", "end of template hole", "end of template", "package", "import", "lazy", "pub", "struct", "enum", "trait", "impl",
        "fn", "type", "comptime", "let", "const", "ref", "mut", "move", "new",
        "return", "if", "else", "match", "select", "for", "in", "while", "break",
        "continue", "defer", "errdefer", "using", "with", "try", "catch", "orelse", "context",
        "true", "false", "void", "dyn", "own", "as", "test", "extern", "unsafe",
        "fuzz", "bench", "(", ")", "[", "]", "{", "}", ",",
        ":", "::", ".", "..", "..=", "->", "=>", "@", "_",
        "+", "++", "-", "*", "/", "%", "!", "~", "&",
        "&&", "|", "||", "^", "<", "<=", "<<", ">", ">=",
        ">>", "=", "==", "!=", "+=", "-=", "*=", "/=", "%=",
        "&=", "|=", "^=", "<<=", ">>=",
    };
    return names[static_cast<size_t>(kind)];
}

inline constexpr TokenKind lookup_keyword(std::string_view name) {
    using enum TokenKind;
    if (name == "_") return Underscore;
    for (auto kind = static_cast<unsigned>(KwPackage); kind <= static_cast<unsigned>(KwBench); ++kind) {
        if (kind != static_cast<unsigned>(KwLazy) && token_kind_name(static_cast<TokenKind>(kind)) == name)
            return static_cast<TokenKind>(kind);
    }
    return Ident;
}

struct Token {
    TokenKind kind;
    bool synthetic = false;
    uint32_t offset;
    uint32_t length;
    bool after_newline = false;

    Span span() const { return {offset, length}; }
    bool is_synthetic_semi() const { return synthetic; }
};

inline std::string decode_string_literal(std::string_view text) {
    if (text.size() < 2 || text.front() != '"' || text.back() != '"') return std::string(text);
    std::string decoded;
    for (size_t index = 1; index + 1 < text.size(); ++index) {
        if (text[index] != '\\' || index + 2 >= text.size()) {
            decoded += text[index];
            continue;
        }
        switch (text[++index]) {
            case 'n': decoded += '\n'; break;
            case 't': decoded += '\t'; break;
            case 'r': decoded += '\r'; break;
            case '0': decoded += '\0'; break;
            default: decoded += text[index]; break;
        }
    }
    return decoded;
}

struct ParsedInteger {
    uint64_t magnitude = 0;
    std::errc error{};
};

inline ParsedInteger parse_integer_magnitude(std::string_view text) {
    std::string digits;
    for (char byte : text) {
        if (byte != '_') digits += byte;
    }
    int base = 10;
    if (digits.size() >= 2 && digits[0] == '0') {
        switch (digits[1]) {
            case 'x': case 'X': base = 16; break;
            case 'b': case 'B': base = 2; break;
            case 'o': case 'O': base = 8; break;
        }
    }
    const auto* start = digits.data() + (base == 10 ? 0 : 2);
    const auto* end = digits.data() + digits.size();
    ParsedInteger result;
    const auto [next, error] = std::from_chars(start, end, result.magnitude, base);
    result.error = next == end ? error : std::errc::invalid_argument;
    return result;
}

inline std::optional<uint32_t> decode_character_literal(std::string_view text) {
    if (text.size() < 3 || text.front() != '\'' || text.back() != '\'') return std::nullopt;
    const auto bytes = text.substr(1, text.size() - 2);
    if (bytes[0] == '\\') {
        if (bytes.size() != 2) return std::nullopt;
        switch (bytes[1]) {
            case 'n': return '\n';
            case 'r': return '\r';
            case 't': return '\t';
            case '0': return 0;
            case '\'': case '"': case '\\': return bytes[1];
            default: return std::nullopt;
        }
    }
    const auto first = static_cast<uint8_t>(bytes[0]);
    if (first < 0x80 && bytes.size() == 1) return first;

    size_t width;
    uint32_t value;
    if (first >= 0xc2 && first <= 0xdf) {
        width = 2;
        value = first & 0x1f;
    } else if (first >= 0xe0 && first <= 0xef) {
        width = 3;
        value = first & 0x0f;
    } else if (first >= 0xf0 && first <= 0xf4) {
        width = 4;
        value = first & 0x07;
    } else {
        return std::nullopt;
    }
    if (width != bytes.size()) return std::nullopt;
    for (size_t i = 1; i < width; ++i) {
        const auto next = static_cast<uint8_t>(bytes[i]);
        if ((next & 0xc0) != 0x80) return std::nullopt;
        value = (value << 6) | (next & 0x3f);
    }
    if ((width == 3 && value < 0x800) || (width == 4 && value < 0x10000) ||
        (value >= 0xd800 && value <= 0xdfff) || value > 0x10ffff) return std::nullopt;
    return value;
}

inline constexpr size_t kMaxBuildNesting = 128;

inline constexpr bool ascii_digit(char ch) { return ch >= '0' && ch <= '9'; }
inline constexpr bool identifier_start(char ch) {
    return (ch >= 'a' && ch <= 'z') || (ch >= 'A' && ch <= 'Z') || ch == '_';
}
inline constexpr bool identifier_continue(char ch) { return identifier_start(ch) || ascii_digit(ch); }

inline constexpr bool can_end_statement(TokenKind kind) {
    using enum TokenKind;
    switch (kind) {
        case Ident: case IntLit: case FloatLit: case StringLit: case CharLit: case TemplateEnd:
        case KwReturn: case KwBreak: case KwContinue: case KwTrue: case KwFalse:
        case KwVoid: case KwContext: case RParen: case RBracket: case RBrace:
            return true;
        default:
            return false;
    }
}

inline constexpr bool continues_statement(TokenKind kind) {
    using enum TokenKind;
    switch (kind) {
        case Dot: case KwCatch: case KwOrelse: case KwElse: case Semi:
        case RBrace: case RParen: case RBracket: case Comma: case TemplateClose: case TemplateSpec:
            return true;
        default:
            return false;
    }
}

struct BuildTokens {
    std::vector<Token> tokens;
    bool invalid = false;
    bool nesting_limit = false;
};

class BuildLexer {
public:
    explicit BuildLexer(std::string_view text) : text_(text) {}

    BuildTokens scan() {
        using enum TokenKind;
        auto& tokens = result_.tokens;
        if (text_.size() > std::numeric_limits<uint32_t>::max()) {
            tokens.push_back({Eof, false, 0, 0});
            result_.invalid = true;
            return std::move(result_);
        }
        while (!at_end()) scan_token(0);

        // Replace line breaks with implicit semicolons where needed.
        std::optional<uint32_t> newline;
        std::vector<Token> with_semis;
        with_semis.reserve(tokens.size() + 1);
        for (auto token : tokens) {
            if (token.kind == Newline) {
                if (!newline) newline = token.offset;
                continue;
            }
            if (newline && !with_semis.empty() && can_end_statement(with_semis.back().kind) &&
                !continues_statement(token.kind)) {
                with_semis.push_back({Semi, true, *newline, 0});
            }
            token.after_newline = newline.has_value();
            with_semis.push_back(token);
            newline.reset();
        }
        tokens = std::move(with_semis);
        if (newline && !tokens.empty() && can_end_statement(tokens.back().kind))
            tokens.push_back({Semi, true, *newline, 0});
        tokens.push_back({Eof, false, position_, 0});
        return std::move(result_);
    }

private:
    bool at_end() const { return position_ == text_.size(); }

    char peek(size_t ahead = 0) const {
        const size_t offset = static_cast<size_t>(position_) + ahead;
        return offset < text_.size() ? text_[offset] : '\0';
    }

    bool consume(char ch) {
        if (at_end() || peek() != ch) return false;
        ++position_;
        return true;
    }

    std::string_view remaining() const { return text_.substr(position_); }

    TokenKind invalid() {
        result_.invalid = true;
        return TokenKind::Invalid;
    }

    void scan_token(size_t template_depth) {
        const auto start = position_;
        if (const auto kind = next(template_depth))
            result_.tokens.push_back({*kind, false, start, position_ - start});
    }

    std::optional<TokenKind> next(size_t template_depth) {
        using enum TokenKind;
        const auto start = position_;
        const auto ch = peek();
        if (consume('\n')) return Newline;
        if (ch == ' ' || ch == '\t' || ch == '\r') {
            ++position_;
            return std::nullopt;
        }
        if (remaining().starts_with("//")) {
            const bool doc = peek(2) == '/' || peek(2) == '!';
            while (!at_end() && peek() != '\n') ++position_;
            if (doc) return DocComment;
            return std::nullopt;
        }
        if (remaining().starts_with("/*")) {
            position_ += 2;
            size_t depth = 1;
            while (!at_end() && depth != 0) {
                if (remaining().starts_with("/*")) {
                    ++depth;
                    position_ += 2;
                } else if (remaining().starts_with("*/")) {
                    --depth;
                    position_ += 2;
                } else {
                    ++position_;
                }
            }
            if (depth != 0) result_.invalid = true;
            return std::nullopt;
        }
        if (identifier_start(ch)) {
            do { ++position_; } while (identifier_continue(peek()));
            const auto name = text_.substr(start, position_ - start);
            if (name == "gen" || name == "yield") return invalid();
            if (peek() == '"' && (name == "f" || name == "sql" || name == "cmd" || name == "log")) {
                if (template_depth == kMaxBuildNesting) {
                    result_.nesting_limit = true;
                    return invalid();
                }
                result_.tokens.push_back({TemplateStart, false, start, position_ - start});
                scan_template(template_depth + 1);
                return std::nullopt;
            }
            if (name == "lazy") {
                auto following = remaining();
                while (!following.empty() && (following.front() == ' ' || following.front() == '\t'))
                    following.remove_prefix(1);
                constexpr std::string_view import = "import";
                if (following.starts_with(import) &&
                    (following.size() == import.size() || !identifier_continue(following[import.size()])))
                    return KwLazy;
                return Ident;
            }
            return lookup_keyword(name);
        }
        if (ascii_digit(ch)) return scan_number();
        if (ch == '"' || ch == '\'') return scan_quoted(ch);

        return scan_punctuation();
    }

    TokenKind scan_punctuation() {
        using enum TokenKind;
        switch (text_[position_++]) {
            case '(': return LParen;
            case ')': return RParen;
            case '[': return LBracket;
            case ']': return RBracket;
            case '{': return LBrace;
            case '}': return RBrace;
            case ',': return Comma;
            case ';': return Semi;
            case '@': return At;
            case '~': return Tilde;
            case ':': return consume(':') ? ColonColon : Colon;
            case '.':
                if (consume('.')) return consume('=') ? DotDotEq : DotDot;
                return Dot;
            case '+':
                if (consume('+')) return PlusPlus;
                return consume('=') ? PlusEq : Plus;
            case '-':
                if (consume('>')) return Arrow;
                return consume('=') ? MinusEq : Minus;
            case '*': return consume('=') ? StarEq : Star;
            case '/': return consume('=') ? SlashEq : Slash;
            case '%': return consume('=') ? PercentEq : Percent;
            case '!': return consume('=') ? BangEq : Bang;
            case '&':
                if (consume('&')) return AmpAmp;
                return consume('=') ? AmpEq : Amp;
            case '|':
                if (consume('|')) return PipePipe;
                return consume('=') ? PipeEq : Pipe;
            case '^': return consume('=') ? CaretEq : Caret;
            case '=':
                if (consume('>')) return FatArrow;
                return consume('=') ? EqEq : Eq;
            case '<':
                if (consume('<')) return consume('=') ? ShlEq : Shl;
                return consume('=') ? Le : Lt;
            case '>':
                if (consume('>')) return consume('=') ? ShrEq : Shr;
                return consume('=') ? Ge : Gt;
            default: return invalid();
        }
    }

    TokenKind scan_number() {
        using enum TokenKind;
        if (peek() == '0' && peek(1) != '\0' && std::string_view("xXbBoO").find(peek(1)) != std::string_view::npos) {
            position_ += 2;
            const auto hex = [](char ch) {
                return ascii_digit(ch) || (ch >= 'a' && ch <= 'f') || (ch >= 'A' && ch <= 'F');
            };
            while (hex(peek()) || peek() == '_') ++position_;
            return IntLit;
        }
        const auto digits = [&] {
            while (ascii_digit(peek()) || peek() == '_') ++position_;
        };
        digits();
        auto kind = IntLit;
        if (peek() == '.' && ascii_digit(peek(1))) {
            ++position_;
            digits();
            kind = FloatLit;
        }
        if (consume('e') || consume('E')) {
            if (peek() == '+' || peek() == '-') ++position_;
            digits();
            kind = FloatLit;
        }
        return kind;
    }

    TokenKind scan_quoted(char quote) {
        using enum TokenKind;
        const auto start = position_++;
        while (!at_end() && peek() != '\n' && (quote == '"' || peek() != '\r')) {
            if (consume(quote)) {
                if (quote == '"') return StringLit;
                return decode_character_literal(text_.substr(start, position_ - start)) ? CharLit : invalid();
            }
            if (text_[position_++] == '\\' && !at_end() &&
                (quote == '"' || (peek() != '\n' && peek() != '\r'))) ++position_;
        }
        return invalid();
    }

    // A build template is rejected by the evaluator. Keep its expression
    // holes so syntax and allowlist violations inside them are diagnosed too.
    void scan_template(size_t depth) {
        using enum TokenKind;
        ++position_;
        while (!at_end()) {
            const auto start = position_;
            const auto ch = peek();
            if (consume('"')) {
                result_.tokens.push_back({TemplateEnd, false, start, 1});
                return;
            }
            if (ch == '\n' || ch == '\r') break;
            if (ch == '\\' && peek(1) != '{' && peek(1) != '}' && remaining().size() > 1) {
                position_ += 2;
            } else if ((ch == '{' || ch == '}') && peek(1) == ch) {
                position_ += 2;
            } else if (consume('{')) {
                result_.tokens.push_back({TemplateHole, false, start, 1});
                if (!scan_template_hole(depth)) break;
            } else {
                if (ch == '}') result_.invalid = true;
                ++position_;
            }
        }
        result_.invalid = true;
    }

    bool scan_template_hole(size_t depth) {
        using enum TokenKind;
        std::vector<TokenKind> closes;
        bool has_expression = false;
        auto& tokens = result_.tokens;
        while (!at_end()) {
            if (closes.empty() && peek() == ':' && peek(1) != ':') {
                const auto start = ++position_;
                while (!at_end() && peek() != '}' && peek() != '"' && peek() != '\n') ++position_;
                if (!valid_format(text_.substr(start, position_ - start))) result_.invalid = true;
                tokens.push_back({TemplateSpec, false, start, position_ - start});
                if (peek() != '}') return false;
            }
            if (closes.empty() && consume('}')) {
                if (!has_expression) result_.invalid = true;
                tokens.push_back({TemplateClose, false, position_ - 1, 1});
                return true;
            }
            const auto start = position_;
            const auto before = tokens.size();
            const auto kind = next(depth);
            if (!kind) {
                if (tokens.size() != before) has_expression = true;
                continue;
            }
            tokens.push_back({*kind, false, start, position_ - start});
            if (*kind != Newline) has_expression = true;
            switch (*kind) {
                case LParen: closes.push_back(RParen); break;
                case LBracket: closes.push_back(RBracket); break;
                case LBrace: closes.push_back(RBrace); break;
                case RParen: case RBracket: case RBrace:
                    if (!closes.empty() && closes.back() == *kind) closes.pop_back();
                    else result_.invalid = true;
                    break;
                default: break;
            }
            if (closes.size() > kMaxBuildNesting) result_.nesting_limit = true;
        }
        return false;
    }

    static bool valid_format(std::string_view spec) {
        if (spec == "?" || spec == "x" || spec == "X") return true;
        if (spec.size() < 3 || spec.front() != '.' || spec.back() != 'f') return false;
        unsigned precision = 0;
        for (char ch : spec.substr(1, spec.size() - 2)) {
            if (!ascii_digit(ch)) return false;
            precision = precision * 10 + static_cast<unsigned>(ch - '0');
            if (precision > 18) return false;
        }
        return true;
    }

    std::string_view text_;
    uint32_t position_ = 0;
    BuildTokens result_;
};

}  // namespace keel::build::detail
