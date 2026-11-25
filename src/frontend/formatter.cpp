#include "keel/frontend/formatter.hpp"
#include "keel/frontend/lexer.hpp"
#include "keel/frontend/parser.hpp"

#include <algorithm>
#include <cctype>
#include <sstream>
#include <string>
#include <string_view>
#include <vector>

namespace keel {
namespace {

std::string normalize_code_segment(std::string_view seg) {
    std::string out;
    out.reserve(seg.size() + 8);
    bool in_str = false;
    bool in_char = false;
    bool prev_space = false;

    auto push_space = [&]() {
        if (!out.empty() && out.back() != ' ' && out.back() != '(' && out.back() != '[' &&
            out.back() != '.' && out.back() != '@') {
            out.push_back(' ');
            prev_space = true;
        }
    };

    for (size_t i = 0; i < seg.size(); ++i) {
        char c = seg[i];
        if (in_str) {
            out.push_back(c);
            if (c == '\\' && i + 1 < seg.size()) {
                out.push_back(seg[++i]);
            } else if (c == '"') {
                in_str = false;
            }
            prev_space = false;
            continue;
        }
        if (in_char) {
            out.push_back(c);
            if (c == '\\' && i + 1 < seg.size()) {
                out.push_back(seg[++i]);
            } else if (c == '\'') {
                in_char = false;
            }
            prev_space = false;
            continue;
        }
        if (c == '"') {
            in_str = true;
            out.push_back(c);
            prev_space = false;
            continue;
        }
        if (c == '\'') {
            in_char = true;
            out.push_back(c);
            prev_space = false;
            continue;
        }
        if (c == ' ' || c == '\t') {
            if (!prev_space && !out.empty()) {
                out.push_back(' ');
                prev_space = true;
            }
            continue;
        }

        // Remove redundant space before `,`, `)`, `]`, `;`, `:`
        if (c == ',' || c == ')' || c == ']' || c == ';') {
            while (!out.empty() && out.back() == ' ') out.pop_back();
            out.push_back(c);
            prev_space = false;
            if (c == ',' && i + 1 < seg.size() && seg[i + 1] != ' ' && seg[i + 1] != ')' &&
                seg[i + 1] != ']' && seg[i + 1] != '}') {
                out.push_back(' ');
                prev_space = true;
            }
            continue;
        }

        if (c == '(' && out.ends_with("new ")) {
            const auto start = out.size() - 4;
            if (start == 0 || (!std::isalnum(static_cast<unsigned char>(out[start - 1])) && out[start - 1] != '_')) {
                out.pop_back();
            }
        }

        // Ensure single space before `{` when preceded by identifier/paren/bracket
        if (c == '{') {
            if (!out.empty() && out.back() != ' ' && out.back() != '(' && out.back() != '[' &&
                out.back() != '{') {
                out.push_back(' ');
            }
            out.push_back('{');
            prev_space = false;
            continue;
        }

        if ((c == '=' || c == '-') && i + 1 < seg.size() && seg[i + 1] == '>') {
            push_space();
            out.push_back(c);
            out.push_back('>');
            ++i;
            if (i + 1 < seg.size() && seg[i + 1] != ' ') {
                out.push_back(' ');
                prev_space = true;
            } else {
                prev_space = false;
            }
            continue;
        }

        // Normalize `==`, `!=`, `<=`, `>=`, `+=`, `-=`, `*=`, `/=`, `++`
        if (i + 1 < seg.size()) {
            char n = seg[i + 1];
            if ((c == '=' && n == '=') || (c == '!' && n == '=') || (c == '<' && n == '=') ||
                (c == '>' && n == '=') || (c == '+' && n == '=') || (c == '-' && n == '=') ||
                (c == '*' && n == '=') || (c == '/' && n == '=') || (c == '+' && n == '+')) {
                push_space();
                out.push_back(c);
                out.push_back(n);
                ++i;
                if (i + 1 < seg.size() && seg[i + 1] != ' ') {
                    out.push_back(' ');
                    prev_space = true;
                } else {
                    prev_space = false;
                }
                continue;
            }
        }

        // Normalize standalone `=`
        if (c == '=' && (i == 0 || (seg[i - 1] != '=' && seg[i - 1] != '!' && seg[i - 1] != '<' &&
                                    seg[i - 1] != '>' && seg[i - 1] != '+' && seg[i - 1] != '-' &&
                                    seg[i - 1] != '*' && seg[i - 1] != '/'))) {
            push_space();
            out.push_back('=');
            if (i + 1 < seg.size() && seg[i + 1] != ' ') {
                out.push_back(' ');
                prev_space = true;
            } else {
                prev_space = false;
            }
            continue;
        }

        // Normalize `:` -> `: ` (except `::`)
        if (c == ':' && (i + 1 >= seg.size() || seg[i + 1] != ':') &&
            (i == 0 || seg[i - 1] != ':')) {
            while (!out.empty() && out.back() == ' ') out.pop_back();
            out.push_back(':');
            if (i + 1 < seg.size() && seg[i + 1] != ' ' && seg[i + 1] != ')') {
                out.push_back(' ');
                prev_space = true;
            } else {
                prev_space = false;
            }
            continue;
        }

        out.push_back(c);
        prev_space = false;
    }

    while (!out.empty() && out.back() == ' ') out.pop_back();
    return out;
}

std::string normalize_line(std::string_view line) {
    if (line.empty()) return {};
    if (line.size() >= 2 && line[0] == '/' && line[1] == '/') {
        return std::string(line);
    }
    // Split trailing line comment outside strings
    bool in_str = false;
    size_t comment_pos = std::string_view::npos;
    for (size_t i = 0; i < line.size(); ++i) {
        if (line[i] == '"' && (i == 0 || line[i - 1] != '\\')) {
            in_str = !in_str;
        } else if (!in_str && line[i] == '/' && i + 1 < line.size() && line[i + 1] == '/') {
            comment_pos = i;
            break;
        }
    }
    if (comment_pos == std::string_view::npos) {
        return normalize_code_segment(line);
    }
    std::string code = normalize_code_segment(line.substr(0, comment_pos));
    std::string_view comment = line.substr(comment_pos);
    if (code.empty()) return std::string(comment);
    return code + " " + std::string(comment);
}

}  // namespace

// Canonical token-aware + brace-indentation formatter that preserves doc/line
// comments, normalizes spacing and 4-space indentation idempotently.
std::string Formatter::format(const SourceFile& src) {
    std::string_view text = src.text();
    std::vector<std::string> lines;
    size_t pos = 0;
    while (pos <= text.size()) {
        size_t nl = text.find('\n', pos);
        std::string_view raw = (nl == std::string_view::npos)
                                   ? text.substr(pos)
                                   : text.substr(pos, nl - pos);
        while (!raw.empty() && (raw.back() == '\r' || raw.back() == ' ' || raw.back() == '\t')) {
            raw.remove_suffix(1);
        }
        while (!raw.empty() && (raw.front() == ' ' || raw.front() == '\t')) {
            raw.remove_prefix(1);
        }
        lines.push_back(normalize_line(raw));
        if (nl == std::string_view::npos) break;
        pos = nl + 1;
    }

    while (!lines.empty() && lines.back().empty()) {
        lines.pop_back();
    }

    std::ostringstream out;
    int indent = 0;
    bool prev_blank = false;

    for (const auto& line : lines) {
        if (line.empty()) {
            if (!prev_blank && out.tellp() > 0) {
                out << "\n";
                prev_blank = true;
            }
            continue;
        }
        prev_blank = false;

        int line_indent = indent;
        if (!line.empty() && line.front() == '}') {
            line_indent = std::max(0, indent - 1);
        }

        for (int i = 0; i < line_indent; ++i) out << "    ";
        out << line << "\n";

        bool in_str = false;
        for (size_t i = 0; i < line.size(); ++i) {
            char c = line[i];
            if (!in_str && c == '/' && i + 1 < line.size() && line[i + 1] == '/') break;
            if (c == '"' && (i == 0 || line[i - 1] != '\\')) {
                in_str = !in_str;
                continue;
            }
            if (in_str) continue;
            if (c == '{') ++indent;
            else if (c == '}') indent = std::max(0, indent - 1);
        }
    }

    return out.str();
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
