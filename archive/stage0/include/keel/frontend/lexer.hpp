#pragma once

#include "keel/common/diag.hpp"
#include "keel/common/source.hpp"
#include "keel/frontend/token.hpp"

#include <vector>

namespace keel {

class Lexer {
public:
    Lexer(const SourceFile& src, DiagEngine& diag) : src_(src), diag_(diag) {}

    // Returns a flat token stream with Go/Swift-style ASI already applied.
    [[nodiscard]] std::vector<Token> tokenize(std::vector<Span>* comments = nullptr);

private:
    const SourceFile& src_;
    DiagEngine& diag_;
    uint32_t pos_ = 0;
    std::vector<Span>* comments_ = nullptr;

    [[nodiscard]] bool at_end() const noexcept { return pos_ >= src_.text().size(); }
    [[nodiscard]] char peek(uint32_t ahead = 0) const noexcept;
    char advance() noexcept;

    void skip_line_comment();
    void skip_block_comment(uint32_t start);
    Token lex_ident_or_keyword();
    Token lex_number();
    Token lex_string();
    Token lex_char();
    Token lex_punct();
    void lex_token(std::vector<Token>& out);
    void lex_template(std::vector<Token>& out, Token tag);
    bool lex_template_hole(std::vector<Token>& out, uint32_t start);

    [[nodiscard]] static bool can_end_stmt(TokenKind kind) noexcept;
    [[nodiscard]] static bool suppresses_asi_next(TokenKind kind) noexcept;
};

}  // namespace keel
