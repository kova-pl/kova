#include "ui_fmt.hpp"

#include <algorithm>
#include <iostream>
#include <iterator>
#include <set>
#include <span>

namespace keel::ui_tool {
namespace fs = std::filesystem;
namespace {

constexpr auto npos = std::string_view::npos;

bool digit(char ch) { return ch >= '0' && ch <= '9'; }

bool word_start(char ch) {
    return (ch >= 'a' && ch <= 'z') || (ch >= 'A' && ch <= 'Z') || ch == '_';
}

bool word_part(char ch) { return word_start(ch) || digit(ch); }

bool space(char ch) { return ch == ' ' || ch == '\t' || ch == '\n' || ch == '\r'; }

char closing(char ch) {
    switch (ch) {
        case '(': return ')';
        case '[': return ']';
        case '{': return '}';
        default: return 0;
    }
}

bool template_tag(std::string_view word) {
    return word == "f" || word == "sql" || word == "cmd" || word == "log";
}

class Scanner {
public:
    explicit Scanner(std::string_view text) : text_(text) {}

    SourceTokens scan(bool keep_comments) {
        SourceTokens result;
        std::vector<size_t> opens;
        for (size_t i = 0; i < text_.size();) {
            if (space(text_[i])) {
                ++i;
                continue;
            }
            const auto start = i;
            auto kind = SourceTokenKind::Punctuation;
            if (starts(i, "//") || starts(i, "/*")) {
                i = comment_end(i);
                kind = SourceTokenKind::Comment;
            } else if (word_start(text_[i])) {
                i = word_end(i);
                kind = SourceTokenKind::Word;
                if (at(i) == '"' && template_tag(text_.substr(start, i - start))) {
                    i = template_end(i);
                    kind = SourceTokenKind::Literal;
                }
            } else if (digit(text_[i])) {
                i = number_end(i);
                kind = SourceTokenKind::Literal;
            } else if (text_[i] == '"' || text_[i] == '\'') {
                i = quoted_end(i);
                kind = SourceTokenKind::Literal;
            } else {
                i += punctuation_width(i);
            }
            if (i == npos) {
                result.balanced = false;
                break;
            }
            if (!keep_comments && kind == SourceTokenKind::Comment) continue;
            const auto index = result.tokens.size();
            auto& token = result.tokens.emplace_back(SourceToken{text_.substr(start, i - start), kind, start});
            if (kind != SourceTokenKind::Punctuation || token.text.size() != 1) continue;
            const char ch = token.text.front();
            if (closing(ch)) {
                opens.push_back(index);
            } else if (ch == ')' || ch == ']' || ch == '}') {
                if (opens.empty() || closing(result.tokens[opens.back()].text.front()) != ch) {
                    result.balanced = false;
                    continue;
                }
                token.match = opens.back();
                result.tokens[opens.back()].match = index;
                opens.pop_back();
            }
        }
        result.balanced = result.balanced && opens.empty();
        return result;
    }

private:
    std::string_view text_;

    char at(size_t i) const { return i < text_.size() ? text_[i] : '\0'; }
    bool starts(size_t i, std::string_view prefix) const { return text_.substr(i).starts_with(prefix); }

    size_t word_end(size_t i) const {
        while (word_part(at(i))) ++i;
        return i;
    }

    size_t number_end(size_t i) const {
        const auto digits = [&](size_t pos) {
            while (digit(at(pos)) || at(pos) == '_') ++pos;
            return pos;
        };
        if (at(i) == '0' && std::string_view("xXbBoO").find(at(i + 1)) != npos) {
            i += 2;
            while (digit(at(i)) || at(i) == '_' || std::string_view("abcdefABCDEF").find(at(i)) != npos)
                ++i;
            return i;
        }
        i = digits(i);
        if (at(i) == '.' && digit(at(i + 1))) i = digits(i + 1);
        if (at(i) == 'e' || at(i) == 'E') {
            ++i;
            if (at(i) == '+' || at(i) == '-') ++i;
            i = digits(i);
        }
        return i;
    }

