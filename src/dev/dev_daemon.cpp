#include "keel/dev/dev_daemon.hpp"
#include "keel/common/sha256.hpp"

#include <algorithm>
#include <cctype>
#include <fstream>
#include <limits>
#include <map>
#include <stdexcept>
#include <string_view>
#include <utility>

namespace keel::dev {
namespace {

namespace fs = std::filesystem;

using Tokens = std::vector<std::string_view>;

bool word_byte(char c) {
    const auto byte = static_cast<unsigned char>(c);
    return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
           (c >= '0' && c <= '9') || byte >= 0x80 || c == '_';
}

bool skip_comment(std::string_view source, size_t& i) {
    if (source.substr(i, 2) == "//") {
        const auto end = source.find('\n', i + 2);
        i = std::min(end, source.size());
        return true;
    }
    if (source.substr(i, 2) != "/*") return false;
    size_t depth = 1;
    i += 2;
    while (i < source.size() && depth) {
        if (source.substr(i, 2) == "/*") {
            ++depth;
            i += 2;
        } else if (source.substr(i, 2) == "*/") {
            --depth;
            i += 2;
        } else {
            ++i;
        }
    }
    if (depth) throw std::runtime_error("unterminated comment");
    return true;
}

bool template_tag(std::string_view tag) {
    return tag == "f" || tag == "sql" || tag == "cmd" || tag == "log";
}

size_t quoted_end(std::string_view source, size_t start, bool interpolated, unsigned depth = 0) {
    if (depth == 128) throw std::runtime_error("template nesting limit exceeded");
    const char quote = source[start];
    for (size_t i = start + 1; i < source.size();) {
        const char c = source[i++];
        if (c == quote) return i;
        if (c == '\n' || c == '\r') break;
        if (c == '\\' && i < source.size()) {
            ++i;
        } else if (interpolated && (c == '{' || c == '}') && i < source.size() && source[i] == c) {
            ++i;
        } else if (interpolated && c == '{') {
            size_t braces = 1;
            while (braces && i < source.size()) {
                if (skip_comment(source, i)) continue;
                const char next = source[i];
                if (next == '"' || next == '\'') {
                    i = quoted_end(source, i, false, depth + 1);
                } else if (word_byte(next)) {
                    const auto first = i++;
                    while (i < source.size() && word_byte(source[i])) ++i;
                    if (i < source.size() && source[i] == '"' &&
                        template_tag(source.substr(first, i - first)))
                        i = quoted_end(source, i, true, depth + 1);
                } else {
                    ++i;
                    if (next == '{') ++braces;
                    if (next == '}') --braces;
                }
            }
        }
    }
    throw std::runtime_error("unterminated literal");
}

Tokens tokenize(std::string_view source) {
    Tokens tokens;
    bool newline = false;
    for (size_t i = 0; i < source.size();) {
        const char c = source[i];
        if (std::isspace(static_cast<unsigned char>(c))) {
            newline |= c == '\n';
            ++i;
            continue;
        }
        if (skip_comment(source, i)) continue;
        const auto start = i++;
        if (c == '"' || c == '\'') {
            i = quoted_end(source, start, false);
        } else if (word_byte(c)) {
            while (i < source.size() && word_byte(source[i])) ++i;
            if (i < source.size() && source[i] == '"' && template_tag(source.substr(start, i - start)))
                i = quoted_end(source, i, true);
        } else {
            constexpr std::string_view pairs[] = {
                "::", "..", "++", "+=", "->", "-=", "*=", "/=", "%=", "!=", "&&", "&=",
                "||", "|=", "^=", "==", "=>", "<<", "<=", ">>", ">=",
            };
            const auto pair = source.substr(start, 2);
            if (std::ranges::find(pairs, pair) != std::end(pairs)) {
                ++i;
                if ((pair == "<<" || pair == ">>" || pair == "..") && i < source.size() && source[i] == '=')
                    ++i;
            }
        }
        const auto token = source.substr(start, i - start);
        if (newline && !tokens.empty()) {
            const auto prev = tokens.back();
            // Keep automatic statement boundaries for bodies and struct fields.
            constexpr std::string_view no_end[] = {
                "fn", "struct", "pub", "comptime", "package", "import", "lazy",
                "let", "const", "mut", "move", "own", "ref", "dyn", "if", "else",
                "match", "while", "for", "in", "as", "catch", "orelse", "impl", "type",
            };
            constexpr std::string_view no_start[] = {".", "catch", "orelse", "else", ";", "}", ")", "]", ","};
            const char last = prev.back();
            if ((word_byte(last) || last == '"' || last == '\'' || last == ')' || last == ']' || last == '}') &&
                std::ranges::find(no_end, prev) == std::end(no_end) &&
                std::ranges::find(no_start, token) == std::end(no_start))
                tokens.emplace_back(";");
        }
        newline = false;
        tokens.push_back(token);
    }
    while (!tokens.empty() && tokens.back() == ";") tokens.pop_back();
    return tokens;
}

// This pass identifies declaration boundaries and layout tokens. Typed lowering
// and import contracts are checked by the caller and the patch engine.
struct SourceShape {
    Tokens logic;
    std::map<std::string_view, Tokens> views;
    std::map<std::string_view, Tokens> layouts;
};

char closing_delimiter(std::string_view token) {
    if (token == "(") return ')';
    if (token == "[") return ']';
    if (token == "{") return '}';
    return 0;
}

SourceShape source_shape(std::string_view source) {
    const auto tokens = tokenize(source);
    const auto count = tokens.size();
    std::vector<size_t> ends(count, count);
    std::vector<size_t> open;
    for (size_t i = 0; i < count; ++i) {
        const auto token = tokens[i];
        if (closing_delimiter(token)) {
            open.push_back(i);
        } else if (token == ")" || token == "]" || token == "}") {
            if (open.empty() || closing_delimiter(tokens[open.back()]) != token.front())
                throw std::runtime_error("unbalanced delimiters");
            ends[open.back()] = i + 1;
            open.pop_back();
        }
    }
    if (!open.empty()) throw std::runtime_error("unbalanced delimiters");
    const auto next = [&](size_t i) { return closing_delimiter(tokens[i]) ? ends[i] : i + 1; };
    const auto at = [&](size_t i) { return i < count ? tokens[i] : std::string_view{}; };

    SourceShape shape;
    size_t i = 0;
    while (i < count) {
        if (tokens[i] == ";") {
            ++i;
            continue;
        }
        const auto start = i;
        bool view = false;
        bool pure = false;
        bool ordinary = true;
        while (at(i) == "@" || at(i) == "pub" || at(i) == "comptime") {
            if (at(i++) != "@") continue;
            const auto annotation = at(i);
            if (annotation.empty() || !word_byte(annotation.front())) break;
            ++i;
            view |= annotation == "view";
            pure |= annotation == "pure";
            ordinary &= annotation == "view" || annotation == "pure" || annotation == "no_alloc";
            if (at(i) == "(") i = next(i);
            while (at(i) == ";") ++i;
        }
        const auto keyword = at(i);
        const auto name = at(i + 1);
        size_t body = i;
        while (body < count && at(body) != "{" && at(body) != ";") body = next(body);
        const bool has_body = at(body) == "{";
        size_t end = has_body ? next(body) : body;
        // Declarations whose expression contains a block still belong to logic.
        if (keyword != "fn" && keyword != "struct" && keyword != "impl" &&
            keyword != "trait" && keyword != "enum" && end < count)
            while (end < count && at(end) != ";") end = next(end);

        bool style = false;
        if (has_body && keyword == "fn") {
            for (size_t part = i + 2; part < body; part = next(part)) {
                if (at(part) != "->") continue;
                size_t type = part + 1;
                while (type + 2 < body && (at(type + 1) == "." || at(type + 1) == "::")) type += 2;
                style = at(type) == "Style" &&
                    (type + 1 == body || (at(type + 1) == "[" && next(type + 1) == body));
                break;
            }
        }

        if (has_body && keyword == "struct") {
            Tokens layout;
            for (size_t part = start; part <= body; ++part)
                if (at(part) != ";" && at(part) != "pub") layout.push_back(at(part));
            size_t field = body + 1;
            while (field < end - 1) {
                if (at(field) == ";" || at(field) == ",") {
                    ++field;
                    continue;
                }
                size_t after = field;
                while (after < end - 1 && at(after) != ";" && at(after) != "," && at(after) != "=")
                    after = next(after);
                for (size_t part = field; part < after; ++part)
                    if (at(part) != "pub") layout.push_back(at(part));
                layout.emplace_back(",");
                while (after < end - 1 && at(after) != ";" && at(after) != ",") after = next(after);
                field = after;
            }
            if (!shape.layouts.emplace(name, std::move(layout)).second)
                throw std::runtime_error("duplicate struct");
        }

        if (has_body && keyword == "fn" && ordinary && (view || (pure && style))) {
            if (!shape.views.emplace(name, Tokens(tokens.begin() + body + 1, tokens.begin() + end - 1)).second)
                throw std::runtime_error("duplicate view or style function");
            shape.logic.insert(shape.logic.end(), tokens.begin() + start, tokens.begin() + body + 1);
            shape.logic.emplace_back("}");
        } else {
            shape.logic.insert(shape.logic.end(), tokens.begin() + start, tokens.begin() + end);
        }
        i = std::max(end, start + 1);
    }
    return shape;
}

void classify_source(WorkspaceEdit& edit, std::string_view previous) {
    edit.kind = WorkspaceEditKind::Logic;
    try {
        const auto before = source_shape(previous);
        const auto after = source_shape(edit.contents ? std::string_view(*edit.contents) : std::string_view{});
        if (before.layouts != after.layouts) {
            edit.kind = WorkspaceEditKind::StateLayout;
        } else if (before.logic == after.logic) {
            for (const auto& [name, body] : after.views) {
                const auto old = before.views.find(name);
                if (old == before.views.end() || old->second != body) edit.dirty_functions.emplace_back(name);
            }
            edit.kind = edit.dirty_functions.empty() ? WorkspaceEditKind::Unchanged : WorkspaceEditKind::View;
        }
    } catch (const std::runtime_error&) {
        // Let the downstream compiler diagnose an incomplete or ambiguous edit.
    }
}

bool is_hir(const fs::path& file) {
    return file.filename().native().ends_with(fs::path(".view_hir.json").native());
}

std::string read_file(const fs::path& file, uintmax_t size) {
    std::ifstream in(file, std::ios::binary);
    if (size > std::string{}.max_size() ||
        size > static_cast<uintmax_t>(std::numeric_limits<std::streamsize>::max()))
        throw std::runtime_error("workspace file too large: " + file.string());
    std::string bytes(static_cast<size_t>(size), '\0');
    if (!in || !in.read(bytes.data(), static_cast<std::streamsize>(size)) ||
        in.peek() != std::char_traits<char>::eof() || in.bad())
        throw std::runtime_error("cannot read workspace file: " + file.string());
    return bytes;
}

} // namespace

struct WorkspaceWatcher::Impl {
    struct File {
        fs::file_time_type mtime;
        uintmax_t size;
        std::array<uint8_t, 32> digest;
        std::shared_ptr<const std::string> contents;
        const DevCompileTarget* target;
    };

