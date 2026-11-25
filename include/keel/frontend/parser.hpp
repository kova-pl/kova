#pragma once

#include "keel/frontend/ast.hpp"
#include "keel/common/diag.hpp"
#include "keel/common/source.hpp"
#include "keel/frontend/token.hpp"

#include <span>
#include <vector>

namespace keel {

class Parser {
public:
    Parser(const SourceFile& src, std::span<const Token> tokens, AstContext& ctx, DiagEngine& diag)
        : src_(src), tokens_(tokens), ctx_(ctx), diag_(diag) {}

    [[nodiscard]] FileAst parse_file();
    [[nodiscard]] TypeId parse_type_fragment();
    [[nodiscard]] ExprId parse_expression_fragment();

private:
    const SourceFile& src_;
    std::span<const Token> tokens_;
    AstContext& ctx_;
    DiagEngine& diag_;
    size_t pos_ = 0;

    [[nodiscard]] const Token& cur() const noexcept;
    [[nodiscard]] const Token& peek(size_t ahead = 1) const noexcept;
    [[nodiscard]] bool at(TokenKind kind) const noexcept { return cur().kind == kind; }
    [[nodiscard]] bool at_end() const noexcept { return cur().kind == TokenKind::Eof; }
    const Token& advance() noexcept;
    bool match(TokenKind kind) noexcept;
    bool expect(TokenKind kind, std::string_view what);
    void skip_semis() noexcept;
    void sync_to_stmt_boundary() noexcept;
    void sync_to_decl_boundary() noexcept;
    [[nodiscard]] std::string_view text_of(const Token& tok) const noexcept { return src_.slice(tok.span()); }

    // Declarations
    std::vector<std::string> parse_path();
    std::vector<Annotation> parse_annotations();
    std::vector<TypeParam> parse_type_params();
    DeclId parse_decl();
    DeclId parse_struct(bool is_pub, std::vector<Annotation> annos, uint32_t start);
    DeclId parse_enum(bool is_pub, std::vector<Annotation> annos, uint32_t start);
    DeclId parse_trait(bool is_pub, std::vector<Annotation> annos, uint32_t start);
    AssociatedType parse_associated_type(bool binding);
    DeclId parse_impl(std::vector<Annotation> annos, uint32_t start);
    DeclId parse_fn(bool is_pub, bool is_comptime, std::vector<Annotation> annos, uint32_t start, bool allow_body);
    DeclId parse_type_alias(bool is_pub, std::vector<Annotation> annos, uint32_t start);
    DeclId parse_test_decl(std::vector<Annotation> annos, uint32_t start);

    // Types
    TypeId parse_type();
    TypeId parse_return_type();
    TypeId parse_primary_type();
    std::vector<TypeId> parse_type_arg_list();

    // Statements & Blocks
    ExprId parse_block();
    StmtId parse_stmt();
    StmtId parse_let_stmt();
    StmtId parse_return_stmt();
    StmtId parse_defer_stmt();
    StmtId parse_while_stmt();
    StmtId parse_for_stmt();

    // Expressions (Pratt)
    ExprId parse_expr(uint8_t min_bp = 0, bool allow_struct_lit = true);
    ExprId parse_prefix(bool allow_struct_lit);
    ExprId parse_template();
    ExprId parse_if_expr();
    ExprId parse_match_expr();
    ExprId parse_select_expr();
    PatternId parse_pattern();
    PatternId parse_pattern_atom();
    ExprId parse_with_expr();
    ExprId parse_closure_expr();
    std::vector<ExprId> parse_call_args();
    bool looks_like_generic_args(bool allow_struct_lit) const noexcept;

    [[nodiscard]] static bool is_assign_op(TokenKind k) noexcept;
    [[nodiscard]] static std::pair<uint8_t, uint8_t> infix_bp(TokenKind k) noexcept;
};

}  // namespace keel
