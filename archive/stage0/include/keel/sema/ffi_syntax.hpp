#pragma once

#include "keel/frontend/parser.hpp"

#include <map>

namespace keel::sema {

inline constexpr std::string_view raw_pointer_name = "__keel_ptr";
inline constexpr std::string_view mut_raw_pointer_name = "__keel_mut_ptr";

namespace ffi_syntax_detail {

enum class Prefix { Pointer, MutablePointer };

// Use the parser's type diagnostics to locate raw pointer type prefixes.
// Multiplication, dereference and source offsets stay intact.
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
                if (diagnostic.code != "E0120") continue;
                auto star = std::ranges::lower_bound(tokens, diagnostic.span.offset, {}, &Token::offset);
                if (star == tokens.end() || star->offset != diagnostic.span.offset ||
                    star->kind != TokenKind::Star) continue;
                auto qualifier = std::next(star);
                const bool is_mut = qualifier->kind == TokenKind::KwMut;
                prefixes.emplace(star->offset, is_mut ? Prefix::MutablePointer : Prefix::Pointer);
                star->kind = TokenKind::KwRef;
                if (is_mut || qualifier->kind == TokenKind::KwConst) tokens.erase(qualifier);
                changed = true;
            }
            if (!changed) break;
        }
    }

    const auto first_type = ast.types.size();
    auto result = entry(Parser(source, tokens, ast, diagnostics));
    if (prefixes.empty()) return result;
    for (auto i = first_type; i < ast.types.size(); ++i) {
        auto& type = ast.types.get(static_cast<uint32_t>(i));
        const auto* ref = std::get_if<RefType>(&type.kind);
        const auto prefix = prefixes.find(type.span.offset);
        if (ref && prefix != prefixes.end()) {
            const auto name = prefix->second == Prefix::MutablePointer ? mut_raw_pointer_name : raw_pointer_name;
            type.kind = NamedType{{std::string(name)}, {ref->inner}};
        }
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
