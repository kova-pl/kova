#include "keel/frontend/formatter.hpp"
#include "keel/frontend/lexer.hpp"
#include "keel/frontend/parser.hpp"

#include <algorithm>
#include <cstdint>
#include <limits>
#include <optional>
#include <string>
#include <string_view>
#include <unordered_map>
#include <unordered_set>
#include <utility>
#include <vector>

namespace keel {
namespace {

using Kind = TokenKind;

constexpr size_t kColumnLimit = 100;
constexpr size_t kIndentWidth = 4;
constexpr size_t kNoMatch = std::numeric_limits<size_t>::max();

bool is_operator(Kind kind) {
    return kind == Kind::Arrow || kind == Kind::FatArrow ||
           (kind >= Kind::Plus && kind <= Kind::ShrEq);
}

bool is_prefix(Kind kind, Kind before) {
    if (kind == Kind::Bang || kind == Kind::Tilde) return true;
    return (kind == Kind::Minus || kind == Kind::Plus || kind == Kind::Star || kind == Kind::Amp) &&
           (is_operator(before) || before == Kind::LParen || before == Kind::LBracket ||
            before == Kind::Comma || before == Kind::Colon || before == Kind::KwAs ||
            before == Kind::KwReturn || before == Kind::KwDefer || before == Kind::KwErrdefer ||
            before == Kind::LBrace || before == Kind::RBracket ||
            before == Kind::DotDot || before == Kind::DotDotEq || before == Kind::Semi ||
            before == Kind::KwIf || before == Kind::KwWhile ||
            before == Kind::KwMatch || before == Kind::KwIn || before == Kind::Eof);
}

bool wants_space(Kind left, Kind right, bool prefix) {
    if (right == Kind::Comma || right == Kind::Semi || right == Kind::Colon ||
        right == Kind::ColonColon ||
        right == Kind::RParen || right == Kind::RBracket || right == Kind::DotDot ||
        right == Kind::DotDotEq) return false;
    if (left == Kind::LParen || left == Kind::LBracket || left == Kind::Dot ||
        left == Kind::ColonColon ||
        left == Kind::At || left == Kind::DotDot || left == Kind::DotDotEq) return false;
    if (right == Kind::Dot) return left == Kind::Comma || left == Kind::Colon ||
                                    left == Kind::LBrace || left == Kind::KwDefer ||
                                    left == Kind::KwErrdefer || is_operator(left);
    if (right == Kind::RBrace) return left != Kind::LBrace;
    if (right == Kind::LParen) {
        return left != Kind::Ident && left != Kind::KwNew && left != Kind::KwFn &&
               left != Kind::KwContext && left != Kind::KwImport &&
               left != Kind::RParen && left != Kind::RBracket;
    }
    if (right == Kind::LBracket &&
        (left == Kind::Ident || left == Kind::RBracket || left == Kind::RParen ||
         left == Kind::KwImpl)) return false;
    if (prefix && !is_operator(right)) return false;
    // A closing bracket can be the end of a slice/array type prefix.
    if (left == Kind::RBracket && (right == Kind::Ident || right == Kind::KwDyn ||
                                  right == Kind::KwRef || right == Kind::KwOwn ||
                                  right == Kind::KwFn || right == Kind::KwMut ||
                                  right == Kind::KwVoid || right == Kind::LBracket)) return false;
    return true;
}

bool is_open(Kind kind) {
    return kind == Kind::LParen || kind == Kind::LBracket || kind == Kind::LBrace;
}

bool is_close(Kind kind) {
    return kind == Kind::RParen || kind == Kind::RBracket || kind == Kind::RBrace;
}

bool closes(Kind open, Kind close) {
    return (open == Kind::LParen && close == Kind::RParen) ||
           (open == Kind::LBracket && close == Kind::RBracket) ||
           (open == Kind::LBrace && close == Kind::RBrace);
}

struct Piece {
    Kind kind = Kind::Eof;
    std::string text;
    uint32_t offset = 0;
    bool comment = false;
    size_t id = 0;

