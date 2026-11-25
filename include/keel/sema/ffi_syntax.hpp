#pragma once

#include "keel/frontend/parser.hpp"

#include <map>

namespace keel::sema {

inline constexpr std::string_view raw_pointer_name = "__keel_ptr";
inline constexpr std::string_view mut_raw_pointer_name = "__keel_mut_ptr";

namespace ffi_syntax_detail {

enum class Prefix { Pointer, MutablePointer, Dereference };

// The stage-0 parser already handles a prefix type (ref T) and a
// precedence-130 unary expression (move e). Use its error recovery to locate
// stars in those positions. Multiplication and all source offsets stay intact.
template <typename Parse>
auto parse(const SourceFile& source, std::vector<Token> tokens, AstContext& ast,
           DiagEngine& diagnostics, Parse entry) {
    std::map<uint32_t, Prefix> prefixes;
    const auto has_star = std::ranges::any_of(tokens, [](const auto& token) {
        return token.kind == TokenKind::Star;
    });
    if (has_star) {
        while (true) {
            AstContext scratch;
            DiagEngine trial;
            (void)entry(Parser(source, tokens, scratch, trial));
            bool changed = false;
            for (const auto& diagnostic : trial.diagnostics()) {
                if (diagnostic.code != "E0120" && diagnostic.code != "E0142") continue;
                auto star = std::ranges::lower_bound(tokens, diagnostic.span.offset, {}, &Token::offset);
                if (star == tokens.end() || star->offset != diagnostic.span.offset ||
                    star->kind != TokenKind::Star) continue;
                if (diagnostic.code == "E0120") {
                    auto qualifier = std::next(star);
                    const bool is_mut = qualifier->kind == TokenKind::KwMut;
                    prefixes.emplace(star->offset, is_mut ? Prefix::MutablePointer : Prefix::Pointer);
                    star->kind = TokenKind::KwRef;
                    if (is_mut || qualifier->kind == TokenKind::KwConst) tokens.erase(qualifier);
                } else {
                    prefixes.emplace(star->offset, Prefix::Dereference);
                    star->kind = TokenKind::KwMove;
                }
                changed = true;
            }
            if (!changed) break;
        }
    }

    const auto first_type = ast.types.size();
    const auto first_expr = ast.exprs.size();
    auto result = entry(Parser(source, tokens, ast, diagnostics));
    if (prefixes.empty()) return result;
    for (auto i = first_type; i < ast.types.size(); ++i) {
        auto& type = ast.types.get(static_cast<uint32_t>(i));
        const auto* ref = std::get_if<RefType>(&type.kind);
        const auto prefix = prefixes.find(type.span.offset);
        if (ref && prefix != prefixes.end() && prefix->second != Prefix::Dereference) {
            const auto name = prefix->second == Prefix::MutablePointer ? mut_raw_pointer_name : raw_pointer_name;
            type.kind = NamedType{{std::string(name)}, {ref->inner}};
        }
    }
    for (auto i = first_expr; i < ast.exprs.size(); ++i) {
        auto& expr = ast.exprs.get(static_cast<uint32_t>(i));
        auto* unary = std::get_if<UnaryExpr>(&expr.kind);
        const auto prefix = prefixes.find(expr.span.offset);
        if (unary && unary->op == TokenKind::KwMove && prefix != prefixes.end() &&
            prefix->second == Prefix::Dereference) unary->op = TokenKind::Star;
    }
    return result;
}

}  // namespace ffi_syntax_detail

inline FileAst parse_ffi_file(const SourceFile& source, std::vector<Token> tokens, AstContext& ast,
                              DiagEngine& diagnostics) {
    return ffi_syntax_detail::parse(source, std::move(tokens), ast, diagnostics,
                                    [](Parser parser) { return parser.parse_file(); });
}

inline TypeId parse_ffi_type(const SourceFile& source, std::vector<Token> tokens, AstContext& ast,
                             DiagEngine& diagnostics) {
    return ffi_syntax_detail::parse(source, std::move(tokens), ast, diagnostics,
                                    [](Parser parser) { return parser.parse_type_fragment(); });
}

}  // namespace keel::sema
