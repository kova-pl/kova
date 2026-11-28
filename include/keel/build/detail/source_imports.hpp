#pragma once

#include "keel/build/detail/build_lex.hpp"

#include <span>

namespace keel::build::detail {

struct InvalidBuildSyntax {};

struct SourceImport {
    std::vector<std::string> path;
    Span span;
    uint32_t import_offset = 0;
};

class BuildTokenReader {
public:
    BuildTokenReader(std::string_view source, std::span<const Token> tokens)
        : source_(source), tokens_(tokens) {}

    const Token& peek(size_t ahead = 0) const {
        return tokens_[std::min(position_ + ahead, tokens_.size() - 1)];
    }

    std::string_view text(const Token& token) const { return source_.substr(token.offset, token.length); }
    bool at(TokenKind kind) const { return peek().kind == kind; }

    const Token& advance() {
        if (at(TokenKind::Eof)) throw InvalidBuildSyntax{};
        return tokens_[position_++];
    }

    bool match(TokenKind kind) {
        if (!at(kind)) return false;
        advance();
        return true;
    }

    const Token& expect(TokenKind kind) {
        if (!at(kind)) throw InvalidBuildSyntax{};
        return advance();
    }

    void skip_semis() {
        while (match(TokenKind::Semi)) {}
    }

    void skip_module_docs() {
        skip_semis();
        while (at(TokenKind::DocComment) && text(peek()).starts_with("//!")) {
            advance();
            skip_semis();
        }
    }

    // Look ahead before assigning leading annotations to a package or a declaration.
    bool package_has_annotations() {
        const auto start = position_;
        const bool annotated = skip_leading_annotations() && at(TokenKind::KwPackage);
        position_ = start;
        return annotated;
    }

    bool skip_leading_annotations() {
        if (!at(TokenKind::At)) return false;
        do {
            advance();
            expect(TokenKind::Ident);
            while (at(TokenKind::Dot) && peek(1).kind == TokenKind::Ident) {
                advance();
                advance();
            }
            if (match(TokenKind::LParen)) {
                size_t depth = 1;
                while (depth != 0) {
                    const auto kind = advance().kind;
                    if (kind == TokenKind::LParen) ++depth;
                    if (kind == TokenKind::RParen) --depth;
                }
            }
            skip_semis();
        } while (at(TokenKind::At));
        return true;
    }

    std::vector<std::string> read_path() {
        std::vector<std::string> path;
        do {
            path.emplace_back(text(expect(TokenKind::Ident)));
        } while (match(TokenKind::Dot));
        return path;
    }

    SourceImport read_import() {
        using enum TokenKind;
        SourceImport import;
        import.span.offset = peek().offset;
        match(KwLazy);
        import.import_offset = expect(KwImport).offset;
        if (at(Ident)) {
            import.path.emplace_back(text(advance()));
            while (match(Dot)) {
                if (!match(LBrace)) {
                    import.path.emplace_back(text(expect(Ident)));
                    continue;
                }
                while (match(Ident)) {
                    if (match(KwAs)) expect(Ident);
                    if (!match(Comma)) break;
                }
                expect(RBrace);
                break;
            }
        }
        if (match(KwAs)) expect(Ident);
        import.span.length = tokens_[position_ - 1].span().end() - import.span.offset;
        skip_semis();
        return import;
    }

protected:
    std::string_view source_;
    std::span<const Token> tokens_;
    size_t position_ = 0;
};

struct SourceImports {
    std::vector<std::string> package;
    std::vector<SourceImport> imports;
};

// Read the source preamble and check delimiter balance. The caller supplies
// the compiler's semantic verification for the staged source files.
inline std::optional<SourceImports> scan_source_imports(std::string_view source) {
    using enum TokenKind;
    const auto scanned = BuildLexer(source).scan();
    if (scanned.invalid) return std::nullopt;
    try {
        BuildTokenReader reader(source, scanned.tokens);
        SourceImports result;
        reader.skip_module_docs();
        if (reader.package_has_annotations()) reader.skip_leading_annotations();
        if (reader.match(KwPackage)) result.package = reader.read_path();
        reader.skip_semis();
        while (reader.at(KwImport) || reader.at(KwLazy)) {
            auto import = reader.read_import();
            if (import.path.empty()) return std::nullopt;
            result.imports.push_back(std::move(import));
        }

        std::vector<TokenKind> closes;
        while (!reader.at(Eof)) {
            const auto kind = reader.advance().kind;
            switch (kind) {
                case LParen: closes.push_back(RParen); break;
                case LBracket: closes.push_back(RBracket); break;
                case LBrace: closes.push_back(RBrace); break;
                case RParen: case RBracket: case RBrace:
                    if (closes.empty() || closes.back() != kind) return std::nullopt;
                    closes.pop_back();
                    break;
                default: break;
            }
        }
        if (closes.empty()) return result;
    } catch (const InvalidBuildSyntax&) {
    }
    return std::nullopt;
}

}  // namespace keel::build::detail
