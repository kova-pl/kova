#include "keel/frontend/lexer.hpp"
#include "keel/frontend/literals.hpp"

#include <cctype>
#include <charconv>
#include <string>
#include <unordered_map>

namespace keel {

std::string decode_string_literal(std::string_view text) {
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


ParsedInteger parse_integer_magnitude(std::string_view text) {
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

std::optional<uint32_t> decode_character_literal(std::string_view text) {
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

std::string_view token_kind_name(TokenKind kind) noexcept {
    switch (kind) {
        case TokenKind::Eof: return "EOF";
        case TokenKind::Invalid: return "INVALID";
        case TokenKind::Newline: return "NEWLINE";
        case TokenKind::Semi: return ";";
        case TokenKind::DocComment: return "DOC";
        case TokenKind::Ident: return "IDENT";
        case TokenKind::IntLit: return "INT";
        case TokenKind::FloatLit: return "FLOAT";
        case TokenKind::StringLit: return "STRING";
        case TokenKind::CharLit: return "CHAR";
        case TokenKind::TemplateStart: return "template";
        case TokenKind::TemplatePart: return "template text";
        case TokenKind::TemplateHole: return "template hole";
        case TokenKind::TemplateSpec: return "format specification";
        case TokenKind::TemplateClose: return "end of template hole";
        case TokenKind::TemplateEnd: return "end of template";
        case TokenKind::KwPackage: return "package";
        case TokenKind::KwImport: return "import";
        case TokenKind::KwLazy: return "lazy";
        case TokenKind::KwPub: return "pub";
        case TokenKind::KwStruct: return "struct";
        case TokenKind::KwEnum: return "enum";
        case TokenKind::KwTrait: return "trait";
        case TokenKind::KwImpl: return "impl";
        case TokenKind::KwFn: return "fn";
        case TokenKind::KwType: return "type";
        case TokenKind::KwComptime: return "comptime";
        case TokenKind::KwLet: return "let";
        case TokenKind::KwConst: return "const";
        case TokenKind::KwRef: return "ref";
        case TokenKind::KwMut: return "mut";
        case TokenKind::KwMove: return "move";
        case TokenKind::KwNew: return "new";
        case TokenKind::KwReturn: return "return";
        case TokenKind::KwIf: return "if";
        case TokenKind::KwElse: return "else";
        case TokenKind::KwMatch: return "match";
        case TokenKind::KwSelect: return "select";
        case TokenKind::KwFor: return "for";
        case TokenKind::KwIn: return "in";
        case TokenKind::KwWhile: return "while";
        case TokenKind::KwBreak: return "break";
        case TokenKind::KwContinue: return "continue";
        case TokenKind::KwDefer: return "defer";
        case TokenKind::KwErrdefer: return "errdefer";
        case TokenKind::KwUsing: return "using";
        case TokenKind::KwWith: return "with";
        case TokenKind::KwTry: return "try";
        case TokenKind::KwCatch: return "catch";
        case TokenKind::KwOrelse: return "orelse";
        case TokenKind::KwContext: return "context";
        case TokenKind::KwTrue: return "true";
        case TokenKind::KwFalse: return "false";
        case TokenKind::KwVoid: return "void";
        case TokenKind::KwDyn: return "dyn";
        case TokenKind::KwOwn: return "own";
        case TokenKind::KwAs: return "as";
        case TokenKind::KwTest: return "test";
        case TokenKind::KwExtern: return "extern";
        case TokenKind::KwUnsafe: return "unsafe";
        case TokenKind::KwFuzz: return "fuzz";
        case TokenKind::KwBench: return "bench";
        case TokenKind::LParen: return "(";
        case TokenKind::RParen: return ")";
        case TokenKind::LBracket: return "[";
        case TokenKind::RBracket: return "]";
        case TokenKind::LBrace: return "{";
        case TokenKind::RBrace: return "}";
        case TokenKind::Comma: return ",";
        case TokenKind::Colon: return ":";
        case TokenKind::ColonColon: return "::";
        case TokenKind::Dot: return ".";
        case TokenKind::DotDot: return "..";
        case TokenKind::DotDotEq: return "..=";
        case TokenKind::Arrow: return "->";
        case TokenKind::FatArrow: return "=>";
        case TokenKind::At: return "@";
        case TokenKind::Underscore: return "_";
        case TokenKind::Plus: return "+";
        case TokenKind::PlusPlus: return "++";
        case TokenKind::Minus: return "-";
        case TokenKind::Star: return "*";
        case TokenKind::Slash: return "/";
        case TokenKind::Percent: return "%";
        case TokenKind::Bang: return "!";
        case TokenKind::Tilde: return "~";
        case TokenKind::Amp: return "&";
        case TokenKind::AmpAmp: return "&&";
        case TokenKind::Pipe: return "|";
        case TokenKind::PipePipe: return "||";
        case TokenKind::Caret: return "^";
        case TokenKind::Lt: return "<";
        case TokenKind::Le: return "<=";
        case TokenKind::Shl: return "<<";
        case TokenKind::Gt: return ">";
        case TokenKind::Ge: return ">=";
        case TokenKind::Shr: return ">>";
        case TokenKind::Eq: return "=";
        case TokenKind::EqEq: return "==";
        case TokenKind::BangEq: return "!=";
        case TokenKind::PlusEq: return "+=";
        case TokenKind::MinusEq: return "-=";
        case TokenKind::StarEq: return "*=";
        case TokenKind::SlashEq: return "/=";
        case TokenKind::PercentEq: return "%=";
        case TokenKind::AmpEq: return "&=";
        case TokenKind::PipeEq: return "|=";
        case TokenKind::CaretEq: return "^=";
        case TokenKind::ShlEq: return "<<=";
        case TokenKind::ShrEq: return ">>=";
    }
    return "?";
}

TokenKind lookup_keyword(std::string_view ident) noexcept {
    static const std::unordered_map<std::string_view, TokenKind> kKeywords = {
        {"package", TokenKind::KwPackage},
        {"import", TokenKind::KwImport},
        {"pub", TokenKind::KwPub},
        {"struct", TokenKind::KwStruct},
        {"enum", TokenKind::KwEnum},
        {"trait", TokenKind::KwTrait},
        {"impl", TokenKind::KwImpl},
        {"fn", TokenKind::KwFn},
        {"type", TokenKind::KwType},
        {"comptime", TokenKind::KwComptime},
        {"let", TokenKind::KwLet},
        {"const", TokenKind::KwConst},
        {"ref", TokenKind::KwRef},
        // The parser recognizes `frozen` only in a reference type prefix.
        {"mut", TokenKind::KwMut},
        {"move", TokenKind::KwMove},
        {"new", TokenKind::KwNew},
        {"return", TokenKind::KwReturn},
        {"if", TokenKind::KwIf},
        {"else", TokenKind::KwElse},
        {"match", TokenKind::KwMatch},
        {"select", TokenKind::KwSelect},
        {"for", TokenKind::KwFor},
        {"in", TokenKind::KwIn},
        {"while", TokenKind::KwWhile},
        {"break", TokenKind::KwBreak},
        {"continue", TokenKind::KwContinue},
        {"defer", TokenKind::KwDefer},
        {"errdefer", TokenKind::KwErrdefer},
        {"using", TokenKind::KwUsing},
        {"with", TokenKind::KwWith},
        {"try", TokenKind::KwTry},
        {"catch", TokenKind::KwCatch},
        {"orelse", TokenKind::KwOrelse},
        {"context", TokenKind::KwContext},
        {"true", TokenKind::KwTrue},
        {"false", TokenKind::KwFalse},
        {"void", TokenKind::KwVoid},
        {"dyn", TokenKind::KwDyn},
        {"own", TokenKind::KwOwn},
        {"as", TokenKind::KwAs},
        {"test", TokenKind::KwTest},
        {"extern", TokenKind::KwExtern},
        {"unsafe", TokenKind::KwUnsafe},
        {"fuzz", TokenKind::KwFuzz},
        {"bench", TokenKind::KwBench},
    };
    if (ident == "_") return TokenKind::Underscore;
    if (auto it = kKeywords.find(ident); it != kKeywords.end()) {
        return it->second;
    }
    return TokenKind::Ident;
}

char Lexer::peek(uint32_t ahead) const noexcept {
    const auto text = src_.text();
    if (pos_ + ahead >= text.size()) return '\0';
    return text[pos_ + ahead];
}

char Lexer::advance() noexcept {
    const auto text = src_.text();
    if (pos_ >= text.size()) return '\0';
    return text[pos_++];
}

void Lexer::skip_line_comment() {
    while (!at_end() && peek() != '\n') {
        advance();
    }
}

void Lexer::skip_block_comment(uint32_t start) {
    int depth = 1;
    while (!at_end() && depth > 0) {
        if (peek() == '/' && peek(1) == '*') {
            advance();
            advance();
            ++depth;
        } else if (peek() == '*' && peek(1) == '/') {
            advance();
            advance();
            --depth;
        } else {
            advance();
        }
    }
    if (depth > 0) {
        diag_.error("E0001", Span{start, pos_ - start}, "unterminated block comment",
                    "close nested `/* ... */` comment with `*/`");
    }
}

Token Lexer::lex_ident_or_keyword() {
    const uint32_t start = pos_;
    while (!at_end()) {
        const unsigned char c = static_cast<unsigned char>(peek());
        if (std::isalnum(c) || c == '_') {
            advance();
        } else {
            break;
        }
    }
    const auto text = src_.slice(Span{start, pos_ - start});
    if (text == "gen" || text == "yield") {
        diag_.error("E0860", {start, pos_ - start}, text == "gen"
            ? "`gen fn` was removed in the v1.0 kernel"
            : "`yield` was removed in the v1.0 kernel");
        return Token{TokenKind::Invalid, 0, start, pos_ - start};
    }
    if (text == "lazy") {
        auto next = pos_;
        while (next < src_.text().size() && (src_.text()[next] == ' ' || src_.text()[next] == '\t')) ++next;
        const auto following = std::string_view(src_.text()).substr(next);
        constexpr std::string_view keyword = "import";
        if (following.starts_with(keyword) &&
            (following.size() == keyword.size() ||
             (!std::isalnum(static_cast<unsigned char>(following[keyword.size()])) &&
              following[keyword.size()] != '_')))
            return Token{TokenKind::KwLazy, 0, start, pos_ - start};
    }
    return Token{lookup_keyword(text), 0, start, pos_ - start};
}

Token Lexer::lex_number() {
    const uint32_t start = pos_;
    bool is_float = false;

    if (peek() == '0' && (peek(1) == 'x' || peek(1) == 'X' || peek(1) == 'b' || peek(1) == 'B' ||
                          peek(1) == 'o' || peek(1) == 'O')) {
        advance();
        advance();
        while (!at_end() && (std::isxdigit(static_cast<unsigned char>(peek())) || peek() == '_')) {
            advance();
        }
        return Token{TokenKind::IntLit, 0, start, pos_ - start};
    }

    while (!at_end() && (std::isdigit(static_cast<unsigned char>(peek())) || peek() == '_')) {
        advance();
    }
    if (peek() == '.' && std::isdigit(static_cast<unsigned char>(peek(1)))) {
        is_float = true;
        advance();
        while (!at_end() && (std::isdigit(static_cast<unsigned char>(peek())) || peek() == '_')) {
            advance();
        }
    }
    if (peek() == 'e' || peek() == 'E') {
        is_float = true;
        advance();
        if (peek() == '+' || peek() == '-') advance();
        while (!at_end() && (std::isdigit(static_cast<unsigned char>(peek())) || peek() == '_')) {
            advance();
        }
    }
    return Token{is_float ? TokenKind::FloatLit : TokenKind::IntLit, 0, start, pos_ - start};
}

Token Lexer::lex_string() {
    const uint32_t start = pos_;
    advance();  // opening '"'
    while (!at_end() && peek() != '"') {
        if (peek() == '\\') {
            advance();
            if (!at_end()) advance();
        } else if (peek() == '\n') {
            diag_.error("E0002", Span{start, pos_ - start}, "unterminated string literal");
            return Token{TokenKind::Invalid, 0, start, pos_ - start};
        } else {
            advance();
        }
    }
    if (at_end()) {
        diag_.error("E0002", Span{start, pos_ - start}, "unterminated string literal");
        return Token{TokenKind::Invalid, 0, start, pos_ - start};
    }
    advance();  // closing '"'
    return Token{TokenKind::StringLit, 0, start, pos_ - start};
}

Token Lexer::lex_char() {
    const uint32_t start = pos_;
    advance();  // opening '\''
    while (!at_end() && peek() != '\'' && peek() != '\n' && peek() != '\r') {
        if (advance() == '\\' && !at_end() && peek() != '\n' && peek() != '\r') advance();
    }
    if (peek() == '\'') advance();
    if (!decode_character_literal(src_.slice(Span{start, pos_ - start}))) {
        diag_.error("E0003", Span{start, pos_ - start}, "expected a single character or a valid escape");
        return Token{TokenKind::Invalid, 0, start, pos_ - start};
    }
    return Token{TokenKind::CharLit, 0, start, pos_ - start};
}

Token Lexer::lex_punct() {
    const uint32_t start = pos_;
    const char c = advance();
    auto make = [&](TokenKind k) { return Token{k, 0, start, pos_ - start}; };

    switch (c) {
        case '(': return make(TokenKind::LParen);
        case ')': return make(TokenKind::RParen);
        case '[': return make(TokenKind::LBracket);
        case ']': return make(TokenKind::RBracket);
        case '{': return make(TokenKind::LBrace);
        case '}': return make(TokenKind::RBrace);
        case ',': return make(TokenKind::Comma);
        case ':':
            if (peek() == ':') { advance(); return make(TokenKind::ColonColon); }
            return make(TokenKind::Colon);
        case ';': return make(TokenKind::Semi);
        case '@': return make(TokenKind::At);
        case '~': return make(TokenKind::Tilde);
        case '.':
            if (peek() == '.') {
                advance();
                if (peek() == '=') { advance(); return make(TokenKind::DotDotEq); }
                return make(TokenKind::DotDot);
            }
            return make(TokenKind::Dot);
        case '+':
            if (peek() == '+') { advance(); return make(TokenKind::PlusPlus); }
            if (peek() == '=') { advance(); return make(TokenKind::PlusEq); }
            return make(TokenKind::Plus);
        case '-':
            if (peek() == '>') { advance(); return make(TokenKind::Arrow); }
            if (peek() == '=') { advance(); return make(TokenKind::MinusEq); }
            return make(TokenKind::Minus);
        case '*':
            if (peek() == '=') { advance(); return make(TokenKind::StarEq); }
            return make(TokenKind::Star);
        case '/':
            if (peek() == '=') { advance(); return make(TokenKind::SlashEq); }
            return make(TokenKind::Slash);
        case '%':
            if (peek() == '=') { advance(); return make(TokenKind::PercentEq); }
            return make(TokenKind::Percent);
        case '!':
            if (peek() == '=') { advance(); return make(TokenKind::BangEq); }
            return make(TokenKind::Bang);
        case '&':
            if (peek() == '&') { advance(); return make(TokenKind::AmpAmp); }
            if (peek() == '=') { advance(); return make(TokenKind::AmpEq); }
            return make(TokenKind::Amp);
        case '|':
            if (peek() == '|') { advance(); return make(TokenKind::PipePipe); }
            if (peek() == '=') { advance(); return make(TokenKind::PipeEq); }
            return make(TokenKind::Pipe);
        case '^':
            if (peek() == '=') { advance(); return make(TokenKind::CaretEq); }
            return make(TokenKind::Caret);
        case '=':
            if (peek() == '=') { advance(); return make(TokenKind::EqEq); }
            if (peek() == '>') { advance(); return make(TokenKind::FatArrow); }
            return make(TokenKind::Eq);
        case '<':
            if (peek() == '<') {
                advance();
                if (peek() == '=') { advance(); return make(TokenKind::ShlEq); }
                return make(TokenKind::Shl);
            }
            if (peek() == '=') { advance(); return make(TokenKind::Le); }
            return make(TokenKind::Lt);
        case '>':
            if (peek() == '>') {
                advance();
                if (peek() == '=') { advance(); return make(TokenKind::ShrEq); }
                return make(TokenKind::Shr);
            }
            if (peek() == '=') { advance(); return make(TokenKind::Ge); }
            return make(TokenKind::Gt);
        default:
            diag_.error("E0004", Span{start, 1},
                        std::string("unexpected character '") + c + "'");
            return make(TokenKind::Invalid);
    }
}

bool Lexer::can_end_stmt(TokenKind kind) noexcept {
    switch (kind) {
        case TokenKind::Ident:
        case TokenKind::IntLit:
        case TokenKind::FloatLit:
        case TokenKind::StringLit:
        case TokenKind::CharLit:
        case TokenKind::TemplateEnd:
        case TokenKind::KwReturn:
        case TokenKind::KwBreak:
        case TokenKind::KwContinue:
        case TokenKind::KwTrue:
        case TokenKind::KwFalse:
        case TokenKind::KwVoid:
        case TokenKind::KwContext:
        case TokenKind::RParen:
        case TokenKind::RBracket:
        case TokenKind::RBrace:
            return true;
        default:
            return false;
    }
}

bool Lexer::suppresses_asi_next(TokenKind kind) noexcept {
    switch (kind) {
        case TokenKind::Dot:
        case TokenKind::KwCatch:
        case TokenKind::KwOrelse:
        case TokenKind::KwElse:
            return true;
        default:
            return false;
    }
}

void Lexer::lex_token(std::vector<Token>& out) {
    const char c = peek();
    if (c == ' ' || c == '\t' || c == '\r') {
        advance();
        return;
    }
    if (c == '\n') {
        const uint32_t start = pos_;
        advance();
        out.push_back(Token{TokenKind::Newline, 0, start, 1});
        return;
    }
    if (c == '/' && peek(1) == '/') {
        const uint32_t start = pos_;
        if (peek(2) == '/' || peek(2) == '!') {
            skip_line_comment();
            out.push_back(Token{TokenKind::DocComment, 0, start, pos_ - start});
            if (comments_) comments_->push_back({start, pos_ - start});
            return;
        }
        skip_line_comment();
        if (comments_) comments_->push_back({start, pos_ - start});
        return;
    }
    if (c == '/' && peek(1) == '*') {
        const uint32_t start = pos_;
        advance();
        advance();
        skip_block_comment(start);
        if (comments_) comments_->push_back({start, pos_ - start});
        return;
    }
    if (std::isalpha(static_cast<unsigned char>(c)) || c == '_') {
        auto token = lex_ident_or_keyword();
        const auto name = src_.slice(token.span());
        if (peek() == '"' && (name == "f" || name == "sql" || name == "cmd" || name == "log")) {
            lex_template(out, token);
        } else {
            out.push_back(token);
        }
        return;
    }
    if (std::isdigit(static_cast<unsigned char>(c))) {
        out.push_back(lex_number());
        return;
    }
    if (c == '"') {
        out.push_back(lex_string());
        return;
    }
    if (c == '\'') {
        out.push_back(lex_char());
        return;
    }
    out.push_back(lex_punct());
}

bool valid_format_spec(std::string_view spec) {
    if (spec == "?" || spec == "x" || spec == "X") return true;
    if (spec.size() < 3 || spec.front() != '.' || spec.back() != 'f') return false;
    spec.remove_prefix(1);
    spec.remove_suffix(1);
    unsigned precision = 0;
    for (char digit : spec) {
        if (digit < '0' || digit > '9') return false;
        precision = precision * 10 + static_cast<unsigned>(digit - '0');
        if (precision > 18) return false;
    }
    return true;
}

bool Lexer::lex_template_hole(std::vector<Token>& out, uint32_t start) {
    std::vector<char> closes;
    bool expression = false;
    while (!at_end()) {
        const char next = peek();
        if (closes.empty() && (next == '}' || (next == ':' && peek(1) != ':'))) {
            if (!expression) diag_.error("E0831", {start, pos_ - start}, "empty template hole");
            if (next == ':') {
                advance();
                const auto spec_start = pos_;
                while (!at_end() && peek() != '}' && peek() != '"' && peek() != '\n') advance();
                const Span span{spec_start, pos_ - spec_start};
                if (!valid_format_spec(src_.slice(span))) diag_.error("E0832", span, "unsupported format specifier");
                out.push_back({TokenKind::TemplateSpec, 0, span.offset, span.length});
            }
            if (peek() == '}') {
                out.push_back({TokenKind::TemplateClose, 0, pos_, 1});
                advance();
                return true;
            }
            break;
        }
        if (next == '(') closes.push_back(')');
        else if (next == '[') closes.push_back(']');
        else if (next == '{') closes.push_back('}');
        else if (next == ')' || next == ']' || next == '}') {
            if (closes.empty() || closes.back() != next) {
                diag_.error("E0831", {pos_, 1}, "unmatched delimiter in template hole");
            } else {
                closes.pop_back();
            }
        }
        const auto before = out.size();
        lex_token(out);
        if (out.size() > before && out.back().kind != TokenKind::Newline) expression = true;
    }
    diag_.error("E0830", {start, pos_ - start}, "unclosed template hole");
    return false;
}

void Lexer::lex_template(std::vector<Token>& out, Token tag) {
    const auto quote = pos_;
    advance();
    tag.kind = TokenKind::TemplateStart;
    out.push_back(tag);
    auto start = pos_;
    const auto part = [&] { out.push_back({TokenKind::TemplatePart, 0, start, pos_ - start}); };
    while (!at_end()) {
        const char next = peek();
        if (next == '"') {
            part();
            out.push_back({TokenKind::TemplateEnd, 0, pos_, 1});
            advance();
            return;
        }
        if (next == '\\' && peek(1) != '{' && peek(1) != '}' && pos_ + 1 < src_.text().size()) {
            advance();
            advance();
        } else if ((next == '{' || next == '}') && peek(1) == next) {
            advance();
            advance();
        } else if (next == '{') {
            part();
            const auto open = pos_;
            out.push_back({TokenKind::TemplateHole, 0, pos_, 1});
            advance();
            if (!lex_template_hole(out, open)) return;
            start = pos_;
        } else if (next == '}') {
            diag_.error("E0830", {pos_, 1}, "stray closing brace in template");
            advance();
        } else if (next == '\n' || next == '\r') {
            break;
        } else {
            advance();
        }
    }
    diag_.error("E0830", {quote, pos_ - quote}, "unterminated template");
}

std::vector<Token> Lexer::tokenize(std::vector<Span>* comments) {
    std::vector<Token> raw;
    raw.reserve(src_.text().size() / 4 + 16);

    comments_ = comments;
    while (!at_end()) lex_token(raw);
    comments_ = nullptr;

    // Apply Go/Swift-style ASI pass.
    std::vector<Token> out;
    out.reserve(raw.size() + 1);
    bool pending_newline = false;
    uint32_t pending_nl_offset = 0;

    for (const auto& tok : raw) {
        if (tok.kind == TokenKind::Newline) {
            if (!pending_newline) {
                pending_newline = true;
                pending_nl_offset = tok.offset;
            }
            continue;
        }

        if (pending_newline && !out.empty()) {
            const TokenKind prev = out.back().kind;
            if (can_end_stmt(prev) && !suppresses_asi_next(tok.kind) &&
                tok.kind != TokenKind::Semi && tok.kind != TokenKind::RBrace &&
                tok.kind != TokenKind::RParen && tok.kind != TokenKind::RBracket &&
                tok.kind != TokenKind::Comma && tok.kind != TokenKind::TemplateClose &&
                tok.kind != TokenKind::TemplateSpec) {
                out.push_back(Token{TokenKind::Semi, Token::kFlagSyntheticSemi, pending_nl_offset, 0});
            }
        }

        Token copy = tok;
        if (pending_newline) {
            copy.flags |= Token::kFlagAfterNewline;
        }
        out.push_back(copy);
        pending_newline = false;
    }

    if (pending_newline && !out.empty() && can_end_stmt(out.back().kind)) {
        out.push_back(Token{TokenKind::Semi, Token::kFlagSyntheticSemi, pending_nl_offset, 0});
    }
    out.push_back(Token{TokenKind::Eof, 0, static_cast<uint32_t>(src_.text().size()), 0});
    return out;
}

}  // namespace keel