    [[nodiscard]] uint32_t end_offset() const {
        return offset + static_cast<uint32_t>(text.size());
    }
};

std::vector<Piece> build_pieces(const SourceFile& src, const std::vector<Token>& tokens,
                                const std::vector<Span>& comments) {
    std::vector<Piece> raw;
    for (size_t i = 0; i < tokens.size(); ++i) {
        const auto token = tokens[i];
        if (token.is_synthetic_semi() || token.kind == Kind::Eof ||
            token.kind == Kind::DocComment || token.kind == Kind::Newline) {
            continue;
        }
        if (token.kind == Kind::TemplateStart) {
            int depth = 1;
            size_t close = i;
            while (depth && ++close < tokens.size()) {
                depth += tokens[close].kind == Kind::TemplateStart;
                depth -= tokens[close].kind == Kind::TemplateEnd;
            }
            if (close >= tokens.size()) continue;
            const uint32_t end = tokens[close].offset + tokens[close].length;
            const uint32_t length = end - token.offset;
            Piece piece;
            piece.kind = token.kind;
            piece.offset = token.offset;
            piece.text = std::string(src.slice(Span{token.offset, length}));
            raw.push_back(std::move(piece));
            i = close;
            continue;
        }
        Piece piece;
        piece.kind = token.kind;
        piece.offset = token.offset;
        piece.text = std::string(src.slice(token.span()));
        raw.push_back(std::move(piece));
    }

    std::vector<Piece> merged;
    merged.reserve(raw.size() + comments.size());
    size_t piece = 0;
    for (const auto comment : comments) {
        while (piece < raw.size() && raw[piece].offset < comment.offset) {
            merged.push_back(std::move(raw[piece++]));
        }
        if (!merged.empty() && comment.offset < merged.back().end_offset()) continue;
        Piece comment_piece;
        comment_piece.kind = Kind::DocComment;
        comment_piece.offset = comment.offset;
        comment_piece.text = std::string(src.slice(comment));
        comment_piece.comment = true;
        merged.push_back(std::move(comment_piece));
    }
    while (piece < raw.size()) merged.push_back(std::move(raw[piece++]));
    for (size_t i = 0; i < merged.size(); ++i) merged[i].id = i;
    return merged;
}

bool validate_delimiters(const std::vector<Piece>& pieces, DiagEngine& diagnostics,
                         std::vector<size_t>* matches = nullptr) {
    std::vector<size_t> stack;
    std::vector<size_t> match(pieces.size(), kNoMatch);
    size_t before = diagnostics.error_count();
    for (size_t i = 0; i < pieces.size(); ++i) {
        const auto& piece = pieces[i];
        if (piece.comment) continue;
        const Span span{piece.offset, static_cast<uint32_t>(piece.text.size())};
        if (is_open(piece.kind)) {
            stack.push_back(i);
            continue;
        }
        if (!is_close(piece.kind)) continue;
        if (stack.empty()) {
            diagnostics.error("E0890", span, "unexpected `" +
                                                    std::string(token_kind_name(piece.kind)) +
                                                    "` without a matching opening delimiter");
            continue;
        }
        const size_t open = stack.back();
        if (!closes(pieces[open].kind, piece.kind)) {
            diagnostics.error("E0890", span, "mismatched delimiters: `" +
                                                    std::string(token_kind_name(pieces[open].kind)) +
                                                    "` closed by `" +
                                                    std::string(token_kind_name(piece.kind)) + "`");
            stack.pop_back();
            continue;
        }
        stack.pop_back();
        match[open] = i;
        match[i] = open;
    }
    for (const size_t open : stack) {
        const auto& piece = pieces[open];
        diagnostics.error("E0890", Span{piece.offset, static_cast<uint32_t>(piece.text.size())},
                          "unclosed `" + std::string(token_kind_name(piece.kind)) + "`");
    }
    if (matches) *matches = std::move(match);
    return diagnostics.error_count() == before;
}

struct SpacingHints {
    std::vector<bool> tight_after_rbracket;
    std::vector<bool> compact_brace;
};

SpacingHints compute_spacing_hints(const std::vector<Piece>& pieces,
                                   const std::vector<size_t>& matches) {
    SpacingHints hints;
    hints.tight_after_rbracket.assign(pieces.size(), false);
    hints.compact_brace.assign(pieces.size(), false);
    for (size_t open = 0; open < pieces.size(); ++open) {
        if (pieces[open].comment) continue;
        if (pieces[open].kind != Kind::LBracket && pieces[open].kind != Kind::LBrace) continue;
        const size_t close = matches[open];
        if (close == kNoMatch) continue;
        Kind before = Kind::Eof;
        for (size_t i = open; i > 0; --i) {
            if (!pieces[i - 1].comment) {
                before = pieces[i - 1].kind;
                break;
            }
        }
        if (pieces[open].kind == Kind::LBracket) {
            const bool generic = before == Kind::Ident || before == Kind::RBracket ||
                                 before == Kind::RParen || before == Kind::KwImpl;
            hints.tight_after_rbracket[close] = !generic;
        } else if (before == Kind::Dot) {
            hints.compact_brace[open] = true;
            hints.compact_brace[close] = true;
        }
    }
    return hints;
}

struct Layout {
    std::unordered_map<size_t, uint8_t> breaks;
    std::unordered_set<size_t> trailing_comma_after;
};

struct LineInfo {
    size_t begin = 0;
    size_t end = 0;
    uint32_t indent = 0;
    uint32_t width = 0;
    bool complex = false;
};

struct Rendered {
    std::string text;
    std::vector<LineInfo> lines;
};

Rendered render_layout(const std::vector<Piece>& pieces, const std::vector<bool>& gap_no_space,
                       const SpacingHints& hints, const Layout& layout) {
    Rendered rendered;
    auto& text = rendered.text;
    std::vector<uint32_t> delimiter_indent;
    uint32_t current_indent = 0;
    Kind previous = Kind::Eof;
    Kind before_previous = Kind::Eof;
    size_t previous_index = kNoMatch;
    bool have_previous = false;
    bool previous_comment = false;
    LineInfo line;
    bool line_open = false;
    uint32_t column = 0;

    const auto finish_line = [&](size_t end_index) {
        if (!line_open) return;
        line.end = end_index;
        line.width = column;
        rendered.lines.push_back(line);
        line_open = false;
    };

    for (size_t i = 0; i < pieces.size(); ++i) {
        const auto& piece = pieces[i];

        const auto break_it = layout.breaks.find(piece.id);
        const uint8_t requested = break_it == layout.breaks.end() ? 0 : break_it->second;
        const bool new_line = i == 0 || requested > 0;
        if (new_line) {
            if (!text.empty()) {
                text.append(requested > 1 ? 2 : 1, '\n');
                finish_line(i);
            }
            uint32_t indent = 0;
            if (!delimiter_indent.empty()) {
                indent = is_close(piece.kind) ? delimiter_indent.back()
                                              : delimiter_indent.back() + kIndentWidth;
            }
            line = LineInfo{};
            line.begin = i;
            line.indent = indent;
            line_open = true;
            text.append(line.indent, ' ');
            column = line.indent;
            current_indent = indent;
        } else if (!text.empty()) {
            bool space = false;
            if (piece.comment || previous_comment) {
                space = true;
            } else if (!gap_no_space[i]) {
                const bool prefix = have_previous && is_prefix(previous, before_previous);
                space = wants_space(previous, piece.kind, prefix);
                if (piece.kind == Kind::LBracket && before_previous == Kind::KwRef &&
                    pieces[previous_index].text == "frozen" &&
                    piece.offset > pieces[previous_index].end_offset()) {
                    space = true;
                } else if (piece.kind == Kind::Ident && previous_index != kNoMatch &&
                    pieces[previous_index].kind == Kind::RBracket) {
                    space = !hints.tight_after_rbracket[previous_index];
                } else if (have_previous && previous == Kind::RBracket &&
                           is_prefix(piece.kind, previous)) {
                    space = false;
                } else if (piece.kind == Kind::Ident && previous_index != kNoMatch &&
                           hints.compact_brace[previous_index]) {
                    space = false;
                } else if (piece.kind == Kind::RBrace && hints.compact_brace[i]) {
                    space = false;
                }
            }
            if (space) {
                text += ' ';
                ++column;
            }
        }

        text += piece.text;
        if (piece.text.find('\n') != std::string::npos) {
            line.complex = true;
            column = static_cast<uint32_t>(piece.text.size() - piece.text.rfind('\n') - 1);
        } else {
            column += static_cast<uint32_t>(piece.text.size());
        }
        if (layout.trailing_comma_after.contains(piece.id)) {
            text += ',';
            ++column;
        }

        if (is_open(piece.kind)) {
            delimiter_indent.push_back(current_indent);
        } else if (is_close(piece.kind) && !delimiter_indent.empty()) {
            delimiter_indent.pop_back();
        }

        before_previous = previous;
        previous = piece.kind;
        previous_index = piece.comment ? previous_index : i;
        have_previous = true;
        previous_comment = piece.comment;
    }
    if (!text.empty()) {
        finish_line(pieces.size());
        text += '\n';
    }
    return rendered;
}

struct Split {
    size_t open = 0;
    size_t close = 0;
};

size_t top_level_commas(const std::vector<Piece>& pieces, size_t open, size_t close,
                        std::vector<size_t>* commas = nullptr) {
    int depth = 0;
    size_t count = 0;
    for (size_t i = open + 1; i < close; ++i) {
        const auto& piece = pieces[i];
        if (piece.comment) continue;
        if (is_open(piece.kind)) {
            ++depth;
        } else if (is_close(piece.kind)) {
            depth = std::max(0, depth - 1);
        } else if (depth == 0 && piece.kind == Kind::Comma) {
            ++count;
            if (commas) commas->push_back(i);
        }
    }
    return count;
}

std::optional<Split> find_split(const std::vector<Piece>& pieces, const std::vector<size_t>& match,
                                const std::vector<int>& depth_at, const LineInfo& line) {
    std::optional<Split> best;
    for (size_t open = line.begin; open < line.end; ++open) {
        if (pieces[open].comment || !is_open(pieces[open].kind)) continue;
        const size_t close = match[open];
        if (close == kNoMatch || close >= line.end || close <= open + 1) continue;
        if (top_level_commas(pieces, open, close) == 0) continue;
        if (!best || depth_at[open] < depth_at[best->open] ||
            (depth_at[open] == depth_at[best->open] && open < best->open)) {
            best = Split{open, close};
        }
    }
    return best;
}

bool mark_continuation_split(const std::vector<Piece>& pieces, const std::vector<size_t>& match,
                             const LineInfo& line, Layout& layout) {
    size_t enclosing = kNoMatch;
    for (size_t open = 0; open < pieces.size(); ++open) {
        if (pieces[open].comment || !is_open(pieces[open].kind)) continue;
        const size_t close = match[open];
        if (close == kNoMatch || open >= line.end || close < line.end) continue;
        if (enclosing == kNoMatch || open > enclosing) enclosing = open;
    }
    if (enclosing == kNoMatch) return false;

    const size_t close = match[enclosing];
    std::vector<size_t> commas;
    int depth = 0;
    for (size_t i = enclosing + 1; i < close; ++i) {
        const auto& piece = pieces[i];
        if (piece.comment) continue;
        if (is_open(piece.kind)) {
            ++depth;
        } else if (is_close(piece.kind)) {
            depth = std::max(0, depth - 1);
        } else if (depth == 0 && piece.kind == Kind::Comma && i >= line.begin && i < line.end) {
            commas.push_back(i);
        }
    }

    bool changed = false;
    for (const size_t comma : commas) {
        size_t next = comma + 1;
        while (next < line.end && pieces[next].comment) ++next;
        if (next >= line.end) continue;
        const auto current = layout.breaks.find(pieces[next].id);
        if (current == layout.breaks.end() || current->second == 0) {
            layout.breaks[pieces[next].id] = 1;
            changed = true;
        }
    }
    return changed;
}

void mark_split(const std::vector<Piece>& pieces, const Split& split, Layout& layout) {
    const size_t open = split.open;
    const size_t close = split.close;
    if (open + 1 < close) layout.breaks[pieces[open + 1].id] = 1;

    std::vector<size_t> commas;
    (void)top_level_commas(pieces, open, close, &commas);
    for (const size_t comma : commas) {
        size_t next = comma + 1;
        while (next < close && pieces[next].comment) ++next;
        if (next < close) layout.breaks[pieces[next].id] = 1;
    }
    layout.breaks[pieces[close].id] = 1;

    size_t last = close;
    while (last > open + 1) {
        --last;
        if (!pieces[last].comment) break;
    }
    if (last > open && !pieces[last].comment && pieces[last].kind != Kind::Comma) {
        layout.trailing_comma_after.insert(pieces[last].id);
    }
}

std::vector<size_t> line_of_piece(const std::vector<Piece>& pieces, const Rendered& rendered) {
    std::vector<size_t> line_of(pieces.size(), 0);
    for (size_t line = 0; line < rendered.lines.size(); ++line) {
        const auto& info = rendered.lines[line];
        for (size_t i = info.begin; i < info.end && i < pieces.size(); ++i) line_of[i] = line;
    }
    return line_of;
}

bool add_missing_trailing_commas(const std::vector<Piece>& pieces, const std::vector<size_t>& match,
                                 const Rendered& rendered, Layout& layout) {
    const auto line_of = line_of_piece(pieces, rendered);
    bool changed = false;
    for (size_t open = 0; open < pieces.size(); ++open) {
        if (pieces[open].comment || !is_open(pieces[open].kind)) continue;
        const size_t close = match[open];
        if (close == kNoMatch) continue;
        if (line_of[open] == line_of[close]) continue;
        if (top_level_commas(pieces, open, close) == 0) continue;

        size_t last = close;
        while (last > open + 1) {
            --last;
            if (!pieces[last].comment) break;
        }
        if (last <= open || pieces[last].comment || pieces[last].kind == Kind::Comma) continue;
        if (layout.trailing_comma_after.insert(pieces[last].id).second) changed = true;
        layout.breaks[pieces[close].id] = 1;
    }
    return changed;
}

Layout compute_layout(const SourceFile& src, const std::vector<Piece>& pieces,
                      const std::vector<size_t>& match, const SpacingHints& hints,
                      std::vector<bool>& gap_no_space) {
    Layout layout;
    uint32_t previous_end = 0;
    for (size_t i = 0; i < pieces.size(); ++i) {
        const auto& piece = pieces[i];
        const auto gap = src.text().substr(previous_end, piece.offset - previous_end);
        const auto newlines = std::ranges::count(gap, '\n');
        if (newlines > 0) layout.breaks[piece.id] = newlines > 1 ? 2 : 1;
        previous_end = piece.end_offset();
    }

    gap_no_space.assign(pieces.size(), false);
    for (size_t i = 0; i < pieces.size(); ++i) {
        if (pieces[i].kind != Kind::Pipe) continue;
        bool binder = i == 0;
        if (!binder) {
            Kind before = Kind::Eof;
            for (size_t back = i; back > 0; --back) {
                if (!pieces[back - 1].comment) {
                    before = pieces[back - 1].kind;
                    break;
                }
            }
            switch (before) {
                case Kind::Eq:
                case Kind::LParen:
                case Kind::LBracket:
                case Kind::LBrace:
                case Kind::Comma:
                case Kind::KwReturn:
                case Kind::KwIn:
                case Kind::KwElse:
                case Kind::FatArrow:
                case Kind::KwCatch:
                case Kind::KwMove:
                case Kind::Arrow:
                case Kind::Semi:
                case Kind::Colon:
                    binder = true;
                    break;
                default:
                    break;
            }
        }
        if (!binder) continue;
        int depth = 0;
        for (size_t close = i + 1; close < pieces.size() && close <= i + 64; ++close) {
            const auto& piece = pieces[close];
            if (piece.comment) continue;
            if (is_open(piece.kind)) {
                ++depth;
            } else if (is_close(piece.kind)) {
                if (depth == 0) break;
                --depth;
            } else if (piece.kind == Kind::Semi) {
                break;
            } else if (depth == 0 && piece.kind == Kind::Pipe) {
                if (close > i + 1) gap_no_space[i + 1] = true;
                gap_no_space[close] = true;
                break;
            }
        }
    }

    std::vector<int> depth_at(pieces.size(), 0);
    int depth = 0;
    for (size_t i = 0; i < pieces.size(); ++i) {
        if (is_close(pieces[i].kind)) depth = std::max(0, depth - 1);
        depth_at[i] = depth;
        if (is_open(pieces[i].kind)) ++depth;
    }

    const size_t limit = pieces.size() * 4 + 64;
    for (size_t iteration = 0; iteration < limit; ++iteration) {
        const auto rendered = render_layout(pieces, gap_no_space, hints, layout);
        bool changed = false;
        for (size_t index = 0; index < rendered.lines.size(); ++index) {
            const auto& line = rendered.lines[index];
            if (line.complex || line.width <= kColumnLimit) continue;
            if (mark_continuation_split(pieces, match, line, layout)) {
                changed = true;
                continue;
            }
            const auto split = find_split(pieces, match, depth_at, line);
            if (!split) continue;
            mark_split(pieces, *split, layout);
            changed = true;
        }
        if (changed) continue;
        if (add_missing_trailing_commas(pieces, match, rendered, layout)) continue;
        break;
    }
    return layout;
}

std::string_view trim_left(std::string_view text) {
    const auto start = text.find_first_not_of(" \t");
    return start == std::string_view::npos ? std::string_view{} : text.substr(start);
}

bool is_top_level(std::string_view line) {
    return !line.empty() && line.front() != ' ' && line.front() != '\t';
}

bool is_comment_line(std::string_view line) {
    const auto trimmed = trim_left(line);
    return trimmed.starts_with("//") || trimmed.starts_with("/*");
}

bool is_import_line(std::string_view line) {
    return is_top_level(line) &&
        (line.starts_with("import ") || line.starts_with("lazy import "));
}

std::string import_spec(std::string_view line) {
    auto trimmed = trim_left(line);
    if (trimmed.starts_with("lazy ")) trimmed.remove_prefix(5);
    trimmed.remove_prefix(std::string_view("import ").size());
    const auto end = trimmed.find_first_of(" \t");
    return std::string(end == std::string_view::npos ? trimmed : trimmed.substr(0, end));
}

bool is_std_import(std::string_view spec) {
    return spec == "std" || spec.starts_with("std.");
}

std::vector<std::string> split_lines(std::string_view text) {
    std::vector<std::string> lines;
    size_t start = 0;
    while (start < text.size()) {
        const auto newline = text.find('\n', start);
        if (newline == std::string_view::npos) {
            lines.emplace_back(text.substr(start));
            break;
        }
        lines.emplace_back(text.substr(start, newline - start));
        start = newline + 1;
    }
    return lines;
}

struct ImportEntry {
    std::vector<std::string> leading;
    std::vector<std::string> body;
    std::string spec;
};

void sort_group(std::vector<ImportEntry>& group) {
    std::ranges::stable_sort(group, [](const ImportEntry& left, const ImportEntry& right) {
        if (left.spec != right.spec) return left.spec < right.spec;
        return left.body < right.body;
    });
    std::vector<ImportEntry> unique;
    for (auto& entry : group) {
        if (!unique.empty() && unique.back().spec == entry.spec && unique.back().body == entry.body) {
            for (auto& comment : entry.leading) {
                if (std::ranges::find(unique.back().leading, comment) == unique.back().leading.end()) {
                    unique.back().leading.push_back(std::move(comment));
                }
            }
            continue;
        }
        unique.push_back(std::move(entry));
    }
    group = std::move(unique);
}

void append_entry(std::vector<std::string>& lines, const ImportEntry& entry) {
    lines.insert(lines.end(), entry.leading.begin(), entry.leading.end());
    lines.insert(lines.end(), entry.body.begin(), entry.body.end());
}

int brace_delta(std::string_view line) {
    int depth = 0;
    char quote = '\0';
    for (std::size_t i = 0; i < line.size(); ++i) {
        const char ch = line[i];
        if (quote != '\0') {
            if (ch == '\\') {
                ++i;
            } else if (ch == quote) {
                quote = '\0';
            }
            continue;
        }
        if (ch == '"' || ch == '\'') {
            quote = ch;
        } else if (ch == '/' && i + 1 < line.size() && line[i + 1] == '/') {
            break;
        } else if (ch == '{') {
            ++depth;
        } else if (ch == '}') {
            --depth;
        }
    }
    return depth;
}

std::string sort_imports(std::string_view text) {
    auto lines = split_lines(text);
    std::vector<std::string> output;
    size_t index = 0;
    while (index < lines.size()) {
        if (!is_import_line(lines[index])) {
            output.push_back(std::move(lines[index++]));
            continue;
        }

        std::vector<ImportEntry> entries;
        std::vector<std::string> pending;
        while (!output.empty() && is_top_level(output.back()) && is_comment_line(output.back()) &&
               !trim_left(output.back()).starts_with("//!")) {
            pending.insert(pending.begin(), std::move(output.back()));
            output.pop_back();
        }

        size_t cursor = index;
        while (cursor < lines.size()) {
            if (is_top_level(lines[cursor]) && is_comment_line(lines[cursor])) {
                pending.push_back(std::move(lines[cursor++]));
            } else if (is_import_line(lines[cursor])) {
                ImportEntry entry;
                entry.leading = std::move(pending);
                pending.clear();
                int balance = 0;
                do {
                    balance += brace_delta(lines[cursor]);
                    entry.body.push_back(std::move(lines[cursor++]));
                } while (cursor < lines.size() && balance > 0);
                entry.spec = import_spec(entry.body.front());
                entries.push_back(std::move(entry));
            } else {
                break;
            }
        }

        std::vector<ImportEntry> stdlib;
        std::vector<ImportEntry> external;
        for (auto& entry : entries) {
            (is_std_import(entry.spec) ? stdlib : external).push_back(std::move(entry));
        }
        sort_group(stdlib);
        sort_group(external);

        for (const auto& entry : stdlib) append_entry(output, entry);
        if (!stdlib.empty() && !external.empty()) output.emplace_back();
        for (const auto& entry : external) append_entry(output, entry);
        for (auto& comment : pending) output.push_back(std::move(comment));
        index = cursor;
    }

    std::string result;
    for (const auto& line : output) {
        result += line;
        result += '\n';
    }
    return result;
}

struct TokenKey {
    Kind kind = Kind::Eof;
    std::string text;

