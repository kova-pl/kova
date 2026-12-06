#pragma once

#include "keel/driver/tool_support.hpp"

namespace keel::driver::detail {

struct SourceToken {
    enum class Kind { Identifier, Symbol };

    Kind kind = Kind::Symbol;
    std::string text;
    std::size_t offset = 0;
    int line = 1;
    int paren_depth = 0;
};

struct SourceSymbol {
    std::string kind;
    std::string name;
    int start_line = 0;
    int end_line = 0;
    int body_start_line = 0;
    std::size_t start_offset = 0;
    std::size_t end_offset = 0;
    std::size_t first_token = 0;
    std::size_t last_token = 0;
    std::size_t body_first_token = 0;
    std::size_t body_last_token = 0;
    bool is_pub = false;
    bool has_mut_params = false;
    bool is_extern = false;

    [[nodiscard]] bool contains_line(int line) const {
        return line >= start_line && line <= end_line;
    }
};

inline std::string trim_copy(std::string_view text);

struct SourceFileModel {
    std::string path;
    std::string content;
    std::vector<std::string> lines;
    std::vector<SourceToken> tokens;
    std::vector<SourceSymbol> symbols;
    std::vector<std::size_t> line_starts;

    [[nodiscard]] std::string_view line_text(int line) const {
        if (line < 1 || static_cast<std::size_t>(line) > lines.size()) return {};
        return lines[static_cast<std::size_t>(line - 1)];
    }

    [[nodiscard]] std::size_t line_start(int line) const {
        if (line < 1 || static_cast<std::size_t>(line) > line_starts.size()) return 0;
        return line_starts[static_cast<std::size_t>(line - 1)];
    }

    [[nodiscard]] const SourceSymbol* enclosing_symbol(int line) const {
        const SourceSymbol* best = nullptr;
        for (const auto& symbol : symbols) {
            if (!symbol.contains_line(line)) continue;
            if (!best) {
                best = &symbol;
                continue;
            }
            const auto width = symbol.end_line - symbol.start_line;
            const auto best_width = best->end_line - best->start_line;
            if (width < best_width) best = &symbol;
        }
        return best;
    }

    [[nodiscard]] const SourceSymbol* symbol_starting_at(int line) const {
        for (const auto& symbol : symbols) {
            if (symbol.start_line == line) return &symbol;
        }
        return nullptr;
    }