    size_t comment_end(size_t i) const {
        if (starts(i, "//")) {
            const auto end = text_.find_first_of("\r\n", i + 2);
            return end == npos ? text_.size() : end;
        }
        size_t depth = 1;
        for (i += 2; i < text_.size();) {
            if (starts(i, "/*")) {
                ++depth;
                i += 2;
            } else if (starts(i, "*/")) {
                i += 2;
                if (--depth == 0) return i;
            } else {
                ++i;
            }
        }
        return npos;
    }

    size_t quoted_end(size_t i) const {
        const auto quote = text_[i];
        for (++i; i < text_.size(); ++i) {
            const auto ch = text_[i];
            if (ch == quote) return i + 1;
            if (ch == '\n' || ch == '\r') break;
            if (ch == '\\') ++i;
        }
        return npos;
    }

    size_t template_end(size_t i) const {
        for (++i; i < text_.size();) {
            const auto ch = text_[i];
            if (ch == '"') return i + 1;
            if (ch == '\n' || ch == '\r') break;
            const auto next = at(i + 1);
            if ((ch == '\\' && next != '{' && next != '}') ||
                ((ch == '{' || ch == '}') && ch == next)) {
                i += 2;
            } else if (ch == '{') {
                i = template_hole_end(i + 1);
                if (i == npos) break;
            } else if (ch == '}') {
                break;
            } else {
                ++i;
            }
        }
        return npos;
    }

    size_t template_hole_end(size_t i) const {
        std::vector<char> closes;
        while (i < text_.size()) {
            const char ch = text_[i];
            if (ch == '}' && closes.empty()) return i + 1;
            if (const auto close = closing(ch)) {
                closes.push_back(close);
                ++i;
            } else if (ch == ')' || ch == ']' || ch == '}') {
                if (closes.empty() || closes.back() != ch) return npos;
                closes.pop_back();
                ++i;
            } else if (ch == '"' || ch == '\'') {
                i = quoted_end(i);
            } else if (starts(i, "//") || starts(i, "/*")) {
                i = comment_end(i);
            } else if (word_start(ch)) {
                const auto begin = i;
                i = word_end(i);
                if (at(i) == '"' && template_tag(text_.substr(begin, i - begin))) i = template_end(i);
            } else {
                ++i;
            }
            if (i == npos) break;
        }
        return npos;
    }