    bool operator==(const TokenKey& other) const {
        return kind == other.kind && text == other.text;
    }
};

struct TokenSummary {
    std::vector<TokenKey> body;
    std::vector<std::string> imports;
    std::vector<std::string> comments;
};

TokenSummary summarize(const SourceFile& src, const std::vector<Token>& tokens,
                       const std::vector<Span>& comments) {
    TokenSummary summary;
    for (const auto comment : comments) summary.comments.emplace_back(src.slice(comment));

    int brace = 0;
    for (size_t i = 0; i < tokens.size(); ++i) {
        const auto& token = tokens[i];
        if (token.kind == Kind::Eof) break;
        if (token.kind == Kind::Newline || token.kind == Kind::DocComment) continue;
        if (brace == 0 && (token.kind == Kind::KwImport || token.kind == Kind::KwLazy)) {
            std::string spec;
            if (token.kind == Kind::KwLazy) {
                spec = "lazy ";
                ++i;  // import
            }
            while (++i < tokens.size() && tokens[i].kind != Kind::Eof &&
                   tokens[i].kind != Kind::Semi) {
                if (tokens[i].kind != Kind::DocComment && tokens[i].kind != Kind::Newline) {
                    spec += src.slice(tokens[i].span());
                }
            }
            summary.imports.push_back(std::move(spec));
            continue;
        }
        if (token.kind == Kind::LBrace) {
            ++brace;
        } else if (token.kind == Kind::RBrace) {
            brace = std::max(0, brace - 1);
        }
        summary.body.push_back(TokenKey{token.kind, std::string(src.slice(token.span()))});
    }
    // A final newline supplies the optional statement terminator before EOF.
    if (!summary.body.empty() && summary.body.back().kind == Kind::Semi &&
        summary.body.back().text.empty()) {
        summary.body.pop_back();
    }

    std::vector<TokenKey> normalized;
    normalized.reserve(summary.body.size());
    for (size_t i = 0; i < summary.body.size(); ++i) {
        if (summary.body[i].kind == Kind::Comma && i + 1 < summary.body.size() &&
            (summary.body[i + 1].kind == Kind::RParen || summary.body[i + 1].kind == Kind::RBracket ||
             summary.body[i + 1].kind == Kind::RBrace)) {
            continue;
        }
        normalized.push_back(std::move(summary.body[i]));
    }
    summary.body = std::move(normalized);

    auto normalize_set = [](std::vector<std::string>& values) {
        std::ranges::sort(values);
        values.erase(std::unique(values.begin(), values.end()), values.end());
    };
    normalize_set(summary.imports);
    normalize_set(summary.comments);
    return summary;
}

}  // namespace

std::optional<std::string> Formatter::format(const SourceFile& src, DiagEngine& diagnostics) {
    std::vector<Span> comments;
    const auto tokens = Lexer(src, diagnostics).tokenize(&comments);
    if (diagnostics.has_errors()) return std::nullopt;

    // A bang can start an expression, but cannot follow a type on the same
    // logical line. Use the parser to recognize the retired type spelling.
    if (std::ranges::any_of(tokens, [](const auto& token) { return token.kind == Kind::Bang; })) {
        AstContext ast;
        DiagEngine syntax;
        (void)Parser(src, tokens, ast, syntax).parse_file();
        for (const auto& diagnostic : syntax.diagnostics()) {
            if (diagnostic.code != "E0121") continue;
            diagnostics.error(diagnostic.code, diagnostic.span, diagnostic.message);
            return std::nullopt;
        }
    }
    const auto pieces = build_pieces(src, tokens, comments);
    std::vector<size_t> matches;
    if (!validate_delimiters(pieces, diagnostics, &matches)) return std::nullopt;

    const auto hints = compute_spacing_hints(pieces, matches);
    std::vector<bool> gap_no_space;
    const auto layout = compute_layout(src, pieces, matches, hints, gap_no_space);
    auto output =
        sort_imports(render_layout(pieces, gap_no_space, hints, layout).text);

    SourceFile formatted(src.path(), output);
    DiagEngine reparse;
    std::vector<Span> formatted_comments;
    const auto formatted_tokens = Lexer(formatted, reparse).tokenize(&formatted_comments);
    const auto formatted_pieces = build_pieces(formatted, formatted_tokens, formatted_comments);
    if (reparse.has_errors() || !validate_delimiters(formatted_pieces, reparse)) {
        diagnostics.error("E0892", {}, "formatted output is not lexically valid");
        return std::nullopt;
    }

    const auto before = summarize(src, tokens, comments);
    const auto after = summarize(formatted, formatted_tokens, formatted_comments);
    if (before.body != after.body || before.imports != after.imports ||
        before.comments != after.comments) {
        diagnostics.error("E0892", {}, "formatted output changes tokens, comments or ASI boundaries");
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
