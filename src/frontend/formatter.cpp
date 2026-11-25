#include "keel/frontend/formatter.hpp"
#include "keel/frontend/lexer.hpp"
#include "keel/frontend/parser.hpp"

#include <algorithm>
#include <string_view>
#include <vector>

namespace keel {
namespace {

using Kind = TokenKind;

bool is_operator(Kind kind) {
    return kind == Kind::Arrow || kind == Kind::FatArrow ||
           (kind >= Kind::Plus && kind <= Kind::ShrEq);
}

bool is_prefix(Kind kind, Kind before) {
    if (kind == Kind::Bang || kind == Kind::Tilde) return true;
    return (kind == Kind::Minus || kind == Kind::Plus || kind == Kind::Star || kind == Kind::Amp) &&
           (is_operator(before) || before == Kind::LParen || before == Kind::LBracket ||
            before == Kind::Comma || before == Kind::KwReturn);
}

bool wants_space(Kind left, Kind right, bool prefix) {
    if (right == Kind::Comma || right == Kind::Semi || right == Kind::Colon ||
        right == Kind::RParen || right == Kind::RBracket || right == Kind::DotDot ||
        right == Kind::DotDotEq) return false;
    if (left == Kind::LParen || left == Kind::LBracket || left == Kind::Dot ||
        left == Kind::At || left == Kind::DotDot || left == Kind::DotDotEq) return false;
    if (right == Kind::Dot) return left == Kind::Comma || left == Kind::Colon ||
                                    left == Kind::LBrace || is_operator(left);
    if (right == Kind::RBrace) return left != Kind::LBrace;
    if (right == Kind::LParen) {
        return left != Kind::Ident && left != Kind::KwNew && left != Kind::KwFn &&
               left != Kind::RParen && left != Kind::RBracket;
    }
    if (right == Kind::LBracket &&
        (left == Kind::Ident || left == Kind::RBracket || left == Kind::RParen)) return false;
    if (prefix && !is_operator(right)) return false;
    // A closing bracket can be the end of a slice/array type prefix.
    if (left == Kind::RBracket && (right == Kind::Ident || right == Kind::KwDyn ||
                                  right == Kind::KwRef || right == Kind::KwOwn ||
                                  right == Kind::KwFn || right == Kind::KwMut ||
                                  right == Kind::KwVoid || right == Kind::LBracket)) return false;
    return true;
}

std::vector<Token> formatting_tokens(const std::vector<Token>& tokens, const std::vector<Span>& comments) {
    std::vector<Token> pieces;
    for (size_t i = 0; i < tokens.size(); ++i) {
        auto token = tokens[i];
        if (token.is_synthetic_semi() || token.kind == Kind::Eof || token.kind == Kind::DocComment) continue;
        if (token.kind == Kind::TemplateStart) {
            int depth = 1;
            while (depth && ++i < tokens.size()) {
                depth += tokens[i].kind == Kind::TemplateStart;
                depth -= tokens[i].kind == Kind::TemplateEnd;
            }
            token.length = tokens[i].offset + tokens[i].length - token.offset;
        }
        pieces.push_back(token);
    }
    size_t piece = 0;
    std::vector<Token> merged;
    for (auto comment : comments) {
        while (piece < pieces.size() && pieces[piece].offset < comment.offset) {
            merged.push_back(pieces[piece++]);
        }
        if (!merged.empty() && comment.offset < merged.back().offset + merged.back().length) continue;
        merged.push_back({Kind::DocComment, 0, comment.offset, comment.length});
    }
    merged.insert(merged.end(), pieces.begin() + piece, pieces.end());
    return merged;
}

std::string render(const SourceFile& src, const std::vector<Token>& pieces) {
    std::string output;
    Token previous;
    size_t end = 0;
    int indent = 0;
    bool prefix = false;
    size_t binder_end = pieces.size();
    for (size_t i = 0; i < pieces.size(); ++i) {
        const auto token = pieces[i];
        if (token.kind == Kind::Pipe && (previous.kind == Kind::FatArrow || previous.kind == Kind::KwCatch) &&
            i + 2 < pieces.size() && (pieces[i + 1].kind == Kind::Ident || pieces[i + 1].kind == Kind::Underscore) &&
            pieces[i + 2].kind == Kind::Pipe) {
            binder_end = i + 2;
        }
        const auto gap = src.text().substr(end, token.offset - end);
        const auto newlines = std::ranges::count(gap, '\n');
        const bool inside_binder = binder_end < pieces.size() && (i == binder_end || i + 1 == binder_end);
        if (token.kind == Kind::RBrace) indent = std::max(0, indent - 1);
        if (newlines || output.empty()) {
            if (!output.empty()) output.append(newlines > 1 ? 2 : 1, '\n');
            output.append(4 * indent, ' ');
        } else if (token.kind == Kind::DocComment || previous.kind == Kind::DocComment ||
                   (!inside_binder && wants_space(previous.kind, token.kind, prefix))) {
            output += ' ';
        }
        output += src.slice(token.span());
        if (token.kind == Kind::LBrace) ++indent;
        prefix = is_prefix(token.kind, previous.kind);
        previous = token;
        end = token.offset + token.length;
    }
    if (!output.empty()) output += '\n';
    return output;
}

bool same_tokens(const SourceFile& a, std::vector<Token> left, const SourceFile& b, std::vector<Token> right) {
    // A final newline may supply the optional terminator before EOF.
    auto trim_eof = [](std::vector<Token>& tokens) {
        tokens.pop_back();
        if (!tokens.empty() && tokens.back().is_synthetic_semi()) tokens.pop_back();
    };
    trim_eof(left);
    trim_eof(right);
    if (!left.empty()) left.front().flags &= ~Token::kFlagAfterNewline;
    if (!right.empty()) right.front().flags &= ~Token::kFlagAfterNewline;
    return std::ranges::equal(left, right, [&](Token x, Token y) {
        return x.kind == y.kind && x.flags == y.flags && a.slice(x.span()) == b.slice(y.span());
    });
}

}  // namespace

std::optional<std::string> Formatter::format(const SourceFile& src, DiagEngine& diagnostics) {
    std::vector<Span> comments;
    const auto tokens = Lexer(src, diagnostics).tokenize(&comments);
    AstContext ast;
    (void)Parser(src, tokens, ast, diagnostics).parse_file();
    if (diagnostics.has_errors()) return std::nullopt;

    auto output = render(src, formatting_tokens(tokens, comments));
    SourceFile formatted(src.path(), output);
    DiagEngine reparse;
    const auto formatted_tokens = Lexer(formatted, reparse).tokenize();
    AstContext formatted_ast;
    (void)Parser(formatted, formatted_tokens, formatted_ast, reparse).parse_file();
    if (reparse.has_errors() || !same_tokens(src, tokens, formatted, formatted_tokens)) {
        diagnostics.error("E0892", {}, "formatted output changes tokens or ASI boundaries");
        return std::nullopt;
    }
    return output;
}

std::string Formatter::insert_return_arrows(const SourceFile& src) {
    DiagEngine diagnostics;
    auto tokens = Lexer(src, diagnostics).tokenize();
    AstContext ast;
    (void)Parser(src, tokens, ast, diagnostics).parse_file();
    std::vector<uint32_t> offsets;
    for (const auto& diagnostic : diagnostics.diagnostics()) {
        if (diagnostic.code == "E0701") offsets.push_back(diagnostic.span.offset);
    }
    std::ranges::sort(offsets, std::greater{});
    offsets.erase(std::unique(offsets.begin(), offsets.end()), offsets.end());
    std::string output(src.text());
    for (auto offset : offsets) output.insert(offset, "-> ");
    return output;
}

}  // namespace keel