    std::string sanitized;
};

inline std::string trim_copy(std::string_view text) {
    std::size_t begin = 0;
    while (begin < text.size() &&
           std::isspace(static_cast<unsigned char>(text[begin]))) {
        ++begin;
    }
    std::size_t end = text.size();
    while (end > begin &&
           std::isspace(static_cast<unsigned char>(text[end - 1]))) {
        --end;
    }
    return std::string(text.substr(begin, end - begin));
}

inline std::string sanitize_source(std::string_view text) {
    std::string out(text);
    enum class State { Code, LineComment, BlockComment, String, Character };
    State state = State::Code;
    for (std::size_t i = 0; i < out.size(); ++i) {
        const char ch = out[i];
        const char next = i + 1 < out.size() ? out[i + 1] : '\0';
        switch (state) {
            case State::Code:
                if (ch == '/' && next == '/') {
                    out[i] = ' ';
                    out[i + 1] = ' ';
                    ++i;
                    state = State::LineComment;
                } else if (ch == '/' && next == '*') {
                    out[i] = ' ';
                    out[i + 1] = ' ';
                    ++i;
                    state = State::BlockComment;
                } else if (ch == '"') {
                    out[i] = ' ';
                    state = State::String;
                } else if (ch == '\'') {
                    out[i] = ' ';
                    state = State::Character;
                }
                break;
            case State::LineComment:
                if (ch == '\n') {
                    state = State::Code;
                } else {
                    out[i] = ' ';
                }
                break;
            case State::BlockComment:
                if (ch == '*' && next == '/') {
                    out[i] = ' ';
                    out[i + 1] = ' ';
                    ++i;
                    state = State::Code;
                } else if (ch != '\n') {
                    out[i] = ' ';
                }
                break;
            case State::String:
                if (ch == '\\' && i + 1 < out.size()) {
                    out[i] = ' ';
                    if (out[i + 1] != '\n') out[i + 1] = ' ';
                    ++i;
                } else if (ch == '"') {
                    out[i] = ' ';
                    state = State::Code;
                } else if (ch != '\n') {
                    out[i] = ' ';
                }
                break;
            case State::Character:
                if (ch == '\\' && i + 1 < out.size()) {
                    out[i] = ' ';
                    if (out[i + 1] != '\n') out[i + 1] = ' ';
                    ++i;
                } else if (ch == '\'') {
                    out[i] = ' ';
                    state = State::Code;
                } else if (ch != '\n') {
                    out[i] = ' ';
                }
                break;
        }
    }
    return out;
}

inline std::vector<std::string> split_source_lines(std::string_view content,
                                                   std::vector<std::size_t>& starts) {
    std::vector<std::string> lines;
    starts.clear();
    std::size_t start = 0;
    while (start <= content.size()) {
        starts.push_back(start);
        const auto newline = content.find('\n', start);
        if (newline == std::string_view::npos) {
            lines.emplace_back(content.substr(start));
            break;
        }
        auto line = std::string(content.substr(start, newline - start));
        if (!line.empty() && line.back() == '\r') line.pop_back();
        lines.push_back(std::move(line));
        start = newline + 1;
    }
    return lines;
}

inline std::vector<SourceToken> tokenize_sanitized(std::string_view text) {
    std::vector<SourceToken> tokens;
    int line = 1;
    int paren_depth = 0;
    for (std::size_t i = 0; i < text.size();) {
        const unsigned char ch = static_cast<unsigned char>(text[i]);
        if (ch == '\n') {
            ++line;
            ++i;
            continue;
        }
        if (std::isspace(ch)) {
            ++i;
            continue;
        }
        if (std::isalpha(ch) || ch == '_') {
            const auto begin = i;
            while (i < text.size()) {
                const unsigned char current = static_cast<unsigned char>(text[i]);
                if (!std::isalnum(current) && current != '_') break;
                ++i;
            }
            tokens.push_back(SourceToken{SourceToken::Kind::Identifier,
                                         std::string(text.substr(begin, i - begin)),
                                         begin, line, paren_depth});
            continue;
        }
        if (std::isdigit(ch)) {
            while (i < text.size() && std::isalnum(static_cast<unsigned char>(text[i]))) ++i;
            continue;
        }
        if (ch == '+' && i + 1 < text.size() && text[i + 1] == '+') {
            tokens.push_back(SourceToken{SourceToken::Kind::Symbol, "++", i, line, paren_depth});
            i += 2;
            continue;
        }
        const char symbol = static_cast<char>(ch);
        if (symbol == '(') {
            tokens.push_back(SourceToken{SourceToken::Kind::Symbol, "(", i, line, paren_depth});
            ++paren_depth;
        } else if (symbol == ')') {
            --paren_depth;
            tokens.push_back(SourceToken{SourceToken::Kind::Symbol, ")", i, line, paren_depth});
        } else if (symbol == '{' || symbol == '}' || symbol == ';' ||
                   symbol == ',' || symbol == '.' || symbol == ':' ||
                   symbol == '[' || symbol == ']' || symbol == '<' ||
                   symbol == '>' || symbol == '=') {
            tokens.push_back(SourceToken{SourceToken::Kind::Symbol,
                                         std::string(1, symbol), i, line, paren_depth});
        }
        ++i;
    }
    return tokens;
}

inline std::size_t match_brace(const std::vector<SourceToken>& tokens,
                               std::size_t open_index) {
    int depth = 0;
    for (std::size_t i = open_index; i < tokens.size(); ++i) {
        if (tokens[i].text == "{") {
            ++depth;
        } else if (tokens[i].text == "}") {
            --depth;
            if (depth == 0) return i;
        }
    }
    return tokens.size();
}

inline std::optional<std::size_t> declaration_open_brace(
    const std::vector<SourceToken>& tokens, std::size_t declaration_index) {
    for (std::size_t i = declaration_index + 1; i < tokens.size(); ++i) {
        if (tokens[i].text == "{") return i;
        if (tokens[i].text == ";" || tokens[i].text == "}") return std::nullopt;
        if (tokens[i].line > tokens[declaration_index].line + 6) return std::nullopt;
        if (tokens[i].paren_depth == 0 &&
            (tokens[i].text == "fn" || tokens[i].text == "struct" ||
             tokens[i].text == "trait" || tokens[i].text == "impl" ||
             tokens[i].text == "enum")) {
            return std::nullopt;
        }
    }
    return std::nullopt;
}

inline std::vector<SourceSymbol> discover_source_symbols(
    const std::vector<SourceToken>& tokens, std::string_view content) {
    std::vector<SourceSymbol> symbols;
    for (std::size_t i = 0; i < tokens.size(); ++i) {
        if (tokens[i].kind != SourceToken::Kind::Identifier) continue;
        if (tokens[i].paren_depth != 0) continue;
        const auto& keyword = tokens[i].text;
        if (keyword != "fn" && keyword != "struct" && keyword != "impl" &&
            keyword != "trait" && keyword != "enum") {
            continue;
        }
        std::size_t name_index = i + 1;
        while (name_index < tokens.size() &&
               tokens[name_index].kind != SourceToken::Kind::Identifier) {
            if (tokens[name_index].text == "{" || tokens[name_index].text == "}") break;
            ++name_index;
        }
        if (name_index >= tokens.size() ||
            tokens[name_index].kind != SourceToken::Kind::Identifier) {
            continue;
        }
        const auto open = declaration_open_brace(tokens, name_index);
        if (!open) continue;
        const auto close = match_brace(tokens, *open);
        if (close >= tokens.size()) continue;

        SourceSymbol symbol;
        symbol.kind = keyword;
        symbol.name = tokens[name_index].text;
        symbol.start_line = tokens[i].line;
        symbol.body_start_line = tokens[*open].line;
        symbol.end_line = tokens[close].line;
        symbol.start_offset = tokens[i].offset;
        symbol.end_offset = tokens[close].offset + 1;
        symbol.first_token = i;
        symbol.last_token = close;
        symbol.body_first_token = *open;
        symbol.body_last_token = close;
        for (std::size_t previous = i; previous > 0; --previous) {
            const auto& token = tokens[previous - 1];
            if (token.line < symbol.start_line - 1) break;
            if (token.text == "pub") symbol.is_pub = true;
            if (token.text == "extern") symbol.is_extern = true;
            if (token.text == ";" || token.text == "}") break;
        }
        for (std::size_t j = name_index + 1; j < *open; ++j) {
            if (tokens[j].text == "mut") symbol.has_mut_params = true;
        }
        if (keyword == "fn") {
            const auto body = content.substr(symbol.start_offset,
                                             symbol.end_offset - symbol.start_offset);
            if (body.find("extern") != std::string_view::npos &&
                symbol.body_start_line == symbol.start_line) {
                symbol.is_extern = true;
            }
        }
        symbols.push_back(std::move(symbol));
    }
    return symbols;
}

inline std::optional<std::size_t> find_allow_close(std::string_view text,
                                                   std::size_t open) {
    char quote = '\0';
    bool escape = false;
    for (std::size_t i = open + 1; i < text.size(); ++i) {
        const char ch = text[i];
        if (quote != '\0') {
            if (escape) {
                escape = false;
            } else if (ch == '\\') {
                escape = true;
            } else if (ch == quote) {
                quote = '\0';
            }
            continue;
        }
        if (ch == '"' || ch == '\'') {
            quote = ch;
        } else if (ch == ')') {
            return i;
        }
    }
    return std::nullopt;
}

inline std::size_t find_top_level_comma(std::string_view text) {
    char quote = '\0';
    bool escape = false;
    int depth = 0;
    for (std::size_t i = 0; i < text.size(); ++i) {
        const char ch = text[i];
        if (quote != '\0') {
            if (escape) escape = false;
            else if (ch == '\\') escape = true;
            else if (ch == quote) quote = '\0';
            continue;
        }
        if (ch == '"' || ch == '\'') quote = ch;
        else if (ch == '(' || ch == '[') ++depth;
        else if (ch == ')' || ch == ']') --depth;
        else if (ch == ',' && depth == 0) return i;
    }
    return std::string_view::npos;
}

inline SourceFileModel load_source_model(const std::string& path) {
    SourceFileModel model;
    model.path = canonical_string(path);
    model.content = read_text_file(model.path);
    model.lines = split_source_lines(model.content, model.line_starts);
    model.sanitized = sanitize_source(model.content);
    model.tokens = tokenize_sanitized(model.sanitized);
    model.symbols = discover_source_symbols(model.tokens, model.content);

    return model;
}

// Stage-1 intentionally owns annotation policy validation. Until the Stage-1
// grammar knows the progressive lint policies, hide only those annotations
// from its token stream while preserving every byte position and newline.
inline std::string blank_allow_annotations(std::string content) {
    static const std::set<std::string> progressive_rules{
        "W_TAIL_ALLOC_IN_LOOP",
        "W_UNBOUNDED_ALLOC_BOUNDARY",
        "W_MISSING_PURE_CANDIDATE",
        "W_MISSING_NO_ALLOC_CANDIDATE",
        "W_LARGE_VALUE_COPY",
        "W_ALLOC_IN_NO_ALLOC",
        "W_SUSPEND_IN_NO_SUSPEND",
        "W_ALLOW_MISSING_REASON",
        "W_STALE_BASELINE_ENTRY",
    };
    const auto sanitized = sanitize_source(content);
    std::size_t position = 0;
    while ((position = sanitized.find("@allow", position)) != std::string::npos) {
        const auto open = sanitized.find('(', position + 6);
        if (open == std::string::npos) break;
        auto close = find_allow_close(content, open);
        if (!close) {
            const auto newline = content.find('\n', position);
            close = newline == std::string::npos ? content.size() - 1 : newline - 1;
        }
        const auto inner = std::string_view(content).substr(open + 1, *close - open - 1);
        const auto comma = find_top_level_comma(inner);
        const auto rule = trim_copy(inner.substr(0, comma));
        if (!progressive_rules.contains(rule)) {
            position = *close + 1;
            continue;
        }
        for (std::size_t i = position; i <= *close && i < content.size(); ++i) {
            if (content[i] != '\n') content[i] = ' ';
        }
        position = *close + 1;
    }
    return content;
}

inline std::optional<Stage1Snapshot> analyze_snapshot_for_lint(
    const std::string& entry,
    const std::string& compiler,
    const std::string& source) {
    const auto path = canonical_string(entry);
    const auto original = read_text_file(path);
    if (source == original) return analyze_snapshot_for(entry, compiler);

    const SourceOverlay overlay{{path, source}};
    return analyze_with_stage1(path, &overlay, true);
}

struct TypeLayout {
    std::uint64_t size = 0;
    std::uint64_t align = 1;
};

inline std::uint64_t align_up(std::uint64_t value, std::uint64_t alignment) {
    if (alignment <= 1) return value;
    const auto remainder = value % alignment;
    return remainder == 0 ? value : value + (alignment - remainder);
}

inline const SourceSymbol* find_struct_symbol(const SourceFileModel& model,
                                              std::string_view name) {
    for (const auto& symbol : model.symbols) {
        if (symbol.kind == "struct" && symbol.name == name) return &symbol;
    }
    return nullptr;
}

inline std::string token_span_text(const SourceFileModel& model,
                                   std::size_t begin,
                                   std::size_t end) {
    if (begin >= end || begin >= model.tokens.size()) return {};
    end = std::min(end, model.tokens.size());
    const auto& first = model.tokens[begin];
    const auto& last = model.tokens[end - 1];
    const auto start = first.offset;
    const auto finish = last.offset + last.text.size();
    if (finish <= start || start >= model.content.size()) return {};
    return model.content.substr(start, std::min(finish, model.content.size()) - start);
}

inline std::vector<std::pair<std::size_t, std::size_t>> split_token_segments(
    const SourceFileModel& model, std::size_t begin, std::size_t end) {
    std::vector<std::pair<std::size_t, std::size_t>> segments;
    int parens = 0;
    int brackets = 0;
    std::size_t segment_start = begin;
    end = std::min(end, model.tokens.size());
    for (std::size_t i = begin; i < end; ++i) {
        const auto& text = model.tokens[i].text;
        if (text == "(") {
            ++parens;
        } else if (text == ")") {
            parens = std::max(0, parens - 1);
        } else if (text == "[") {
            ++brackets;
        } else if (text == "]") {
            brackets = std::max(0, brackets - 1);
        } else if (text == "," && parens == 0 && brackets == 0) {
            if (segment_start < i) segments.emplace_back(segment_start, i);
            segment_start = i + 1;
        }
    }
    if (segment_start < end) segments.emplace_back(segment_start, end);
    return segments;
}

inline std::optional<std::size_t> find_token(const SourceFileModel& model,
                                             std::size_t begin,
                                             std::size_t end,
                                             std::string_view text) {
    end = std::min(end, model.tokens.size());
    for (std::size_t i = begin; i < end; ++i) {
        if (model.tokens[i].text == text) return i;
    }
    return std::nullopt;
}

inline std::string base_type_name(std::string_view raw_type) {
    std::string compact;
    compact.reserve(raw_type.size());
    for (const unsigned char ch : raw_type) {
        if (!std::isspace(ch)) compact += static_cast<char>(ch);
    }
    if (compact.starts_with("dyn")) compact.erase(0, 3);
    if (compact.starts_with("move")) compact.erase(0, 4);
    if (compact.starts_with("mut")) compact.erase(0, 3);
    std::size_t begin = 0;
    while (begin < compact.size() &&
           !std::isalpha(static_cast<unsigned char>(compact[begin])) &&
           compact[begin] != '_') {
        ++begin;
    }
    std::size_t end = begin;
    while (end < compact.size() &&
           (std::isalnum(static_cast<unsigned char>(compact[end])) ||
            compact[end] == '_')) {
        ++end;
    }
    return compact.substr(begin, end - begin);
}

inline std::optional<TypeLayout> estimate_struct_layout(
    const SourceFileModel& model,
    std::string_view name,
    int depth = 0,
    std::set<std::string>* visiting = nullptr);

inline TypeLayout estimate_type_layout(const SourceFileModel& model,
                                       std::string_view raw_type,
                                       int depth = 0,
                                       std::set<std::string>* visiting = nullptr) {
    std::string compact;
    compact.reserve(raw_type.size());
    for (const unsigned char ch : raw_type) {
        if (!std::isspace(ch)) compact += static_cast<char>(ch);
    }
    if (compact.empty()) return {8, 8};
    if (compact == "void" || compact == "()") return {0, 1};
    if (compact == "bool" || compact == "i8" || compact == "u8" || compact == "byte") {
        return {1, 1};
    }
    if (compact == "i16" || compact == "u16" || compact == "f16") return {2, 2};
    if (compact == "i32" || compact == "u32" || compact == "f32") return {4, 4};
    if (compact == "i64" || compact == "u64" || compact == "f64" ||
        compact == "isize" || compact == "usize" || compact == "int" ||
        compact == "uint" || compact == "String" || compact == "str" ||
        compact == "Bytes" || compact == "ref" || compact.starts_with("ref ") ||
        compact.starts_with("&") || compact.starts_with("*")) {
        return {8, 8};
    }
    if (compact == "i128" || compact == "u128") return {16, 16};
    if (compact.starts_with("fn(") || compact.starts_with("fn ") || compact == "fn") {
        return {16, 8};
    }
    if (compact.starts_with("[]") || compact.starts_with("[")) {
        const auto close = compact.find(']');
        if (close != std::string::npos && close > 1) {
            const auto count_text = compact.substr(1, close - 1);
            bool numeric = !count_text.empty();
            for (const unsigned char ch : count_text) {
                if (!std::isdigit(ch)) {
                    numeric = false;
                    break;
                }
            }
            if (numeric) {
                std::uint64_t count = 0;
                for (const unsigned char ch : count_text) count = count * 10 + (ch - '0');
                const auto element = estimate_type_layout(model, compact.substr(close + 1),
                                                          depth, visiting);
                return {count * element.size, element.align};
            }
        }
        return {16, 8};
    }
    if (compact.starts_with("dyn")) return {16, 8};
    const auto base = base_type_name(compact);
    if (base.empty()) return {8, 8};
    if (base == "String" || base == "Bytes" || base == "str") return {8, 8};
    if (const auto* symbol = find_struct_symbol(model, base)) {
        (void)symbol;
        if (const auto layout = estimate_struct_layout(model, base, depth + 1, visiting)) {
            return *layout;
        }
    }
    for (const auto& symbol : model.symbols) {
        if (symbol.name == base && symbol.kind == "enum") return {8, 8};
    }
    return {8, 8};
}

inline std::optional<TypeLayout> estimate_struct_layout(
    const SourceFileModel& model,
    std::string_view name,
    int depth,
    std::set<std::string>* visiting) {
    if (depth > 16) return std::nullopt;
    const auto* symbol = find_struct_symbol(model, name);
    if (!symbol) return std::nullopt;

    std::set<std::string> local_visiting;
    auto& active = visiting ? *visiting : local_visiting;
    const std::string key(name);
    if (active.contains(key)) return std::nullopt;
    active.insert(key);

    const auto begin = std::min(symbol->body_first_token + 1, model.tokens.size());
    const auto end = std::min(symbol->body_last_token, model.tokens.size());
    std::uint64_t offset = 0;
    std::uint64_t struct_align = 1;
    for (const auto& [segment_begin, segment_end] :
         split_token_segments(model, begin, end)) {
        const auto colon = find_token(model, segment_begin, segment_end, ":");
        if (!colon || *colon + 1 >= segment_end) continue;
        const auto raw_type = token_span_text(model, *colon + 1, segment_end);
        if (trim_copy(raw_type).empty()) continue;
        const auto layout = estimate_type_layout(model, raw_type, depth, &active);
        struct_align = std::max(struct_align, layout.align);
        offset = align_up(offset, layout.align);
        offset += layout.size;
    }
    active.erase(key);
    return TypeLayout{align_up(offset, struct_align), struct_align};
}

inline std::uint64_t estimate_struct_bytes(const SourceFileModel& model,
                                           std::string_view name) {
    const auto layout = estimate_struct_layout(model, name);
    return layout ? layout->size : 0;
}

inline std::optional<std::string> collection_allocation_at(
    const SourceFileModel& model, std::size_t index, std::size_t end) {
    if (index >= end || model.tokens[index].kind != SourceToken::Kind::Identifier) {
        return std::nullopt;
    }
    const auto& name = model.tokens[index].text;
    if (name != "Vec" && name != "HashMap" && name != "HashSet") return std::nullopt;
    std::size_t cursor = index + 1;
    if (cursor < end && model.tokens[cursor].text == "[") {
        int depth = 0;
        for (; cursor < end; ++cursor) {
            if (model.tokens[cursor].text == "[") ++depth;
            else if (model.tokens[cursor].text == "]" && --depth == 0) {
                ++cursor;
                break;
            }
        }
    }
    if (cursor + 1 >= end || model.tokens[cursor].text != ".") return std::nullopt;
    const auto& method = model.tokens[cursor + 1].text;
    if (method != "new" && method != "create" && method != "with_capacity") {
        return std::nullopt;
    }
    return name + "." + method;
}

}  // namespace keel::driver::detail