    size_t punctuation_width(size_t i) const {
        for (const std::string_view punct : {"<<=", ">>=", "..=", "->", "==", "!=", "<=", ">=", "&&", "||",
                "++", "+=", "-=", "..", "=>", "::", "*=", "/=", "%=", "&=", "|=", "^=", "<<", ">>"}) {
            if (starts(i, punct)) return punct.size();
        }
        return 1;
    }
};

size_t previous(const std::vector<SourceToken>& tokens, size_t i) {
    while (i > 0) {
        if (tokens[--i].kind != SourceTokenKind::Comment) return i;
    }
    return npos;
}

bool identifier(const SourceToken& token) {
    constexpr std::string_view keywords[] = {
        "package", "import", "pub", "struct", "enum", "trait", "impl", "fn", "type", "comptime", "let",
        "const", "ref", "mut", "move", "new", "return", "if", "else", "match", "select", "for", "in",
        "while", "break", "continue", "defer", "errdefer", "with", "try", "catch", "orelse", "context",
        "true", "false", "void", "dyn", "own", "as", "test", "extern", "unsafe", "fuzz", "bench", "_",
    };
    return token.kind == SourceTokenKind::Word &&
        std::ranges::find(keywords, token.text) == std::end(keywords);
}

bool props_literal(const std::vector<SourceToken>& tokens, size_t open) {
    auto head = previous(tokens, open);
    if (head == npos) return false;
    if (tokens[head].text == "]") head = previous(tokens, tokens[head].match);
    if (head == npos || !tokens[head].text.ends_with("Props")) return false;
    const auto before = previous(tokens, head);
    if (before == npos) return false;
    constexpr std::string_view contexts[] = {"(", ",", "=", ":", "[", "return", "=>", "{", "else"};
    return std::ranges::find(contexts, tokens[before].text) != std::end(contexts);
}

int field_group(std::string_view name) {
    if (name == "style") return 1;
    constexpr std::string_view platforms[] = {"desktop", "macos", "windows", "linux", "web"};
    if (std::ranges::find(platforms, name) != std::end(platforms)) return 2;
    if (name.starts_with("on_")) return 3;
    if (name == "children") return 4;
    return 0;
}

bool value_is_pure(const std::vector<SourceToken>& tokens, size_t first, size_t end) {
    if (first >= end) return true;
    const auto value = tokens[first].text;
    if (value == "|" || value == "||" || value == "[" ||
        (value == "Style" && first + 1 < end && tokens[first + 1].text == "{")) return true;
    constexpr std::string_view methods[] = {
        "rx", "get", "peek_once", "bind", "const", "all", "symmetric", "clone", "len", "is_empty", "map", "filter",
    };
    constexpr std::string_view functions[] = {
        "Some", "None", "Style", "Edges", "Rx", "memo", "ColorToken", "FontToken", "ShadowToken", "Ok", "Err",
    };
    for (auto i = first; i < end; ++i) {
        if (tokens[i].text != "(") continue;
        if (i == first || !identifier(tokens[i - 1])) return false;
        const auto names = i > first + 1 && tokens[i - 2].text == "." ?
            std::span<const std::string_view>(methods) : std::span<const std::string_view>(functions);
        if (std::ranges::find(names, tokens[i - 1].text) == names.end()) return false;
    }
    return true;
}

struct Field {
    size_t begin, end;
    int group;
};

std::vector<Field> fields_to_reorder(const std::vector<SourceToken>& tokens, size_t open) {
    const auto close = tokens[open].match;
    std::vector<Field> fields;
    auto first = open + 1;
    size_t depth = 0;
    const auto add = [&](size_t end) {
        if (first == end || !identifier(tokens[first])) return false;
        const auto value = first + 1 < end && tokens[first + 1].text == ":" ? first + 2 : first;
        if (!value_is_pure(tokens, value, end)) return false;
        const auto& last = tokens[end - 1];
        fields.push_back({tokens[first].offset, last.offset + last.text.size(), field_group(tokens[first].text)});
        return true;
    };
    for (auto i = first; i < close; ++i) {
        const auto& token = tokens[i];
        if (token.kind == SourceTokenKind::Comment) return {};
        if (depth == 0 && token.text == ",") {
            if (!add(i)) return {};
            first = i + 1;
        } else if (token.match != npos) {
            if (token.match > i) ++depth;
            else --depth;
        }
    }
    if (first != close && !add(close)) return {};
    if (std::ranges::is_sorted(fields, {}, &Field::group)) return {};
    std::ranges::stable_sort(fields, {}, &Field::group);
    return fields;
}

} // namespace

SourceTokens scan_source(std::string_view source, bool keep_comments) {
    return Scanner(source).scan(keep_comments);
}

std::vector<fs::path> collect_source_files(const fs::path& path) {
    if (fs::is_regular_file(path)) return {path};
    std::vector<fs::path> files;
    if (!fs::is_directory(path)) return files;
    fs::recursive_directory_iterator it(path, fs::directory_options::skip_permission_denied), end;
    for (; it != end; ++it) {
        const auto& entry = *it;
        if (entry.is_directory()) {
            const auto name = entry.path().filename();
            if (name == ".git" || name == "build" || name == "keel-out" ||
                name == ".keel-cache" || name == "node_modules") it.disable_recursion_pending();
        } else if (entry.path().extension() == ".keel" && entry.is_regular_file()) {
            files.push_back(entry.path());
        }
    }
    return files;
}

std::string reorder_props_fields(std::string_view source) {
    std::string text(source);
    for (size_t rewrites = 0; rewrites < 4096; ++rewrites) {
        const auto scanned = scan_source(text, true);
        if (!scanned.balanced) return std::string(source);
        const auto& tokens = scanned.tokens;
        bool changed = false;
        for (size_t open = 0; open < tokens.size(); ++open) {
            if (tokens[open].text != "{" || !props_literal(tokens, open)) continue;
            const auto fields = fields_to_reorder(tokens, open);
            if (fields.empty()) continue;
            const auto start = tokens[open].offset + 1;
            const auto end = tokens[tokens[open].match].offset;
            std::string replacement = "\n";
            for (const auto& field : fields) {
                replacement.append(text, field.begin, field.end - field.begin);
                replacement += ",\n";
            }
            text.replace(start, end - start, replacement);
            changed = true;
            break;
        }
        if (!changed) break;
    }
    return text;
}

int run_fmt(const KeelcClient& client, const Arguments& args) {
    constexpr auto usage = "usage: keel-ui fmt [--check] [--stdout] <file.keel|dir>...\n"
                           "       keel-ui fmt [--check] [--stdout] --stdin\n";
    bool check = false, stdout_mode = false, stdin_mode = false;
    std::set<fs::path> files;
    bool failed = false, has_paths = false;
    for (const auto& arg : args) {
        if (arg == "--help" || arg == "-h") {
            std::cout << usage;
            return 0;
        }
        if (arg == "--check") check = true;
        else if (arg == "--stdout") stdout_mode = true;
        else if (arg == "--stdin") stdin_mode = true;
        else if (arg.starts_with('-')) throw std::invalid_argument("unknown fmt option '" + arg + "'");
        else {
            has_paths = true;
            if (fs::exists(arg)) {
                for (auto& file : collect_source_files(arg)) files.insert(std::move(file));
            } else {
                std::cerr << "error: cannot read `" << arg << "`\n";
                failed = true;
            }
        }
    }
    if (failed) return 2;
    if (stdin_mode == has_paths) {
        std::cerr << usage;
        return 2;
    }

    const ScratchDirectory scratch;
    const auto input = scratch.path() / "input.keel";
    const auto format = [&](std::string_view source) {
        write_file(input, source);
        const auto result = client.run({"fmt", input.string()});
        std::cerr << result.err;
        if (result.status != 0) throw std::runtime_error("keelc fmt exited with status " + std::to_string(result.status));
        return read_file(input);
    };
    bool changed = false;
    const auto process = [&](const fs::path& file, const std::string& source) {
        try {
            auto formatted = format(source);
            const auto reordered = reorder_props_fields(formatted);
            if (reordered != formatted) formatted = format(reordered);
            if (stdout_mode || (stdin_mode && !check)) std::cout << formatted;
            if (formatted == source) return;
            changed = true;
            if (check && !stdout_mode && !stdin_mode) std::cout << file.string() << '\n';
            if (!check && !stdout_mode && !stdin_mode) {
                const auto real = fs::canonical(file);
                const ScratchDirectory adjacent(real.parent_path());
                const auto temporary = adjacent.path() / "formatted.keel";
                write_file(temporary, formatted);
                fs::permissions(temporary, fs::status(real).permissions());
                fs::rename(temporary, real);
            }
        } catch (const std::runtime_error& error) {
            std::cerr << "error: " << file.string() << ": " << error.what() << '\n';
            failed = true;
        }
    };
    if (stdin_mode) process("<stdin>", {std::istreambuf_iterator<char>(std::cin), {}});
    for (const auto& file : files) {
        try {
            process(file, read_file(file));
        } catch (const std::runtime_error& error) {
            std::cerr << "error: " << error.what() << '\n';
            failed = true;
        }
    }
    if (failed) return 2;
    return check && changed ? 1 : 0;
}

} // namespace keel::ui_tool
