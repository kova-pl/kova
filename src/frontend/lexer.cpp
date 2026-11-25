#include "keel/frontend/lexer.hpp"

#include <cctype>
#include <unordered_map>

namespace keel {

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
        case TokenKind::KwPackage: return "package";
        case TokenKind::KwImport: return "import";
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
        case TokenKind::KwFor: return "for";
        case TokenKind::KwIn: return "in";
        case TokenKind::KwWhile: return "while";
        case TokenKind::KwBreak: return "break";
        case TokenKind::KwContinue: return "continue";
        case TokenKind::KwDefer: return "defer";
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
        {"mut", TokenKind::KwMut},
        {"move", TokenKind::KwMove},
        {"new", TokenKind::KwNew},
        {"return", TokenKind::KwReturn},
        {"if", TokenKind::KwIf},
        {"else", TokenKind::KwElse},
        {"match", TokenKind::KwMatch},
        {"for", TokenKind::KwFor},
        {"in", TokenKind::KwIn},
        {"while", TokenKind::KwWhile},
        {"break", TokenKind::KwBreak},
        {"continue", TokenKind::KwContinue},
        {"defer", TokenKind::KwDefer},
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
    if (!at_end() && peek() == '\\') {
        advance();
        if (!at_end()) advance();
    } else if (!at_end() && peek() != '\'') {
        advance();
    }
    if (peek() != '\'') {
        diag_.error("E0003", Span{start, pos_ - start}, "unterminated character literal");
        return Token{TokenKind::Invalid, 0, start, pos_ - start};
    }
    advance();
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
        case ':': return make(TokenKind::Colon);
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

std::vector<Token> Lexer::tokenize() {
    std::vector<Token> raw;
    raw.reserve(src_.text().size() / 4 + 16);

    while (!at_end()) {
        const char c = peek();
        if (c == ' ' || c == '\t' || c == '\r') {
            advance();
            continue;
        }
        if (c == '\n') {
            const uint32_t start = pos_;
            advance();
            raw.push_back(Token{TokenKind::Newline, 0, start, 1});
            continue;
        }
        if (c == '/' && peek(1) == '/') {
            if (peek(2) == '/' || peek(2) == '!') {
                const uint32_t start = pos_;
                skip_line_comment();
                raw.push_back(Token{TokenKind::DocComment, 0, start, pos_ - start});
                continue;
            }
            skip_line_comment();
            continue;
        }
        if (c == '/' && peek(1) == '*') {
            const uint32_t start = pos_;
            advance();
            advance();
            skip_block_comment(start);
            continue;
        }
        if (std::isalpha(static_cast<unsigned char>(c)) || c == '_') {
            raw.push_back(lex_ident_or_keyword());
            continue;
        }
        if (std::isdigit(static_cast<unsigned char>(c))) {
            raw.push_back(lex_number());
            continue;
        }
        if (c == '"') {
            raw.push_back(lex_string());
            continue;
        }
        if (c == '\'') {
            raw.push_back(lex_char());
            continue;
        }
        raw.push_back(lex_punct());
    }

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
                tok.kind != TokenKind::Comma) {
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