    fs::path workspace;
    std::map<fs::path, DevCompileTarget> packages;
    std::map<fs::path, File> accepted;
    std::map<fs::path, File> observed;
    std::vector<WorkspaceEdit> edits;
    bool pending = false;

    const DevCompileTarget& owner(const fs::path& file) const {
        auto dir = file.parent_path();
        for (;;) {
            if (const auto match = packages.find(dir); match != packages.end()) return match->second;
            if (dir.empty()) throw std::runtime_error("no package or CGU owns: " + file.string());
            dir = dir.parent_path();
        }
    }
};

WorkspaceWatcher::WorkspaceWatcher(fs::path workspace, std::vector<DevPackageRoot> packages)
    : impl_(std::make_unique<Impl>()) {
    impl_->workspace = fs::absolute(workspace).lexically_normal();
    for (auto& package : packages) {
        auto root = package.root.lexically_normal();
        if (root.is_absolute() || root.has_root_path() || (!root.empty() && *root.begin() == "..") ||
            package.target.package.empty() || package.target.cgu.empty())
            throw std::invalid_argument("invalid workspace package root: " + root.string());
        if (root == ".") root.clear();
        if (root.filename().empty()) root = root.parent_path();
        if (!impl_->packages.emplace(std::move(root), std::move(package.target)).second)
            throw std::invalid_argument("duplicate workspace package root");
    }
}

WorkspaceWatcher::~WorkspaceWatcher() = default;
WorkspaceWatcher::WorkspaceWatcher(WorkspaceWatcher&&) noexcept = default;
WorkspaceWatcher& WorkspaceWatcher::operator=(WorkspaceWatcher&&) noexcept = default;

const std::vector<WorkspaceEdit>& WorkspaceWatcher::scan() {
    auto& state = *impl_;
    state.pending = false;
    state.observed.clear();
    state.edits.clear();
    for (auto it = fs::recursive_directory_iterator(state.workspace); it != fs::recursive_directory_iterator(); ++it) {
        const auto& entry = *it;
        if (entry.path().filename() == ".git") {
            it.disable_recursion_pending();
            continue;
        }
        const bool hir = is_hir(entry.path());
        if (!hir && entry.path().extension() != ".keel") continue;
        if (!fs::is_regular_file(entry.symlink_status())) continue;
        const auto relative = entry.path().lexically_relative(state.workspace);
        const auto previous = state.accepted.find(relative);
        const auto mtime = entry.last_write_time();
        const auto size = entry.file_size();
        if (previous != state.accepted.end() && previous->second.mtime == mtime && previous->second.size == size) {
            state.observed.emplace(relative, previous->second);
            continue;
        }

        const auto& target = state.owner(relative);
        auto contents = std::make_shared<const std::string>(read_file(entry.path(), size));
        if (fs::last_write_time(entry.path()) != mtime || fs::file_size(entry.path()) != size)
            throw std::runtime_error("workspace file changed while being read: " + relative.string());
        const auto digest = common::sha256_bytes(*contents);
        state.observed.emplace(relative, Impl::File{mtime, size, digest, contents, &target});
        if (previous != state.accepted.end() && previous->second.digest == digest) continue;

        WorkspaceEdit edit{relative, target, WorkspaceEditKind::ViewHir, *contents, {}};
        if (!hir) {
            classify_source(edit, previous != state.accepted.end() ?
                                      std::string_view(*previous->second.contents) : std::string_view{});
        }
        state.edits.push_back(std::move(edit));
    }
    for (const auto& [path, file] : state.accepted) {
        if (state.observed.contains(path)) continue;
        WorkspaceEdit edit{path, *file.target, WorkspaceEditKind::ViewHir, std::nullopt, {}};
        if (!is_hir(path)) classify_source(edit, *file.contents);
        state.edits.push_back(std::move(edit));
    }
    std::ranges::sort(state.edits, {}, &WorkspaceEdit::path);
    state.pending = true;
    return state.edits;
}

void WorkspaceWatcher::accept() noexcept {
    auto& state = *impl_;
    if (state.pending) {
        state.accepted.swap(state.observed);
        state.observed.clear();
        state.pending = false;
    }
}

} // namespace keel::dev
