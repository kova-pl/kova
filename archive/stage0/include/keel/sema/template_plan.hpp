#pragma once

#include "keel/frontend/ast.hpp"

#include <cctype>
#include <optional>
#include <variant>

namespace keel::sema {

struct CommandWord {
    std::vector<std::variant<std::string, size_t>> pieces;
};

struct TemplatePlan {
    std::string sql;
    std::vector<CommandWord> command;
};


inline std::optional<std::string> plan_sql(const TemplateExpr& expr) {
    enum class Mode { Code, String, QuotedIdent, LineComment, BlockComment, DollarQuote };
    Mode mode = Mode::Code;
    size_t comment_depth = 0;
    bool has_code = false;
    std::string dollar;
    std::string sql;
    for (size_t piece = 0; piece < expr.parts.size(); ++piece) {
        const auto& part = expr.parts[piece];
        for (size_t i = 0; i < part.size(); ++i) {
            const char c = part[i];
            const char next = i + 1 < part.size() ? part[i + 1] : 0;
            if (c == 0) return std::nullopt;
            if (mode == Mode::DollarQuote) {
                if (std::string_view(part).substr(i).starts_with(dollar)) {
                    i += dollar.size() - 1;
                    mode = Mode::Code;
                }
            } else if (mode == Mode::LineComment) {
                if (c == '\n' || c == '\r') mode = Mode::Code;
            } else if (mode == Mode::BlockComment) {
                if (c == '*' && next == '/') { ++i; if (--comment_depth == 0) mode = Mode::Code; }
                else if (c == '/' && next == '*') { ++i; ++comment_depth; }
            } else if (mode == Mode::String || mode == Mode::QuotedIdent) {
                const char terminator = mode == Mode::String ? '\'' : '"';
                if (c == '\\' && next && mode == Mode::String) {
                    ++i;
                } else if (c == terminator) {
                    if (next == terminator) ++i;
                    else mode = Mode::Code;
                }
            } else if (c == '-' && next == '-') {
                ++i;
                mode = Mode::LineComment;
            } else if (c == '/' && next == '*') {
                ++i;
                comment_depth = 1;
                mode = Mode::BlockComment;
            } else if (c == '\'' || c == '"') {
                mode = c == '\'' ? Mode::String : Mode::QuotedIdent;
            } else if (c == '$') {
                size_t end = i + 1;
                if (std::isdigit(static_cast<unsigned char>(next))) return std::nullopt;
                while (end < part.size() && (std::isalnum(static_cast<unsigned char>(part[end])) || part[end] == '_'))
                    ++end;
                if (end < part.size() && part[end] == '$') {
                    dollar = part.substr(i, end - i + 1);
                    i = end;
                    mode = Mode::DollarQuote;
                }
            } else if (!std::isspace(static_cast<unsigned char>(c)) && c != ';') {
                has_code = true;
            }
        }
        sql += part;
        if (piece < expr.holes.size()) {
            const auto ident = [](char c) { return std::isalnum(static_cast<unsigned char>(c)) || c == '_' || c == '$'; };
            if (mode != Mode::Code || (!part.empty() && ident(part.back())) ||
                (piece + 1 < expr.parts.size() && !expr.parts[piece + 1].empty() && ident(expr.parts[piece + 1][0])))
                return std::nullopt;
            sql += "$" + std::to_string(piece + 1);
        }
    }
    if (!has_code || (mode != Mode::Code && mode != Mode::LineComment)) return std::nullopt;
    return sql;
}

inline std::optional<std::vector<CommandWord>> plan_command(const TemplateExpr& expr) {
    std::vector<CommandWord> words;
    CommandWord word;
    std::string literal;
    char quote = 0;
    bool escaped = false;
    bool started = false;
    const auto collect_literal = [&] {
        if (!literal.empty()) {
            word.pieces.emplace_back(std::move(literal));
            literal.clear();
        }
    };
    const auto finish = [&] {
        if (!started) return;
        collect_literal();
        words.push_back(std::move(word));
        word = {};
        started = false;
    };
    for (size_t piece = 0; piece < expr.parts.size(); ++piece) {
        for (char c : expr.parts[piece]) {
            if (c == 0) return std::nullopt;
            if (escaped) {
                literal += c;
                escaped = false;
            } else if (c == '\\' && quote != '\'') {
                started = true;
                escaped = true;
            } else if (quote) {
                if (c == quote) quote = 0;
                else literal += c;
            } else if (c == '\'' || c == '"') {
                quote = c;
                started = true;
            } else if (std::isspace(static_cast<unsigned char>(c))) {
                finish();
            } else {
                literal += c;
                started = true;
            }
        }
        if (piece < expr.holes.size()) {
            if (words.empty() || escaped) return std::nullopt;
            collect_literal();
            word.pieces.emplace_back(piece);
            started = true;
        }
    }
    if (quote || escaped) return std::nullopt;
    finish();
    if (words.empty() || words.front().pieces.empty()) return std::nullopt;
    return words;
}

}  // namespace keel::sema
