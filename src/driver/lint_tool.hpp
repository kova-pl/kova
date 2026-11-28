#pragma once

#include "keel/driver/baseline.hpp"
#if !KEEL_HOST_ONLY
#include "keel/driver/query_session.hpp"
#endif
#include "keel/driver/stage1_bridge.hpp"
#include "keel/common/json.hpp"

#include <algorithm>
#include <atomic>
#include <cctype>
#include <chrono>
#include <cstdint>
#include <cstdlib>
#include <ctime>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <map>
#include <optional>
#include <set>
#include <sstream>
#include <string>
#include <string_view>
#include <system_error>
#include <tuple>
#include <unordered_set>
#include <utility>
#include <vector>

#if defined(_WIN32)
#include <process.h>
#include <windows.h>
#else
#include <sys/wait.h>
#include <unistd.h>
#endif

namespace keel::driver::detail {

namespace fs = std::filesystem;

struct ProcessOutput {
    int status = 1;
    std::string out;
    std::string err;
};

inline std::string shell_quote(std::string_view value) {
#if defined(_WIN32)
    std::string result = "\"";
    for (const char ch : value) {
        if (ch == '"') result += "\\\"";
        else result += ch;
    }
    result += '"';
    return result;
#else
    std::string result = "'";
    for (const char ch : value) {
        if (ch == '\'') result += "'\\''";
        else result += ch;
    }
    result += '\'';
    return result;
#endif
}

inline std::string read_text_file(const fs::path& path) {
    std::ifstream input(path, std::ios::binary);
    if (!input) return {};
    std::ostringstream text;
    text << input.rdbuf();
    return text.str();
}

inline std::uint64_t next_temp_id() {
    static std::atomic<std::uint64_t> counter{0};
    return counter.fetch_add(1, std::memory_order_relaxed) + 1;
}

inline ProcessOutput run_process(const std::string& executable,
                                 const std::vector<std::string>& arguments,
                                 const std::string& working_directory = {}) {
    ProcessOutput result;
    if (executable.empty()) return result;
    std::error_code directory_error;
    const auto directory = fs::temp_directory_path(directory_error);
    if (directory_error) return result;
    const auto stamp = std::to_string(next_temp_id()) + "-" +
        std::to_string(static_cast<std::uint64_t>(
            std::chrono::steady_clock::now().time_since_epoch().count()));
    const auto stdout_path = directory / ("keel-tool-" + stamp + ".out");
    const auto stderr_path = directory / ("keel-tool-" + stamp + ".err");

    std::string command;
    if (!working_directory.empty()) command += "cd " + shell_quote(working_directory) + " && ";
    command += shell_quote(executable);
    for (const auto& argument : arguments) command += ' ' + shell_quote(argument);
    command += " > " + shell_quote(stdout_path.string()) + " 2> " + shell_quote(stderr_path.string());

    const int raw = std::system(command.c_str());
#if defined(_WIN32)
    result.status = raw;
#else
    if (raw == -1) result.status = 127;
    else if (WIFEXITED(raw)) result.status = WEXITSTATUS(raw);
    else if (WIFSIGNALED(raw)) result.status = 128 + WTERMSIG(raw);
    else result.status = 1;
#endif
    result.out = read_text_file(stdout_path);
    result.err = read_text_file(stderr_path);
    std::error_code error;
    fs::remove(stdout_path, error);
    error.clear();
    fs::remove(stderr_path, error);
    return result;
}

inline std::string canonical_string(const fs::path& path) {
    std::error_code error;
    auto canonical = fs::weakly_canonical(path, error);
    if (error) canonical = fs::absolute(path, error);
    if (error) canonical = path;
    return canonical.generic_string();
}

inline std::string display_path(const fs::path& path) {
    std::error_code error;
    const auto absolute = fs::weakly_canonical(path, error);
    if (error) return path.generic_string();
    auto relative = fs::relative(absolute, fs::current_path(), error);
    if (error || relative.empty()) return absolute.generic_string();
    const auto text = relative.generic_string();
    if (text == "." || text == ".." || text.starts_with("../")) return absolute.generic_string();
    return text;
}

inline bool excluded_directory(std::string_view name) {
    return name == ".git" || name == "build" || name == "keel-out" ||
        name == ".keel-cache" || name == "node_modules";
}

inline void collect_keel_files(const fs::path& directory, std::vector<fs::path>& output) {
    std::error_code error;
    if (!fs::is_directory(directory, error)) return;
    fs::recursive_directory_iterator iterator(
        directory, fs::directory_options::skip_permission_denied, error);
    const fs::recursive_directory_iterator end;
    while (!error && iterator != end) {
        const auto& entry = *iterator;
        if (entry.is_directory(error)) {
            if (excluded_directory(entry.path().filename().string())) iterator.disable_recursion_pending();
        } else if (entry.is_regular_file(error) && entry.path().extension() == ".keel") {
            output.push_back(entry.path());
        }
        iterator.increment(error);
    }
}

inline fs::path find_project_root(const fs::path& start) {
    std::error_code error;
    auto path = fs::absolute(start, error);
    if (error) path = start;
    if (fs::is_regular_file(path, error)) path = path.parent_path();
    while (!path.empty()) {
        if (fs::is_regular_file(path / "keel.mod", error)) return path;
        const auto parent = path.parent_path();
        if (parent == path) break;
        path = parent;
    }
    return {};
}

struct TargetDiscovery {
    std::vector<std::string> files;
    std::string project_root;
};

inline bool discover_targets(const std::vector<std::string>& inputs,
                             TargetDiscovery& result,
                             std::string& error) {
    const auto add = [&](const fs::path& file) {
        result.files.push_back(canonical_string(file));
    };
    const auto explicit_inputs = !inputs.empty();
    auto requested = inputs;
    if (requested.empty()) requested.push_back(".");

    for (const auto& input : requested) {
        if (input.empty()) {
            error = "empty target path";
            return false;
        }
        std::string base = input;
        bool recursive = false;
        if (base == "..." || base == "./...") {
            base = ".";
            recursive = true;
        } else if (base.ends_with("/...")) {
            base.resize(base.size() - 4);
            if (base.empty()) base = ".";
            recursive = true;
        }
        std::error_code ec;
        const fs::path path(base);
        if (fs::is_directory(path, ec)) {
            std::vector<fs::path> found;
            collect_keel_files(path, found);
            for (const auto& file : found) add(file);
        } else if (fs::is_regular_file(path, ec)) {
            if (path.extension() != ".keel") {
                error = "target is not a .keel file: " + input;
                return false;
            }
            add(path);
        } else if (recursive) {
            error = "target directory does not exist: " + base;
            return false;
        } else {
            error = "target does not exist: " + input;
            return false;
        }
    }

    std::sort(result.files.begin(), result.files.end());
    result.files.erase(std::unique(result.files.begin(), result.files.end()), result.files.end());
    if (result.files.empty() && !explicit_inputs) {
        const auto root = find_project_root(fs::current_path());
        if (!root.empty()) {
            std::vector<fs::path> found;
            collect_keel_files(root, found);
            for (const auto& file : found) add(file);
            std::sort(result.files.begin(), result.files.end());
            result.files.erase(std::unique(result.files.begin(), result.files.end()), result.files.end());
        }
    }
    if (result.files.empty()) {
        error = "no .keel targets found";
        return false;
    }
    const auto root = find_project_root(result.files.front());
    result.project_root = root.empty() ? std::string{} : canonical_string(root);
    return true;
}

inline std::string json_escape(std::string_view text) {
    std::string result;
    result.reserve(text.size() + 8);
    for (const unsigned char ch : text) {
        switch (ch) {
            case '"': result += "\\\""; break;
            case '\\': result += "\\\\"; break;
            case '\b': result += "\\b"; break;
            case '\f': result += "\\f"; break;
            case '\n': result += "\\n"; break;
            case '\r': result += "\\r"; break;
            case '\t': result += "\\t"; break;
            default:
                if (ch < 0x20) {
                    constexpr char hex[] = "0123456789abcdef";
                    result += "\\u00";
                    result += hex[(ch >> 4) & 0xf];
                    result += hex[ch & 0xf];
                } else {
                    result += static_cast<char>(ch);
                }
        }
    }
    return result;
}

inline std::string json_string(std::string_view text) {
    return "\"" + json_escape(text) + "\"";
}

inline std::string shell_join(const std::vector<std::string>& argv) {
    std::string command;
    for (const auto& argument : argv) {
        if (!command.empty()) command.push_back(' ');
        command += shell_quote(argument);
    }
    return command;
}

inline std::optional<Stage1Snapshot> parse_snapshot_json(std::string_view text) {
    return parse_stage1_snapshot(text);
}

inline std::string resolve_reported_path(const std::string& entry, std::string_view reported) {
    if (reported.empty()) return canonical_string(entry);
    const fs::path value(reported);
    if (value.is_absolute()) return canonical_string(value);
    return canonical_string(fs::path(entry).parent_path() / value);
}

inline void remap_snapshot_paths(Stage1Snapshot& snapshot,
                                 const std::string& from,
                                 const std::string& to) {
    const auto source = canonical_string(from);
    const auto target = canonical_string(to);
    const auto remap = [&](std::string& file) {
        if (file.empty()) return;
        if (resolve_reported_path(source, file) == source) file = target;
    };
    for (auto& file : snapshot.files) {
        remap(file.path);
        for (auto& import : file.imports) remap(import.file);
    }
    for (auto& symbol : snapshot.symbols) remap(symbol.file);
    for (auto& reference : snapshot.references) {
        remap(reference.file);
        remap(reference.target_file);
    }
    for (auto& diagnostic : snapshot.diagnostics) remap(diagnostic.file);
    for (auto& lint : snapshot.lints) remap(lint.file);
}

inline bool is_keel_compiler(const std::string& executable) {
    if (executable.empty()) return false;
    const auto output = run_process(executable, {"--version"});
    return output.status == 0 && output.out.find("keelc") != std::string::npos;
}

inline std::optional<Stage1Snapshot> snapshot_from_compiler(const std::string& compiler,
                                                           const std::string& entry) {
    if (compiler.empty()) return std::nullopt;
    const auto output = run_process(compiler, {"check", canonical_string(entry), "--emit-sema-json"});
    return parse_snapshot_json(output.out);
}

inline const std::map<std::string, std::string>& lint_codes() {
    static const std::map<std::string, std::string> codes{
        {"unused_imports", "W0101"},
        {"unused_variables", "W0102"},
        {"unused_mut", "W0103"},
        {"dead_code", "W0104"},
        {"unreachable_code", "W0105"},
        {"shadowed_binding", "W0106"},
        {"redundant_concat", "W0107"},
        {"unclosed_resource", "W0108"},
        {"must_use", "W0109"},
        {"deprecated", "W0110"},
    };
    return codes;
}

inline bool known_lint_rule(std::string_view rule) {
    return lint_codes().contains(std::string(rule));
}

#if !KEEL_HOST_ONLY
inline std::optional<Stage1Snapshot> snapshot_from_stage0(
    const std::string& entry,
    const SourceOverlay* overlay = nullptr) {
    try {
        SemanticQueryOptions options;
        options.local_lints = true;
        static SemanticQuerySession session;
        const auto publication = session.analyze(canonical_string(entry), options,
                                                 std::stop_token{}, overlay);
        if (!publication.value) return std::nullopt;
        const auto& analysis = *publication.value;
        Stage1Snapshot snapshot;
        snapshot.schema_version = 1;
        for (const auto& source : analysis.program.sources) {
            Stage1File file;
            file.path = source->path();
            snapshot.files.push_back(std::move(file));
        }
        for (const auto& diagnostic : analysis.diagnostics.diagnostics()) {
            const auto location = analysis.program.locate(diagnostic.span);
            Stage1Diagnostic converted;
            converted.code = diagnostic.code;
            converted.message = diagnostic.message;
            converted.hint = diagnostic.hint;
            converted.file = location.source ? location.source->path() : entry;
            converted.offset = location.span.offset;
            converted.length = location.span.length;
            if (location.source) {
                const auto start = location.source->line_col(location.span.offset);
                const auto end = location.source->line_col(location.span.offset + location.span.length);
                converted.line = static_cast<int>(start.line);
                converted.col = static_cast<int>(start.col);
                converted.end_line = static_cast<int>(end.line);
                converted.end_col = static_cast<int>(end.col);
            }
            converted.severity = diagnostic.severity == Severity::Error ? "error" :
                diagnostic.severity == Severity::Warning ? "warning" : "note";
            if (converted.severity == "warning" && known_lint_rule(converted.code)) {
                Stage1Lint lint;
                lint.rule = converted.code;
                lint.code = lint_codes().at(converted.code);
                lint.severity = "warning";
                lint.message = converted.message;
                lint.file = converted.file;
                lint.offset = converted.offset;
                lint.length = converted.length;
                lint.line = converted.line;
                lint.col = converted.col;
                lint.end_line = converted.end_line;
                lint.end_col = converted.end_col;
                snapshot.lints.push_back(std::move(lint));
            } else {
                snapshot.diagnostics.push_back(std::move(converted));
            }
        }
        return snapshot;
    } catch (const std::exception&) {
        return std::nullopt;
    }
}

#endif

inline std::optional<Stage1Snapshot> analyze_snapshot_for(const std::string& entry,
                                                          const std::string& compiler) {
    const auto path = canonical_string(entry);
#if KEEL_HOST_ONLY
    (void)compiler;
    return analyze_with_stage1(path, nullptr, true);
#else
    if (has_stage1_analyzer()) return analyze_with_stage1(path, nullptr, true);
    if (!compiler.empty()) {
        if (auto snapshot = snapshot_from_compiler(compiler, path)) return snapshot;
    }
    return snapshot_from_stage0(path);
#endif
}

inline bool snapshot_has_errors(const Stage1Snapshot& snapshot) {
    return std::ranges::any_of(snapshot.diagnostics, [](const Stage1Diagnostic& diagnostic) {
        return diagnostic.severity == "error";
    });
}

inline bool fixable_lint(const Stage1Lint& lint) {
    if (lint.fix_title.empty()) return false;
    return lint.fix_start != lint.fix_end || !lint.fix_replacement.empty();
}

inline bool validate_candidate(const std::string& entry,
                               const std::string& content,
                               const std::string& compiler) {
    const auto path = canonical_string(entry);
    const SourceOverlay overlay{{path, content}};
    if (const auto snapshot = analyze_with_stage1(path, &overlay, true))
        return !snapshot_has_errors(*snapshot);
#if KEEL_HOST_ONLY
    (void)compiler;
    return false;
#else
    if (!compiler.empty()) {
        const auto directory = fs::path(path).parent_path();
        const auto candidate = directory /
            (".keel-lint-" + std::to_string(next_temp_id()) + ".keel");
        {
            std::ofstream output(candidate, std::ios::binary);
            output << content;
            if (!output) {
                std::error_code error;
                fs::remove(candidate, error);
                return false;
            }
        }
        const auto snapshot = snapshot_from_compiler(compiler, candidate.generic_string());
        std::error_code error;
        fs::remove(candidate, error);
        return snapshot && !snapshot_has_errors(*snapshot);
    }
    try {
        SemanticQueryOptions options;
        options.local_lints = false;
        static SemanticQuerySession session;
        const auto publication = session.analyze(path, options, {}, &overlay);
        return publication.value && !publication.value->diagnostics.has_errors();
    } catch (const std::exception&) {
        return false;
    }
#endif
}

inline bool atomic_write_file(const fs::path& path, std::string_view content) {
    static std::atomic<std::uint64_t> sequence{0};
    const auto id = sequence.fetch_add(1, std::memory_order_relaxed) + 1;
    const auto stamp = std::chrono::steady_clock::now().time_since_epoch().count();
#if defined(_WIN32)
    const auto process = static_cast<long long>(_getpid());
#else
    const auto process = static_cast<long long>(getpid());
#endif
    auto temporary = path;
    temporary += ".keel-lint-" + std::to_string(process) + "-" +
        std::to_string(static_cast<unsigned long long>(stamp)) + "-" + std::to_string(id) + ".tmp";
    {
        std::ofstream output(temporary, std::ios::binary | std::ios::trunc);
        output.write(content.data(), static_cast<std::streamsize>(content.size()));
        output.flush();
        if (!output) {
            std::error_code error;
            fs::remove(temporary, error);
            return false;
        }
    }
    std::error_code error;
#if defined(_WIN32)
    if (!MoveFileExW(temporary.c_str(), path.c_str(),
                     MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH)) {
        std::error_code ignored;
        fs::remove(temporary, ignored);
        return false;
    }
#else
    fs::rename(temporary, path, error);
    if (error) {
        std::error_code ignored;
        fs::remove(temporary, ignored);
        return false;
    }
#endif
    return true;
}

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

struct AllowAnnotation {
    int line = 0;
    int col = 1;
    int target_line = 0;
    int symbol_index = -1;
    std::string rule;
    std::string reason;
    bool has_reason = false;
};

inline std::string trim_copy(std::string_view text);

struct SourceFileModel {
    std::string path;
    std::string relative_path;
    std::string content;
    std::vector<std::string> lines;
    std::vector<SourceToken> tokens;
    std::vector<SourceSymbol> symbols;
    std::vector<AllowAnnotation> allows;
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

    [[nodiscard]] std::string symbol_name(int line) const {
        const auto* symbol = enclosing_symbol(line);
        return symbol ? symbol->name : std::string{};
    }

    [[nodiscard]] bool symbol_has_annotation(const SourceSymbol& symbol,
                                             std::string_view name) const {
        const auto needle = "@" + std::string(name);
        const auto same_line = line_text(symbol.start_line);
        if (same_line.find(needle) != std::string_view::npos) return true;
        for (int line = symbol.start_line - 1; line >= 1; --line) {
            const auto text = trim_copy(line_text(line));
            if (text.empty() || text.front() != '@') break;
            if (text.find(needle) != std::string::npos) return true;
        }
        return false;
    }

    [[nodiscard]] std::string body_text(const SourceSymbol& symbol) const {
        if (symbol.end_offset <= symbol.start_offset ||
            symbol.start_offset >= content.size()) {
            return {};
        }
        const auto length = std::min(symbol.end_offset, content.size()) - symbol.start_offset;
        return content.substr(symbol.start_offset, length);
    }

    [[nodiscard]] std::string sanitized_body(const SourceSymbol& symbol) const {
        if (symbol.end_offset <= symbol.start_offset ||
            symbol.start_offset >= sanitized.size()) {
            return {};
        }
        const auto length = std::min(symbol.end_offset, sanitized.size()) - symbol.start_offset;
        return sanitized.substr(symbol.start_offset, length);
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

inline std::string compact_text(std::string_view text) {
    std::string out;
    out.reserve(text.size());
    for (const unsigned char ch : text) {
        if (std::isspace(ch)) continue;
        out += static_cast<char>(ch);
    }
    return out;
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

inline int next_code_line(const SourceFileModel& model, int start_line) {
    for (int line = start_line; line <= static_cast<int>(model.lines.size()); ++line) {
        const auto text = trim_copy(model.line_text(line));
        if (text.empty() || text.starts_with("//") || text.starts_with("/*") ||
            text.starts_with("*") || text.starts_with("*/") || text.starts_with("@")) {
            continue;
        }
        return line;
    }
    return 0;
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

inline std::optional<std::string> parse_allow_reason(std::string_view text) {
    auto index = text.find("reason");
    while (index != std::string_view::npos) {
        const auto before_ok = index == 0 ||
            (!std::isalnum(static_cast<unsigned char>(text[index - 1])) &&
             text[index - 1] != '_');
        const auto after = index + 6;
        const auto after_ok = after >= text.size() ||
            (!std::isalnum(static_cast<unsigned char>(text[after])) &&
             text[after] != '_');
        if (!before_ok || !after_ok) {
            index = text.find("reason", index + 1);
            continue;
        }
        auto cursor = after;
        while (cursor < text.size() &&
               std::isspace(static_cast<unsigned char>(text[cursor]))) {
            ++cursor;
        }
        if (cursor >= text.size() || (text[cursor] != ':' && text[cursor] != '=')) {
            index = text.find("reason", index + 1);
            continue;
        }
        ++cursor;
        while (cursor < text.size() &&
               std::isspace(static_cast<unsigned char>(text[cursor]))) {
            ++cursor;
        }
        if (cursor >= text.size() || (text[cursor] != '"' && text[cursor] != '\'')) {
            return std::nullopt;
        }
        const char quote = text[cursor++];
        std::string reason;
        bool escape = false;
        for (; cursor < text.size(); ++cursor) {
            const char ch = text[cursor];
            if (escape) {
                switch (ch) {
                    case 'n': reason += '\n'; break;
                    case 'r': reason += '\r'; break;
                    case 't': reason += '\t'; break;
                    default: reason += ch; break;
                }
                escape = false;
            } else if (ch == '\\') {
                escape = true;
            } else if (ch == quote) {
                return reason;
            } else {
                reason += ch;
            }
        }
        return std::nullopt;
    }
    return std::nullopt;
}

inline SourceFileModel load_source_model(const std::string& path,
                                         const std::string& relative_path) {
    SourceFileModel model;
    model.path = canonical_string(path);
    model.relative_path = relative_path;
    model.content = read_text_file(model.path);
    model.lines = split_source_lines(model.content, model.line_starts);
    model.sanitized = sanitize_source(model.content);
    model.tokens = tokenize_sanitized(model.sanitized);
    model.symbols = discover_source_symbols(model.tokens, model.content);

    for (int line = 1; line <= static_cast<int>(model.lines.size()); ++line) {
        const auto& text = model.lines[static_cast<std::size_t>(line - 1)];
        const auto sanitized_line = model.sanitized.substr(
            model.line_start(line), text.size());
        std::size_t search = 0;
        while ((search = sanitized_line.find("@allow", search)) != std::string::npos) {
            if (search > 0 &&
                (std::isalnum(static_cast<unsigned char>(sanitized_line[search - 1])) ||
                 sanitized_line[search - 1] == '_')) {
                search += 6;
                continue;
            }
            const auto open = text.find('(', search + 6);
            if (open == std::string::npos) break;
            const auto close = find_allow_close(text, open);
            if (!close) break;

            const auto inner = std::string_view(text).substr(open + 1, *close - open - 1);
            const auto comma = find_top_level_comma(inner);
            AllowAnnotation annotation;
            annotation.line = line;
            annotation.col = static_cast<int>(search) + 1;
            annotation.rule = trim_copy(inner.substr(0, comma));
            if (comma != std::string_view::npos) {
                const auto reason = parse_allow_reason(inner.substr(comma + 1));
                if (reason && !trim_copy(*reason).empty()) {
                    annotation.reason = *reason;
                    annotation.has_reason = true;
                }
            }

            int target_line = next_code_line(model, line + 1);
            const auto remainder = trim_copy(std::string_view(text).substr(*close + 1));
            if (!remainder.empty() && !remainder.starts_with("//")) target_line = line;
            annotation.target_line = target_line;
            if (target_line > 0) {
                for (std::size_t index = 0; index < model.symbols.size(); ++index) {
                    if (model.symbols[index].start_line == target_line) {
                        annotation.symbol_index = static_cast<int>(index);
                        break;
                    }
                }
            }
            model.allows.push_back(std::move(annotation));
            search = *close + 1;
        }
    }
    return model;
}

inline bool annotation_applies_to(const SourceFileModel& model,
                                  const AllowAnnotation& annotation,
                                  std::string_view rule,
                                  std::string_view code,
                                  int line) {
    if (annotation.rule != rule && annotation.rule != code) return false;
    if (annotation.line == line) return true;
    if (annotation.target_line == line) return true;
    if (annotation.symbol_index >= 0 &&
        static_cast<std::size_t>(annotation.symbol_index) < model.symbols.size()) {
        const auto& symbol = model.symbols[static_cast<std::size_t>(annotation.symbol_index)];
        if (symbol.contains_line(line)) return true;
    }
    return false;
}

inline const AllowAnnotation* find_valid_allow(const SourceFileModel& model,
                                               std::string_view rule,
                                               std::string_view code,
                                               int line) {
    for (const auto& annotation : model.allows) {
        if (!annotation.has_reason) continue;
        if (annotation_applies_to(model, annotation, rule, code, line)) return &annotation;
    }
    return nullptr;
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

    SourceOverlay overlay;
    overlay.emplace(path, source);
#if KEEL_HOST_ONLY
    return analyze_with_stage1(path, &overlay, true);
#else
    if (has_stage1_analyzer()) return analyze_with_stage1(path, &overlay, true);

    if (!compiler.empty()) {
        std::error_code error;
        const auto directory = fs::temp_directory_path(error);
        if (!error) {
            const auto candidate = directory /
                ("keel-lint-" + std::to_string(next_temp_id()) + "-" +
                 std::to_string(static_cast<unsigned long long>(
                     std::chrono::steady_clock::now().time_since_epoch().count())) +
                 ".keel");
            if (atomic_write_file(candidate, source)) {
                struct Cleanup {
                    fs::path path;
                    ~Cleanup() {
                        std::error_code error;
                        fs::remove(path, error);
                    }
                } cleanup{candidate};
                if (auto snapshot = snapshot_from_compiler(compiler, candidate.generic_string())) {
                    remap_snapshot_paths(*snapshot, candidate.generic_string(), path);
                    return snapshot;
                }
            }
        }
    }
    return snapshot_from_stage0(path, &overlay);
#endif
}

inline bool source_uses_memory_manager(const SourceFileModel& model,
                                       const SourceSymbol& symbol) {
    const auto compact = compact_text(model.sanitized_body(symbol));
    return compact.find("with(mem:") != std::string::npos;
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

struct SourceParameter {
    std::string name;
    std::string type;
    int line = 0;
    bool is_mut = false;
    bool is_move = false;
    bool is_ref = false;
    bool is_self = false;
};

inline std::vector<SourceParameter> source_parameters(const SourceFileModel& model,
                                                      const SourceSymbol& symbol) {
    std::vector<SourceParameter> parameters;
    if (symbol.kind != "fn") return parameters;
    const auto body_begin = std::min(symbol.body_first_token, model.tokens.size());
    std::size_t open = model.tokens.size();
    for (std::size_t i = symbol.first_token; i < body_begin; ++i) {
        if (model.tokens[i].text == "(") {
            open = i;
            break;
        }
    }
    if (open >= model.tokens.size()) return parameters;
    std::size_t close = open + 1;
    int depth = 1;
    for (; close < body_begin; ++close) {
        if (model.tokens[close].text == "(") {
            ++depth;
        } else if (model.tokens[close].text == ")") {
            --depth;
            if (depth == 0) break;
        }
    }
    if (close >= body_begin) close = body_begin;

    for (const auto& [segment_begin, segment_end] :
         split_token_segments(model, open + 1, close)) {
        SourceParameter parameter;
        parameter.line = model.tokens[segment_begin].line;
        for (std::size_t i = segment_begin; i < segment_end; ++i) {
            const auto& text = model.tokens[i].text;
            if (text == "mut") parameter.is_mut = true;
            else if (text == "move") parameter.is_move = true;
            else if (text == "ref" || text == "&" || text == "*") parameter.is_ref = true;
            else if (text == "self") parameter.is_self = true;
        }
        if (parameter.is_self) continue;
        const auto colon = find_token(model, segment_begin, segment_end, ":");
        if (colon) {
            for (std::size_t i = segment_begin; i < *colon; ++i) {
                if (model.tokens[i].kind == SourceToken::Kind::Identifier &&
                    model.tokens[i].text != "pub" && model.tokens[i].text != "mut" &&
                    model.tokens[i].text != "move") {
                    parameter.name = model.tokens[i].text;
                    break;
                }
            }
            parameter.type = token_span_text(model, *colon + 1, segment_end);
        }
        if (!parameter.type.empty()) parameters.push_back(std::move(parameter));
    }
    return parameters;
}

inline std::string source_return_type(const SourceFileModel& model,
                                      const SourceSymbol& symbol) {
    if (symbol.kind != "fn") return {};
    const auto end = std::min(symbol.body_first_token, model.tokens.size());
    const auto start = std::min(symbol.first_token, model.tokens.size());
    if (start >= end) return {};
    const auto header = token_span_text(model, start, end);
    const auto arrow = header.find("->");
    if (arrow == std::string::npos) return {};
    auto result = header.substr(arrow + 2);
    const auto brace = result.find('{');
    if (brace != std::string::npos) result.resize(brace);
    return trim_copy(result);
}

inline bool is_large_value_type(const SourceFileModel& model, std::string_view raw_type,
                                std::uint64_t* size_out = nullptr) {
    std::string compact;
    compact.reserve(raw_type.size());
    for (const unsigned char ch : raw_type) {
        if (!std::isspace(ch)) compact += static_cast<char>(ch);
    }
    if (compact.starts_with("[") || compact.starts_with("fn") ||
        compact.starts_with("dyn") || compact.starts_with("ref") ||
        compact.starts_with("&") || compact.starts_with("*")) {
        return false;
    }
    const auto base = base_type_name(raw_type);
    if (base.empty()) return false;
    const auto* symbol = find_struct_symbol(model, base);
    if (!symbol) return false;
    const auto size = estimate_struct_bytes(model, base);
    if (size_out) *size_out = size;
    return size >= 64;
}

inline Stage1Lint make_source_lint(const SourceFileModel& model,
                                   std::string rule,
                                   std::string code,
                                   std::string message,
                                   int line,
                                   int col,
                                   std::string fix_title = {}) {
    Stage1Lint lint;
    lint.rule = std::move(rule);
    lint.code = std::move(code);
    lint.severity = "warning";
    lint.message = std::move(message);
    lint.file = model.path;
    lint.line = std::max(1, line);
    lint.col = std::max(1, col);
    lint.end_line = lint.line;
    lint.offset = static_cast<int64_t>(model.line_start(lint.line)) + lint.col - 1;
    lint.length = std::max<int64_t>(1, static_cast<int64_t>(model.line_text(lint.line).size()));
    lint.end_col = lint.col + static_cast<int>(lint.length);
    lint.fix_title = std::move(fix_title);
    return lint;
}

struct ProgressiveRuleMeta {
    std::string category;
    std::string ai_hint;
    std::string suggested_annotation;
};

inline ProgressiveRuleMeta progressive_rule_meta(std::string_view rule) {
    if (rule == "W_TAIL_ALLOC_IN_LOOP") {
        return {"tail_latency",
                "Hoist the allocation out of the loop or bind a request-scoped arena with "
                "`with (mem: arena)` so the hot path does not allocate per iteration.",
                "with (mem: arena)"};
    }
    if (rule == "W_UNBOUNDED_ALLOC_BOUNDARY") {
        return {"memory_safety",
                "Bound the decoded/request payload before allocating; check a byte or item "
                "budget and return a controlled error when it is exceeded.",
                "if size > max_size { return Err(...) }"};
    }
    if (rule == "W_MISSING_PURE_CANDIDATE") {
        return {"ai_optimization",
                "The function reads no context and performs no I/O. Add `@pure` to unlock "
                "comptime folding, common-subexpression elimination, and stronger CSE.",
                "@pure"};
    }
    if (rule == "W_MISSING_NO_ALLOC_CANDIDATE") {
        return {"ai_optimization",
                "The function performs no heap allocation. Add `@no_alloc` to lock the "
                "deterministic zero-allocation hot path and prevent regressions.",
                "@no_alloc"};
    }
    if (rule == "W_LARGE_VALUE_COPY") {
        return {"tail_latency",
                "Large structs copied by value inflate stack traffic and cache pressure. "
                "Take a reference or `move` the value, or acknowledge the cold path with "
                "`@allow(W_LARGE_VALUE_COPY, reason: \"...\")`.",
                "ref"};
    }
    if (rule == "W_ALLOC_IN_NO_ALLOC") {
        return {"tail_latency",
                "An `@no_alloc` function must stay on the deterministic zero-allocation path. "
                "Remove the allocation or move it outside the annotated function.",
                "@no_alloc"};
    }
    if (rule == "W_SUSPEND_IN_NO_SUSPEND") {
        return {"tail_latency",
                "An `@no_suspend` function or a lock-holding critical section must not block. "
                "Move the suspendable call outside the critical section or drop the guard first.",
                "@no_suspend"};
    }
    if (rule == "W_ALLOW_MISSING_REASON") {
        return {"correctness",
                "Every `@allow` must carry an auditable reason; add "
                "`reason: \"...\"` or remove the annotation.",
                "@allow(RULE, reason: \"why this is safe\")"};
    }
    if (rule == "W_STALE_BASELINE_ENTRY") {
        return {"baseline",
                "The finding no longer exists. Prune the stale confirmation with "
                "`keelc lint --update-baseline`.",
                ""};
    }
    if (rule == "ui-max-nesting-depth") {
        return {"ui",
                "Extract the nested subtree into a named private `@view` helper so "
                "each function stays shallow and reviewable.",
                "@view"};
    }
    if (rule == "ui-inline-complex-compute") {
        return {"ui",
                "Hoist the match or loop into a `let xxx = memo(|| ...)` binding at "
                "the top of the `@view` function.",
                "memo"};
    }
    if (rule == "ui-non-void-handler") {
        return {"ui",
                "Event handlers must return `void`; move blocking guards into a "
                "reactive `Rx[bool]` property.",
                "Rx[bool]"};
    }
    if (rule == "ui-missing-list-key") {
        return {"ui",
                "Render dynamic collections through `Each` or `VirtualList` and "
                "provide a stable `key:` field.",
                "key"};
    }
    if (rule == "ui-suspending-view") {
        return {"ui",
                "`@view` functions must stay synchronous; move suspending or I/O "
                "work into a non-view task and publish results through a signal.",
                "@view"};
    }
    return {"correctness", "", ""};
}

inline std::string category_for_rule(std::string_view rule) {
    if (rule == "unclosed_resource" || rule == "must_use") return "memory_safety";
    return progressive_rule_meta(rule).category;
}

inline std::string lower_ascii(std::string_view text) {
    std::string out(text);
    for (auto& ch : out) {
        ch = static_cast<char>(std::tolower(static_cast<unsigned char>(ch)));
    }
    return out;
}

inline bool body_has_token(const SourceFileModel& model,
                           const SourceSymbol& symbol,
                           std::string_view token_text) {
    const auto begin = std::min(symbol.body_first_token + 1, model.tokens.size());
    const auto end = std::min(symbol.body_last_token, model.tokens.size());
    for (std::size_t i = begin; i < end; ++i) {
        if (model.tokens[i].text == token_text) return true;
    }
    return false;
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

inline bool body_has_io_call(const SourceFileModel& model,
                             const SourceSymbol& symbol) {
    static const std::set<std::string> io_names{
        "println", "print", "eprintln", "eprint", "read", "write", "open",
        "close", "flush", "sleep", "spawn", "send", "recv", "request",
        "response", "connect", "listen", "accept", "assert", "assert_eq",
    };
    const auto begin = std::min(symbol.body_first_token + 1, model.tokens.size());
    const auto end = std::min(symbol.body_last_token, model.tokens.size());
    for (std::size_t i = begin; i < end; ++i) {
        if (model.tokens[i].kind == SourceToken::Kind::Identifier &&
            io_names.contains(model.tokens[i].text)) {
            return true;
        }
    }
    return false;
}

inline bool function_has_call(const SourceFileModel& model,
                              const SourceSymbol& symbol) {
    static const std::set<std::string> control{
        "if", "while", "for", "match", "with", "return", "catch", "orelse",
        "try", "defer", "when", "switch", "fn", "new", "comptime",
    };
    const auto begin = std::min(symbol.body_first_token + 1, model.tokens.size());
    const auto end = std::min(symbol.body_last_token, model.tokens.size());
    for (std::size_t i = begin; i + 1 < end; ++i) {
        if (model.tokens[i].kind != SourceToken::Kind::Identifier) continue;
        if (control.contains(model.tokens[i].text)) continue;
        if (model.tokens[i + 1].text == "(") return true;
    }
    return false;
}

inline std::vector<std::pair<std::size_t, std::size_t>> source_loops(
    const SourceFileModel& model, const SourceSymbol& symbol) {
    std::vector<std::pair<std::size_t, std::size_t>> loops;
    const auto begin = std::min(symbol.body_first_token + 1, model.tokens.size());
    const auto end = std::min(symbol.body_last_token, model.tokens.size());
    for (std::size_t i = begin; i < end; ++i) {
        if (model.tokens[i].text != "while" && model.tokens[i].text != "for") continue;
        std::size_t open = i + 1;
        while (open < end && model.tokens[open].text != "{") ++open;
        if (open >= end) continue;
        const auto close = match_brace(model.tokens, open);
        if (close >= end) continue;
        loops.emplace_back(open, close);
    }
    return loops;
}

inline std::optional<int> loop_allocation_line(const SourceFileModel& model,
                                               std::size_t open,
                                               std::size_t close) {
    for (std::size_t i = open + 1; i < close; ++i) {
        const auto& token = model.tokens[i];
        if (token.text == "new" || token.text == "++") return token.line;
    }
    return std::nullopt;
}

inline bool handler_like_function(const SourceFileModel& model,
                                  const SourceSymbol& symbol) {
    const auto name = lower_ascii(symbol.name);
    for (const std::string_view fragment : {"handle", "request", "route", "serve",
                                            "http", "net", "decode", "parse",
                                            "accept", "read", "write"}) {
        if (name.find(fragment) != std::string::npos) return true;
    }
    const auto signature_end = model.line_start(symbol.body_start_line);
    const auto signature = model.content.substr(
        symbol.start_offset, signature_end > symbol.start_offset
            ? signature_end - symbol.start_offset : 0);
    return signature.find("Http") != std::string::npos ||
        signature.find("Request") != std::string::npos ||
        signature.find("Connection") != std::string::npos ||
        signature.find("Socket") != std::string::npos;
}

inline bool has_explicit_budget(const SourceFileModel& model,
                                const SourceSymbol& symbol) {
    const auto body = lower_ascii(compact_text(model.sanitized_body(symbol)));
    return body.find("limit") != std::string::npos ||
        body.find("budget") != std::string::npos ||
        body.find("max_size") != std::string::npos ||
        body.find("max_bytes") != std::string::npos ||
        body.find("max_len") != std::string::npos;
}

inline bool has_any_allocation(const SourceFileModel& model,
                               const SourceSymbol& symbol) {
    for (const std::string_view token : {"new", "Vec", "HashMap", "HashSet",
                                         "String", "Bytes", "with_capacity", "++"}) {
        if (body_has_token(model, symbol, token)) return true;
    }
    return false;
}

// ── RFC-0003 UI static gates ────────────────────────────────────────────────
//
// The UI pass is entirely source-driven so it behaves identically with or
// without a semantic snapshot. The snapshot only enriches `ui-suspending-view`
// with `may_suspend` facts inferred by Stage-1. Files that declare no
// `@view` function and no `*Props` struct return before tokenization.

struct UiToken {
    std::string text;
    std::size_t offset = 0;
    int line = 1;
    int col = 1;
};

struct UiLiteral {
    std::size_t open = 0;
    std::size_t close = 0;
    std::size_t name_index = 0;
    std::string name;
    int depth = 0;
};

struct UiField {
    std::size_t name_index = 0;
    std::size_t value_begin = 0;
    std::size_t value_end = 0;
    std::string name;
};

inline bool ui_ident_start(char ch) {
    const auto byte = static_cast<unsigned char>(ch);
    return std::isalpha(byte) || ch == '_';
}

inline bool ui_ident_char(char ch) {
    const auto byte = static_cast<unsigned char>(ch);
    return std::isalnum(byte) || ch == '_';
}

inline bool ui_identifier(const UiToken& token) {
    return !token.text.empty() && ui_ident_start(token.text.front());
}

inline bool ui_ends_with(std::string_view value, std::string_view suffix) {
    return value.size() >= suffix.size() &&
        value.substr(value.size() - suffix.size()) == suffix;
}

inline std::vector<UiToken> ui_tokenize(const SourceFileModel& model) {
    std::vector<UiToken> tokens;
    const auto& text = model.sanitized;
    int line = 1;
    std::size_t line_start = 0;
    for (std::size_t i = 0; i < text.size();) {
        const char ch = text[i];
        if (ch == '\n') {
            ++line;
            ++i;
            line_start = i;
            continue;
        }
        if (std::isspace(static_cast<unsigned char>(ch))) {
            ++i;
            continue;
        }
        const int col = static_cast<int>(i - line_start) + 1;
        if (ui_ident_start(ch)) {
            const auto begin = i;
            while (i < text.size() && ui_ident_char(text[i])) ++i;
            tokens.push_back(UiToken{text.substr(begin, i - begin), begin, line, col});
            continue;
        }
        if (std::isdigit(static_cast<unsigned char>(ch))) {
            const auto begin = i;
            while (i < text.size() &&
                   (ui_ident_char(text[i]) || text[i] == '.')) {
                ++i;
            }
            tokens.push_back(UiToken{text.substr(begin, i - begin), begin, line, col});
            continue;
        }
        static constexpr std::string_view multi[] = {
            "->", "..", "||", "&&", "=>", "::", "==", "!=", "<=", ">=",
        };
        bool matched = false;
        for (const auto candidate : multi) {
            if (text.compare(i, candidate.size(), candidate) != 0) continue;
            tokens.push_back(UiToken{std::string(candidate), i, line, col});
            i += candidate.size();
            matched = true;
            break;
        }
        if (matched) continue;
        tokens.push_back(UiToken{std::string(1, ch), i, line, col});
        ++i;
    }
    return tokens;
}

inline std::size_t ui_match_delimiter(const std::vector<UiToken>& tokens,
                                      std::size_t open) {
    int depth = 0;
    for (std::size_t i = open; i < tokens.size(); ++i) {
        const auto& text = tokens[i].text;
        if (text == "{" || text == "[" || text == "(") {
            ++depth;
        } else if (text == "}" || text == "]" || text == ")") {
            if (depth > 0) --depth;
            if (depth == 0) return i;
        }
    }
    return tokens.size();
}

inline std::size_t ui_match_delimiter_backward(const std::vector<UiToken>& tokens,
                                               std::size_t close) {
    int depth = 0;
    for (std::size_t i = close + 1; i > 0; --i) {
        const auto& text = tokens[i - 1].text;
        if (text == "}" || text == "]" || text == ")") {
            ++depth;
        } else if (text == "{" || text == "[" || text == "(") {
            --depth;
            if (depth == 0) return i - 1;
        }
    }
    return tokens.size();
}

inline bool ui_is_props_literal(const std::vector<UiToken>& tokens,
                                std::size_t open) {
    if (open >= tokens.size() || tokens[open].text != "{") return false;
    if (open == 0) return false;
    std::size_t name = open - 1;
    if (tokens[name].text == "]") {
        int depth = 0;
        while (true) {
            if (tokens[name].text == "]") {
                ++depth;
            } else if (tokens[name].text == "[") {
                --depth;
                if (depth == 0) break;
            }
            if (name == 0) return false;
            --name;
        }
        if (name == 0) return false;
        --name;
    }
    if (!ui_identifier(tokens[name])) return false;
    if (!ui_ends_with(tokens[name].text, "Props")) return false;
    if (name == 0) return false;
    const auto& previous = tokens[name - 1].text;
    return previous == "(" || previous == "[" || previous == "," ||
        previous == "=" || previous == ":" || previous == "{" ||
        previous == "return" || previous == "=>";
}

inline std::vector<UiLiteral> ui_props_literals(const std::vector<UiToken>& tokens,
                                                std::size_t begin,
                                                std::size_t end) {
    std::vector<UiLiteral> literals;
    for (std::size_t i = begin; i < end && i < tokens.size(); ++i) {
        if (!ui_is_props_literal(tokens, i)) continue;
        const auto close = ui_match_delimiter(tokens, i);
        if (close >= tokens.size() || close > end) continue;
        std::size_t name_index = i - 1;
        if (tokens[name_index].text == "]") {
            const auto bracket = ui_match_delimiter_backward(tokens, name_index);
            if (bracket >= tokens.size() || bracket == 0) continue;
            name_index = bracket - 1;
        }
        if (name_index == 0) continue;
        UiLiteral literal;
        literal.open = i;
        literal.close = close;
        literal.name_index = name_index;
        literal.name = tokens[literal.name_index].text;
        literals.push_back(std::move(literal));
    }
    std::vector<UiLiteral> stack;
    for (auto& literal : literals) {
        while (!stack.empty() && stack.back().close < literal.open) stack.pop_back();
        literal.depth = static_cast<int>(stack.size()) + 1;
        stack.push_back(literal);
    }
    return literals;
}

inline void ui_collect_fields(const std::vector<UiToken>& tokens,
                              const UiLiteral& literal,
                              std::vector<UiField>& fields) {
    const auto add = [&](std::size_t start, std::size_t end) {
        if (start > end || start >= tokens.size()) return;
        while (start <= end &&
               (tokens[start].text == "pub" || tokens[start].text == "mut" ||
                tokens[start].text == "own")) {
            ++start;
        }
        if (start > end || start >= tokens.size()) return;
        if (tokens[start].text == "..") return;
        if (!ui_identifier(tokens[start])) return;
        UiField field;
        field.name_index = start;
        field.name = tokens[start].text;
        if (start + 1 <= end && tokens[start + 1].text == ":") {
            field.value_begin = start + 2;
            field.value_end = end;
        } else {
            field.value_begin = start;
            field.value_end = start;
        }
        fields.push_back(std::move(field));
    };
    int depth = 0;
    std::size_t segment = literal.open + 1;
    for (std::size_t i = literal.open + 1; i < literal.close; ++i) {
        const auto& text = tokens[i].text;
        if (depth == 0 && text == ",") {
            add(segment, i - 1);
            segment = i + 1;
            continue;
        }
        if (text == "{" || text == "[" || text == "(") {
            ++depth;
        } else if (text == "}" || text == "]" || text == ")") {
            if (depth > 0) --depth;
        }
    }
    add(segment, literal.close - 1);
}

inline bool ui_field_named(const std::vector<UiField>& fields,
                           std::string_view name) {
    return std::ranges::any_of(fields, [&](const UiField& field) {
        return field.name == name;
    });
}

inline std::optional<std::size_t> ui_find_top_level(
    const std::vector<UiToken>& tokens, std::size_t begin, std::size_t end,
    std::string_view text) {
    if (begin > end || end >= tokens.size()) return std::nullopt;
    int depth = 0;
    for (std::size_t i = begin; i <= end; ++i) {
        if (depth == 0 && tokens[i].text == text) return i;
        const auto& token = tokens[i].text;
        if (token == "{" || token == "[" || token == "(") {
            ++depth;
        } else if (token == "}" || token == "]" || token == ")") {
            if (depth > 0) --depth;
        }
    }
    return std::nullopt;
}

inline std::optional<std::size_t> ui_find_any(
    const std::vector<UiToken>& tokens, std::size_t begin, std::size_t end,
    std::string_view text) {
    if (begin > end || end >= tokens.size()) return std::nullopt;
    for (std::size_t i = begin; i <= end; ++i) {
        if (tokens[i].text == text) return i;
    }
    return std::nullopt;
}

inline Stage1Lint make_ui_lint(const SourceFileModel& model,
                               std::string rule,
                               std::string code,
                               std::string message,
                               const UiToken& token,
                               std::size_t length) {
    Stage1Lint lint;
    lint.rule = std::move(rule);
    lint.code = std::move(code);
    lint.severity = "warning";
    lint.message = std::move(message);
    lint.file = model.path;
    lint.offset = static_cast<int64_t>(token.offset);
    lint.length = static_cast<int64_t>(std::max<std::size_t>(1, length));
    lint.line = token.line;
    lint.col = token.col;
    lint.end_line = token.line;
    lint.end_col = token.col + static_cast<int>(lint.length);
    return lint;
}

inline bool ui_keyed_list_literal(std::string_view name) {
    return name == "EachProps" || name == "VirtualListProps";
}

inline const UiLiteral* ui_innermost_literal(const std::vector<UiLiteral>& literals,
                                             std::size_t token) {
    const UiLiteral* best = nullptr;
    for (const auto& literal : literals) {
        if (token <= literal.open || token >= literal.close) continue;
        if (!best || literal.close - literal.open < best->close - best->open) {
            best = &literal;
        }
    }
    return best;
}

inline void ui_check_handler_fields(const SourceFileModel& model,
                                    const std::vector<UiToken>& tokens,
                                    const UiLiteral& literal,
                                    std::vector<Stage1Lint>& lints) {
    std::vector<UiField> fields;
    ui_collect_fields(tokens, literal, fields);
    for (const auto& field : fields) {
        if (!field.name.starts_with("on_")) continue;
        const auto arrow = ui_find_top_level(tokens, field.value_begin,
                                             field.value_end, "->");
        if (!arrow || *arrow + 1 > field.value_end) continue;
        const auto& result = tokens[*arrow + 1].text;
        if (result == "void") continue;
        lints.push_back(make_ui_lint(
            model, "ui-non-void-handler", "W1222",
            "`" + field.name + "` returns `" + result +
                "`; event handlers must return `void`. Move blocking guards into a "
                "reactive `Rx[bool]` property such as `can_pop`.",
            tokens[field.name_index], field.name.size()));
    }
}

inline void ui_lints_for(const SourceFileModel& model,
                         const Stage1Snapshot* snapshot,
                         std::vector<Stage1Lint>& lints) {
    bool has_view = false;
    bool has_props_struct = false;
    for (const auto& symbol : model.symbols) {
        if (symbol.kind == "fn" && model.symbol_has_annotation(symbol, "view")) {
            has_view = true;
        } else if (symbol.kind == "struct" && ui_ends_with(symbol.name, "Props")) {
            has_props_struct = true;
        }
    }
    if (!has_view && !has_props_struct) return;

    const auto tokens = ui_tokenize(model);
    if (tokens.empty()) return;
    const auto index_of = [&](std::size_t offset) {
        return static_cast<std::size_t>(
            std::lower_bound(tokens.begin(), tokens.end(), offset,
                             [](const UiToken& token, std::size_t value) {
                                 return token.offset < value;
                             }) - tokens.begin());
    };

    // Handler contracts apply to the struct declaration itself as well as to
    // call-site literals, so inspect `*Props` declarations before bailing out
    // for files that only declare the contract.
    for (const auto& symbol : model.symbols) {
        if (symbol.kind != "struct" || !ui_ends_with(symbol.name, "Props")) continue;
        const auto begin = index_of(symbol.start_offset);
        const auto end = index_of(symbol.end_offset);
        for (std::size_t i = begin; i < end && i < tokens.size(); ++i) {
            if (tokens[i].text != "{") continue;
            const auto close = ui_match_delimiter(tokens, i);
            if (close >= tokens.size() || close > end) continue;
            UiLiteral declaration;
            declaration.open = i;
            declaration.close = close;
            declaration.name = symbol.name;
            ui_check_handler_fields(model, tokens, declaration, lints);
            break;
        }
    }
    if (!has_view) return;

    std::set<std::string> suspending;
    if (snapshot) {
        for (const auto& effect : snapshot->inferred_effects) {
            if (!effect.may_suspend) continue;
            auto name = effect.function;
            const auto separator = name.find_last_of(".:");
            if (separator != std::string::npos) name = name.substr(separator + 1);
            suspending.insert(std::move(name));
        }
        for (const auto& declared : snapshot->symbols) {
            if (std::ranges::find(declared.effects, "may_suspend") == declared.effects.end()) {
                continue;
            }
            suspending.insert(declared.name);
        }
    }
    for (const auto& symbol : model.symbols) {
        if (symbol.kind == "fn" && model.symbol_has_annotation(symbol, "may_suspend")) {
            suspending.insert(symbol.name);
        }
    }

    for (const auto& symbol : model.symbols) {
        if (symbol.kind != "fn" || !model.symbol_has_annotation(symbol, "view")) continue;
        const auto begin = index_of(symbol.start_offset);
        const auto end = index_of(symbol.end_offset);
        if (begin >= end) continue;
        const auto literals = ui_props_literals(tokens, begin, end);

        for (const auto& literal : literals) {
            if (literal.depth > 4) {
                lints.push_back(make_ui_lint(
                    model, "ui-max-nesting-depth", "W1220",
                    "View nesting depth " + std::to_string(literal.depth) +
                        " exceeds 4; extract a named private `@view` helper function.",
                    tokens[literal.name_index], literal.name.size()));
            }
            std::vector<UiField> fields;
            ui_collect_fields(tokens, literal, fields);
            if (ui_keyed_list_literal(literal.name) &&
                !ui_field_named(fields, "key")) {
                lints.push_back(make_ui_lint(
                    model, "ui-missing-list-key", "W1223",
                    "`" + literal.name + "` requires a stable `key:` field so "
                        "dynamic lists rebuild by identity.",
                    tokens[literal.name_index], literal.name.size()));
            }
            for (const auto& field : fields) {
                if (field.name == "children" && field.value_begin <= field.value_end) {
                    for (const std::string_view loop : {"for", "while"}) {
                        const auto found = ui_find_any(tokens, field.value_begin,
                                                      field.value_end, loop);
                        if (!found || ui_keyed_list_literal(literal.name)) continue;
                        lints.push_back(make_ui_lint(
                            model, "ui-missing-list-key", "W1223",
                            "Loop-built `children` has no stable key; use `Each` or "
                            "`VirtualList` with a `key:` field.",
                            tokens[*found], loop.size()));
                        break;
                    }
                }
                if (field.value_begin > field.value_end) continue;
                if (!field.name.starts_with("on_")) {
                    for (const std::string_view compute : {"match", "for", "while"}) {
                        const auto found = ui_find_top_level(
                            tokens, field.value_begin, field.value_end, compute);
                        if (!found) continue;
                        lints.push_back(make_ui_lint(
                            model, "ui-inline-complex-compute", "W1221",
                            "Inline `" + std::string(compute) +
                                "` in a Props field; hoist it to "
                                "`let xxx = memo(|| ...)` at the top of the `@view` function.",
                            tokens[*found], compute.size()));
                        break;
                    }
                }
            }
            ui_check_handler_fields(model, tokens, literal, lints);
        }

        for (std::size_t i = begin; i < end && i < tokens.size(); ++i) {
            if (tokens[i].text != "." || i + 2 >= end) continue;
            if (tokens[i + 1].text != "map" || tokens[i + 2].text != "(") continue;
            const auto* literal = ui_innermost_literal(literals, i);
            bool keyed = false;
            if (literal && ui_keyed_list_literal(literal->name)) {
                std::vector<UiField> fields;
                ui_collect_fields(tokens, *literal, fields);
                keyed = ui_field_named(fields, "key");
            }
            if (keyed) continue;
            lints.push_back(make_ui_lint(
                model, "ui-missing-list-key", "W1223",
                "Dynamic `.map(...)` inside `@view` has no stable identity; use "
                "`Each` or `VirtualList` with a `key:` field.",
                tokens[i], 4));
        }

        std::set<std::size_t> suspending_reported;
        for (std::size_t i = begin; i < end && i < tokens.size(); ++i) {
            const auto& token = tokens[i];
            const auto next_is_call = i + 1 < end && tokens[i + 1].text == "(";
            const bool known = next_is_call &&
                (suspending.contains(token.text) || token.text == "sleep");
            const bool io_call = i + 1 < end && tokens[i + 1].text == "." &&
                (token.text == "http" || token.text == "fs" || token.text == "sql");
            const bool await = token.text == "await";
            const bool annotated = token.text == "@" && i + 1 < end &&
                tokens[i + 1].text == "may_suspend";
            if (!known && !io_call && !await && !annotated) continue;
            if (!suspending_reported.insert(token.offset).second) continue;
            lints.push_back(make_ui_lint(
                model, "ui-suspending-view", "W1224",
                "`@view` functions must not suspend or block; move `" + token.text +
                    "` into a non-view task and update the view through a signal.",
                token, token.text.size()));
        }
    }
}

inline const Stage1Symbol* resolved_function(const Stage1Snapshot& snapshot,
                                             const SourceFileModel& model,
                                             const SourceSymbol& symbol) {
    for (const auto& declaration : snapshot.symbols) {
        if (declaration.kind == "fn" && declaration.name == symbol.name &&
            declaration.line == symbol.start_line &&
            resolve_reported_path(model.path, declaration.file) == model.path) return &declaration;
    }
    return nullptr;
}

inline bool has_effect(const Stage1Symbol& declaration, std::string_view effect) {
    return std::ranges::find(declaration.effects, effect) != declaration.effects.end();
}

inline void semantic_body_lints(const SourceFileModel& model, const Stage1Snapshot& snapshot,
                                bool ai_hints, std::vector<Stage1Lint>& lints) {
    for (const auto& source : model.symbols) {
        const auto* declaration = resolved_function(snapshot, model, source);
        if (!declaration) continue;
        const auto& name = declaration->qualified_name;
        const bool no_alloc = has_effect(*declaration, "no_alloc");
        const bool pure = has_effect(*declaration, "pure");
        const bool no_suspend = has_effect(*declaration, "no_suspend");
        const auto emit = [&](std::string_view rule, std::string_view code,
                              std::string message, int line) {
            lints.push_back(make_source_lint(model, std::string(rule), std::string(code), std::move(message),
                line > 0 ? line : declaration->line, 1));
        };
        if (!snapshot.has_body_facts) {
            // An effect error may prevent the compiler from producing a KIR
            // body. Attribute the compiler's diagnostic to the relevant lint.
            for (const auto& diagnostic : snapshot.diagnostics) {
                if (resolve_reported_path(model.path, diagnostic.file) != model.path ||
                    diagnostic.line < declaration->line || diagnostic.line > declaration->end_line) continue;
                if (no_alloc && diagnostic.code == "E0219")
                    emit("W_ALLOC_IN_NO_ALLOC", "W1208", diagnostic.message, diagnostic.line);
                if (no_suspend && diagnostic.code == "E0220")
                    emit("W_SUSPEND_IN_NO_SUSPEND", "W1209", diagnostic.message, diagnostic.line);
            }
            continue;
        }
        bool found = false;
        bool may_allocate = false;
        bool may_suspend = false;
        bool impure = false;
        for (const auto& effect : snapshot.inferred_effects) {
            if (effect.function != name) continue;
            found = true;
            may_allocate |= effect.may_allocate;
            may_suspend |= effect.may_suspend;
            impure |= effect.has_side_effects;
            for (const auto& site : effect.allocations) {
                if (site.in_loop && !site.managed) {
                    emit("W_TAIL_ALLOC_IN_LOOP", "W1201",
                        "allocation inside a loop can destabilize tail latency; hoist the "
                        "buffer/arena outside the loop or bind `with (mem: arena)`", site.line);
                }
                if (no_alloc) {
                    emit("W_ALLOC_IN_NO_ALLOC", "W1208",
                        "`@no_alloc` function allocates with `" + site.kind + "`", site.line);
                }
            }
        }
        if (found && no_suspend && may_suspend)
            emit("W_SUSPEND_IN_NO_SUSPEND", "W1209",
                "`@no_suspend` body reaches a potentially suspending operation", declaration->line);
        if (!ai_hints || !found || declaration->name == "main") continue;
        const bool leaf = std::ranges::none_of(snapshot.call_graph, [&](const Stage1Call& call) {
            return call.caller == name;
        });
        const bool context = std::ranges::any_of(snapshot.context_uses, [&](const Stage1ContextUse& use) {
            return use.function == name;
        });
        if (leaf && !context && !impure && !source.has_mut_params && !pure)
            emit("W_MISSING_PURE_CANDIDATE", "W1203",
                "leaf function is a `@pure` candidate; adding `@pure` unlocks comptime folding "
                "and common-subexpression elimination", declaration->line);
        if (leaf && !context && !may_allocate && !impure && !no_alloc)
            emit("W_MISSING_NO_ALLOC_CANDIDATE", "W1204",
                "leaf function is a `@no_alloc` candidate; adding `@no_alloc` locks the "
                "deterministic zero-allocation hot path", declaration->line);
    }
}

inline std::vector<Stage1Lint> progressive_lints_for(const SourceFileModel& model,
                                                     bool ai_hints,
                                                     const Stage1Snapshot* snapshot = nullptr) {
    std::vector<Stage1Lint> lints;
    const bool semantic = snapshot && (snapshot->schema_version >= 2 || !snapshot->body_json_fields.empty());
    if (semantic) semantic_body_lints(model, *snapshot, ai_hints, lints);

    for (const auto& annotation : model.allows) {
        if (annotation.has_reason) continue;
        const auto symbol = annotation.symbol_index >= 0 &&
                static_cast<std::size_t>(annotation.symbol_index) < model.symbols.size()
            ? model.symbols[static_cast<std::size_t>(annotation.symbol_index)].name
            : model.symbol_name(annotation.target_line);
        (void)symbol;
        lints.push_back(make_source_lint(
            model, "W_ALLOW_MISSING_REASON", "W1205",
            "`@allow(" + annotation.rule +
                ")` is missing a mandatory `reason: \"...\"`; it will not suppress the finding",
            annotation.line, annotation.col));
    }

    for (const auto& symbol : model.symbols) {
        if (symbol.kind != "fn" || symbol.is_extern ||
            symbol.body_last_token <= symbol.body_first_token) {
            continue;
        }

        if (!semantic) for (const auto& [open, close] : source_loops(model, symbol)) {
            if (source_uses_memory_manager(model, symbol)) continue;
            const auto allocation = loop_allocation_line(model, open, close);
            if (!allocation) continue;
            lints.push_back(make_source_lint(
                model, "W_TAIL_ALLOC_IN_LOOP", "W1201",
                "allocation inside a loop can destabilize tail latency; hoist the "
                "buffer/arena outside the loop or bind `with (mem: arena)`",
                *allocation, 1));
        }

        for (const auto& parameter : source_parameters(model, symbol)) {
            if (parameter.is_mut || parameter.is_move || parameter.is_ref) continue;
            std::uint64_t size = 0;
            if (!is_large_value_type(model, parameter.type, &size)) continue;
            const auto type = base_type_name(parameter.type);
            lints.push_back(make_source_lint(
                model, "W_LARGE_VALUE_COPY", "W1207",
                "parameter `" + parameter.name + ": " + type + "` copies " +
                    std::to_string(size) +
                    " bytes by value; take `ref " + type + "`, `mut " + type +
                    "`, or `move " + type + "`",
                parameter.line, 1));
        }

        if (!source_loops(model, symbol).empty()) {
            std::uint64_t size = 0;
            const auto return_type = source_return_type(model, symbol);
            if (is_large_value_type(model, return_type, &size)) {
                const auto type = base_type_name(return_type);
                lints.push_back(make_source_lint(
                    model, "W_LARGE_VALUE_COPY", "W1207",
                    "function returns `" + type + "` (" + std::to_string(size) +
                        " bytes) from a loop and may copy it repeatedly; return `ref " +
                        type + "` or move the value once",
                    symbol.start_line, 1));
            }
        }

        if (!semantic && model.symbol_has_annotation(symbol, "no_alloc")) {
            const auto begin = std::min(symbol.body_first_token + 1, model.tokens.size());
            const auto end = std::min(symbol.body_last_token, model.tokens.size());
            for (std::size_t i = begin; i < end; ++i) {
                const auto& token = model.tokens[i];
                std::string kind;
                if (token.text == "new") {
                    if (i > begin && model.tokens[i - 1].text == ".") continue;
                    kind = "new";
                } else if (token.text == "++") {
                    kind = "string concat (++)";
                } else if (const auto allocation =
                               collection_allocation_at(model, i, end)) {
                    kind = *allocation;
                }
                if (kind.empty()) continue;
                lints.push_back(make_source_lint(
                    model, "W_ALLOC_IN_NO_ALLOC", "W1208",
                    "`@no_alloc` function allocates with `" + kind +
                        "`; this can spike tail latency and break the deterministic path",
                    token.line, 1));
            }
        }

        const bool annotated_no_suspend = model.symbol_has_annotation(symbol, "no_suspend");
        const auto body_text = compact_text(model.sanitized_body(symbol));
        const bool holds_lock_guard = body_text.find("Mutex") != std::string::npos ||
            body_text.find("RwLock") != std::string::npos ||
            body_text.find(".lock(") != std::string::npos;
        if (!semantic && (annotated_no_suspend || holds_lock_guard)) {
            static const std::set<std::string> suspendable{
                "recv", "send", "sleep", "select", "accept", "connect",
                "query", "exec",
            };
            const auto begin = std::min(symbol.body_first_token + 1, model.tokens.size());
            const auto end = std::min(symbol.body_last_token, model.tokens.size());
            for (std::size_t i = begin; i < end; ++i) {
                const auto& token = model.tokens[i];
                if (token.kind != SourceToken::Kind::Identifier ||
                    !suspendable.contains(token.text)) {
                    continue;
                }
                const bool call = i + 1 < end && model.tokens[i + 1].text == "(";
                const bool method_call = i >= 2 && model.tokens[i - 1].text == "." &&
                    i + 1 < end && model.tokens[i + 1].text == "(";
                if (!call && !method_call) continue;
                const auto location = annotated_no_suspend
                    ? "`@no_suspend` function"
                    : "critical section holding a `Mutex`/`RwLock` guard";
                lints.push_back(make_source_lint(
                    model, "W_SUSPEND_IN_NO_SUSPEND", "W1209",
                    std::string(location) + " calls suspendable `" + token.text +
                        "`; blocking here can stall the tail of the run queue",
                    token.line, 1));
            }
        }

        if (!ai_hints) continue;

        const bool allocation = body_has_token(model, symbol, "new") ||
            body_has_token(model, symbol, "with_capacity");
        if (symbol.is_pub && handler_like_function(model, symbol) && allocation &&
            !has_explicit_budget(model, symbol)) {
            lints.push_back(make_source_lint(
                model, "W_UNBOUNDED_ALLOC_BOUNDARY", "W1202",
                "public handler allocates without an explicit payload/item budget; "
                "bound the input before allocating",
                symbol.start_line, 1));
        }

        if (semantic) continue;
        const bool annotated_pure = model.symbol_has_annotation(symbol, "pure");
        const bool annotated_no_alloc = model.symbol_has_annotation(symbol, "no_alloc");
        const bool leaf = !function_has_call(model, symbol) &&
            !body_has_io_call(model, symbol) &&
            !body_has_token(model, symbol, "unsafe") &&
            !body_has_token(model, symbol, "context") &&
            !symbol.has_mut_params;
        if (leaf && symbol.name != "main" && !annotated_pure) {
            lints.push_back(make_source_lint(
                model, "W_MISSING_PURE_CANDIDATE", "W1203",
                "leaf function is a `@pure` candidate; adding `@pure` unlocks comptime "
                "folding and common-subexpression elimination",
                symbol.start_line, 1));
        }
        if (leaf && symbol.name != "main" && !annotated_no_alloc &&
            !has_any_allocation(model, symbol)) {
            lints.push_back(make_source_lint(
                model, "W_MISSING_NO_ALLOC_CANDIDATE", "W1204",
                "leaf function is a `@no_alloc` candidate; adding `@no_alloc` locks the "
                "deterministic zero-allocation hot path",
                symbol.start_line, 1));
        }
    }
    ui_lints_for(model, snapshot, lints);
    return lints;
}

struct FixEdit {
    std::string file;
    int64_t start = 0;
    int64_t end = 0;
    std::string replacement;
    std::string title;
    std::string rule;
};

inline std::vector<FixEdit> select_non_overlapping(std::vector<FixEdit> edits) {
    std::ranges::sort(edits, [](const FixEdit& left, const FixEdit& right) {
        if (left.start != right.start) return left.start < right.start;
        if (left.end != right.end) return left.end > right.end;
        if (left.replacement != right.replacement) return left.replacement < right.replacement;
        return left.title < right.title;
    });
    std::vector<FixEdit> selected;
    int64_t last_end = -1;
    for (auto& edit : edits) {
        if (edit.end < edit.start) continue;
        if (edit.start < last_end) continue;
        if (edit.start == edit.end && edit.replacement.empty()) continue;
        last_end = std::max(last_end, edit.end);
        selected.push_back(std::move(edit));
    }
    return selected;
}

inline std::string apply_edits(std::string content, const std::vector<FixEdit>& edits) {
    for (auto it = edits.rbegin(); it != edits.rend(); ++it) {
        const auto start = static_cast<size_t>(it->start);
        const auto length = static_cast<size_t>(it->end - it->start);
        content.replace(start, length, it->replacement);
    }
    return content;
}

inline std::string format_timestamp() {
    const auto now = std::chrono::system_clock::now();
    const std::time_t value = std::chrono::system_clock::to_time_t(now);
    std::tm local{};
#if defined(_WIN32)
    localtime_s(&local, &value);
#else
    localtime_r(&value, &local);
#endif
    char buffer[32];
    if (std::strftime(buffer, sizeof(buffer), "%Y-%m-%d %H:%M:%S", &local) == 0) return "unknown";
    return buffer;
}

inline std::string diagnostic_json(const Stage1Diagnostic& diagnostic, const std::string& file) {
    std::ostringstream out;
    out << "{\"code\":" << json_string(diagnostic.code)
        << ",\"severity\":" << json_string(diagnostic.severity)
        << ",\"message\":" << json_string(diagnostic.message)
        << ",\"hint\":" << json_string(diagnostic.hint)
        << ",\"file\":" << json_string(file)
        << ",\"offset\":" << diagnostic.offset
        << ",\"length\":" << diagnostic.length
        << ",\"line\":" << diagnostic.line
        << ",\"col\":" << diagnostic.col
        << ",\"end_line\":" << diagnostic.end_line
        << ",\"end_col\":" << diagnostic.end_col << '}';
    return out.str();
}

struct LintFindingInfo {
    std::string finding_id;
    std::string symbol;
    std::string category = "correctness";
    std::string ack_status = "unacked";
    std::string ack_reason;
    std::string ai_hint;
    std::string suggested_annotation;
    std::string ack_command;
    std::vector<std::string> ack_argv;
    bool stale = false;
    bool hard_error = false;
};

inline void set_ack_command(LintFindingInfo& info, const std::string& file) {
    info.ack_argv = {"keelc", "lint", display_path(file), "--ack", info.finding_id,
                     "--reason", "<why this is safe>"};
    info.ack_command = shell_join(info.ack_argv);
}

inline std::string lint_json(const Stage1Lint& lint,
                             const std::string& file,
                             const LintFindingInfo* info = nullptr) {
    std::ostringstream out;
    out << "{\"rule\":" << json_string(lint.rule)
        << ",\"code\":" << json_string(lint.code)
        << ",\"severity\":" << json_string(lint.severity)
        << ",\"message\":" << json_string(lint.message)
        << ",\"file\":" << json_string(file)
        << ",\"offset\":" << lint.offset
        << ",\"length\":" << lint.length
        << ",\"line\":" << lint.line
        << ",\"col\":" << lint.col
        << ",\"end_line\":" << lint.end_line
        << ",\"end_col\":" << lint.end_col
        << ",\"fixable\":" << (fixable_lint(lint) ? "true" : "false")
        << ",\"fix_title\":" << json_string(lint.fix_title)
        << ",\"fix_start\":" << lint.fix_start
        << ",\"fix_end\":" << lint.fix_end
        << ",\"fix_replacement\":" << json_string(lint.fix_replacement);
    if (info) {
        out << ",\"finding_id\":" << json_string(info->finding_id)
            << ",\"symbol\":" << json_string(info->symbol)
            << ",\"category\":" << json_string(info->category)
            << ",\"ack_status\":" << json_string(info->ack_status)
            << ",\"ack_reason\":" << json_string(info->ack_reason)
            << ",\"ai_hint\":" << json_string(info->ai_hint)
            << ",\"suggested_annotation\":" << json_string(info->suggested_annotation)
            << ",\"ack_command\":" << json_string(info->ack_command);
        out << ",\"ack_argv\":[";
        for (std::size_t i = 0; i < info->ack_argv.size(); ++i) {
            if (i != 0) out << ',';
            out << json_string(info->ack_argv[i]);
        }
        out << ']';
    }
    out << '}';
    return out.str();
}

struct LintTargetReport {
    std::string target;
    bool analyzed = false;
    std::vector<Stage1Diagnostic> diagnostics;
    std::vector<Stage1Lint> lints;
};

struct LintWarning {
    std::string target;
    Stage1Lint lint;
    LintFindingInfo info;
};

struct LintRunReport {
    std::vector<LintTargetReport> targets;
    std::vector<std::pair<std::string, Stage1Diagnostic>> errors;
    std::vector<LintWarning> warnings;
    std::set<std::string> analyzed_files;
    std::size_t acked_count = 0;
    std::size_t stale_baseline_count = 0;
    std::string baseline_path;
};

inline std::string source_relative_path(const std::string& file,
                                        const std::string& project_root) {
    if (!project_root.empty()) {
        std::error_code error;
        const auto relative = fs::relative(canonical_string(file),
                                           fs::path(project_root), error);
        if (!error) {
            const auto text = relative.generic_string();
            if (text != ".." && !text.starts_with("../")) return text;
        }
    }
    return display_path(file);
}

inline bool path_within_project(const std::string& file, const std::string& project_root) {
    if (project_root.empty()) return false;
    const auto root = canonical_string(project_root);
    const auto path = canonical_string(file);
    if (path == root) return true;
    return path.size() > root.size() && path.compare(0, root.size(), root) == 0 &&
        (path[root.size()] == '/' || path[root.size()] == '\\');
}

inline LintFindingInfo make_finding_info(const SourceFileModel& model,
                                         const Stage1Lint& lint) {
    LintFindingInfo info;
    info.symbol = model.symbol_name(lint.line);
    const auto snippet = baseline_normalized_snippet(model.line_text(lint.line));
    info.finding_id = baseline_finding_id(model.relative_path, lint.rule,
                                          info.symbol, snippet);
    const auto meta = progressive_rule_meta(lint.rule);
    info.category = category_for_rule(lint.rule);
    info.ai_hint = meta.ai_hint;
    if (lint.rule == "W_LARGE_VALUE_COPY") {
        info.ai_hint += " Estimated copy size: " + lint.message;
    }
    info.suggested_annotation = meta.suggested_annotation;
    if (const auto* allow = find_valid_allow(model, lint.rule, lint.code, lint.line)) {
        info.ack_status = "acked_inline";
        info.ack_reason = allow->reason;
    }
    set_ack_command(info, lint.file);
    return info;
}

inline LintRunReport lint_targets(const std::vector<std::string>& targets,
                                  const std::string& compiler,
                                  const std::string& project_root = {},
                                  bool ai_hints = false,
                                  const Stage1Snapshot* prepared = nullptr) {
    LintRunReport report;
    std::set<std::string> error_keys;
    std::set<std::string> warning_keys;
    std::map<std::string, SourceFileModel> models;
    const auto model_for = [&](const std::string& path) -> const SourceFileModel* {
        const auto canonical = canonical_string(path);
        auto found = models.find(canonical);
        if (found == models.end()) {
            found = models.emplace(canonical,
                                   load_source_model(canonical,
                                                     source_relative_path(canonical,
                                                                          project_root))).first;
        }
        return &found->second;
    };
    for (const auto& target : targets) {
        LintTargetReport target_report;
        target_report.target = target;
        const auto canonical_target = canonical_string(target);
        const SourceFileModel* model = model_for(canonical_target);
        std::optional<Stage1Snapshot> analyzed;
        const Stage1Snapshot* snapshot = prepared;
        if (!snapshot) {
            analyzed = model
                ? analyze_snapshot_for_lint(target, compiler, blank_allow_annotations(model->content))
                : analyze_snapshot_for(target, compiler);
            if (analyzed) snapshot = &*analyzed;
        }
        if (!snapshot) {
            Stage1Diagnostic diagnostic;
            diagnostic.code = "E0000";
            diagnostic.severity = "error";
            diagnostic.message = stage1_analysis_error();
            diagnostic.file = canonical_target;
            diagnostic.line = 1;
            diagnostic.col = 1;
            diagnostic.end_line = 1;
            diagnostic.end_col = 1;
            target_report.diagnostics.push_back(diagnostic);
        } else {
            target_report.analyzed = true;
            report.analyzed_files.insert(
                source_relative_path(canonical_target, project_root));
            for (const auto& file : snapshot->files) {
                if (file.path.empty()) continue;
                const auto resolved = resolve_reported_path(target, file.path);
                if (resolved == canonical_target || path_within_project(resolved, project_root)) {
                    report.analyzed_files.insert(
                        source_relative_path(resolved, project_root));
                }
            }
            for (auto diagnostic : snapshot->diagnostics) {
                if (diagnostic.severity != "error") continue;
                diagnostic.file = resolve_reported_path(target, diagnostic.file);
                target_report.diagnostics.push_back(std::move(diagnostic));
            }
            for (auto lint : snapshot->lints) {
                auto resolved = resolve_reported_path(target, lint.file);
                if (resolved != canonical_target &&
                    !path_within_project(resolved, project_root)) continue;
                lint.file = std::move(resolved);
                target_report.lints.push_back(std::move(lint));
            }
            for (auto diagnostic : snapshot->diagnostics) {
                if (diagnostic.severity != "warning" || known_lint_rule(diagnostic.code)) continue;
                Stage1Lint lint;
                lint.rule = diagnostic.code;
                lint.code = diagnostic.code;
                lint.severity = "warning";
                lint.message = diagnostic.message;
                lint.file = resolve_reported_path(target, diagnostic.file);
                if (lint.file != canonical_target &&
                    !path_within_project(lint.file, project_root)) continue;
                lint.offset = diagnostic.offset;
                lint.length = diagnostic.length;
                lint.line = diagnostic.line;
                lint.col = diagnostic.col;
                lint.end_line = diagnostic.end_line;
                lint.end_col = diagnostic.end_col;
                target_report.lints.push_back(std::move(lint));
            }
            if (model) {
                auto progressive = progressive_lints_for(*model, ai_hints, &*snapshot);
                target_report.lints.insert(target_report.lints.end(),
                                           std::make_move_iterator(progressive.begin()),
                                           std::make_move_iterator(progressive.end()));
            }
        }
        for (const auto& diagnostic : target_report.diagnostics) {
            const auto key = diagnostic.file + ":" + std::to_string(diagnostic.offset) + ":" +
                std::to_string(diagnostic.length) + ":" + diagnostic.code + ":" + diagnostic.message;
            if (error_keys.insert(key).second)
                report.errors.emplace_back(target_report.target, diagnostic);
        }
        for (auto& lint : target_report.lints) {
            const auto key = lint.file + ":" + std::to_string(lint.offset) + ":" +
                std::to_string(lint.length) + ":" + lint.rule + ":" + lint.message;
            if (!warning_keys.insert(key).second) continue;
            LintFindingInfo info;
            if (const auto* lint_model = model_for(lint.file)) {
                info = make_finding_info(*lint_model, lint);
            } else {
                info.finding_id = baseline_finding_id(
                    source_relative_path(lint.file, project_root), lint.rule, {},
                    baseline_normalized_snippet(lint.message));
                info.category = category_for_rule(lint.rule);
                set_ack_command(info, lint.file);
            }
            report.warnings.push_back(LintWarning{target_report.target, std::move(lint),
                                                  std::move(info)});
        }
        report.targets.push_back(std::move(target_report));
    }
    std::ranges::sort(report.errors, [](const auto& left, const auto& right) {
        return std::tie(left.second.file, left.second.line, left.second.col, left.second.code) <
            std::tie(right.second.file, right.second.line, right.second.col, right.second.code);
    });
    std::ranges::sort(report.warnings, [](const auto& left, const auto& right) {
        return std::tie(left.lint.file, left.lint.line, left.lint.col, left.lint.rule) <
            std::tie(right.lint.file, right.lint.line, right.lint.col, right.lint.rule);
    });
    return report;
}

inline std::vector<FixEdit> collect_fixes(const LintRunReport& report,
                                          const std::set<std::string>& targets) {
    std::vector<FixEdit> edits;
    std::set<std::string> keys;
    for (const auto& warning : report.warnings) {
        const auto& lint = warning.lint;
        if (!fixable_lint(lint)) continue;
        if (!targets.contains(canonical_string(lint.file))) continue;
        const auto key = lint.file + ":" + std::to_string(lint.fix_start) + ":" +
            std::to_string(lint.fix_end) + ":" + lint.fix_replacement;
        if (!keys.insert(key).second) continue;
        edits.push_back(FixEdit{lint.file, lint.fix_start, lint.fix_end,
                                lint.fix_replacement, lint.fix_title, lint.rule});
    }
    return edits;
}

inline std::size_t apply_fixes(const LintRunReport& report,
                               const std::set<std::string>& targets,
                               const std::string& compiler) {
    std::map<std::string, std::vector<FixEdit>> by_file;
    for (auto& edit : collect_fixes(report, targets))
        by_file[canonical_string(edit.file)].push_back(std::move(edit));

    std::size_t applied = 0;
    for (auto& [file, edits] : by_file) {
        const auto original = read_text_file(file);
        const auto size = static_cast<int64_t>(original.size());
        edits.erase(std::remove_if(edits.begin(), edits.end(), [&](const FixEdit& edit) {
            return edit.start < 0 || edit.end < edit.start || edit.end > size;
        }), edits.end());
        auto selected = select_non_overlapping(std::move(edits));
        if (selected.empty()) continue;
        const auto candidate = apply_edits(original, selected);
        if (candidate == original) continue;
        if (!validate_candidate(file, candidate, compiler)) continue;
        if (!atomic_write_file(file, candidate)) continue;
        applied += selected.size();
    }
    return applied;
}

inline void apply_baseline_statuses(LintRunReport& report,
                                    const BaselineLedger& ledger) {
    report.acked_count = 0;
    for (auto& warning : report.warnings) {
        if (warning.info.stale) continue;
        if (warning.info.ack_status == "acked_baseline") {
            warning.info.ack_status = "unacked";
            warning.info.ack_reason.clear();
        }
        if (warning.info.ack_status == "unacked") {
            if (const auto* entry = ledger.find(warning.info.finding_id)) {
                warning.info.ack_status = "acked_baseline";
                warning.info.ack_reason = entry->reason;
            }
        }
        if (warning.info.ack_status == "acked_inline" ||
            warning.info.ack_status == "acked_baseline") {
            ++report.acked_count;
        }
    }
}

inline void append_stale_baseline(LintRunReport& report,
                                  const BaselineLedger& ledger,
                                  const std::set<std::string>& analyzed_files,
                                  bool emit_warnings) {
    report.warnings.erase(
        std::remove_if(report.warnings.begin(), report.warnings.end(),
                       [](const LintWarning& warning) { return warning.info.stale; }),
        report.warnings.end());

    std::set<std::string> current_ids;
    for (const auto& warning : report.warnings) {
        if (!warning.info.finding_id.empty()) current_ids.insert(warning.info.finding_id);
    }

    report.stale_baseline_count = 0;
    for (const auto& entry : ledger.entries) {
        if (!analyzed_files.contains(entry.file)) continue;
        if (current_ids.contains(entry.id)) continue;
        ++report.stale_baseline_count;
        if (!emit_warnings) continue;
        Stage1Lint lint;
        lint.rule = "W_STALE_BASELINE_ENTRY";
        lint.code = "W1206";
        lint.severity = "warning";
        lint.message = "baseline entry for `" + entry.rule +
            "` in `" + entry.file + "` no longer matches a current finding";
        lint.file = entry.file;
        lint.line = 1;
        lint.col = 1;
        lint.end_line = 1;
        lint.end_col = 1;

        LintFindingInfo info;
        info.finding_id = entry.id;
        info.symbol = entry.symbol;
        info.category = "baseline";
        info.ack_status = "acked_baseline";
        info.ack_reason = entry.reason;
        info.ai_hint = progressive_rule_meta(lint.rule).ai_hint;
        info.suggested_annotation = progressive_rule_meta(lint.rule).suggested_annotation;
        info.ack_argv = {"keelc", "lint", "--update-baseline"};
        info.ack_command = shell_join(info.ack_argv);
        info.stale = true;
        report.warnings.push_back(LintWarning{entry.file, std::move(lint), std::move(info)});
    }
    std::ranges::sort(report.warnings, [](const auto& left, const auto& right) {
        return std::tie(left.lint.file, left.lint.line, left.lint.col, left.lint.rule) <
            std::tie(right.lint.file, right.lint.line, right.lint.col, right.lint.rule);
    });
}

inline std::vector<const LintWarning*> visible_warnings(const LintRunReport& report,
                                                        bool show_acked,
                                                        bool ai_hints) {
    std::vector<const LintWarning*> visible;
    for (const auto& warning : report.warnings) {
        if (warning.info.stale) {
            if (show_acked || ai_hints) visible.push_back(&warning);
        } else if (show_acked || warning.info.ack_status == "unacked") {
            visible.push_back(&warning);
        }
    }
    return visible;
}

inline std::size_t unacked_warning_count(const LintRunReport& report) {
    return static_cast<std::size_t>(std::ranges::count_if(
        report.warnings, [](const LintWarning& warning) {
            return !warning.info.stale && warning.info.ack_status == "unacked";
        }));
}

}  // namespace keel::driver::detail

namespace keel::driver {

inline int run_lint_cli(int argc, char** argv) {
    bool fix = false;
    bool json = false;
    bool deny_warnings = false;
    bool no_baseline = false;
    bool update_baseline = false;
    bool show_acked = false;
    bool ai_hints = false;
    bool ack_all = false;
    bool help = false;
    std::string baseline_option;
    std::string ack_id;
    std::string reason;
    bool reason_set = false;
    std::vector<std::string> inputs;
    for (int i = 2; i < argc; ++i) {
        const std::string_view argument = argv[i] ? argv[i] : "";
        if (argument == "--fix") {
            fix = true;
        } else if (argument == "--format=json" || argument == "--json") {
            json = true;
        } else if (argument == "--format" && i + 1 < argc) {
            const std::string_view value = argv[++i] ? argv[i] : "";
            if (value != "json") {
                std::cerr << "error: unsupported lint format `" << value << "`\n";
                return 2;
            }
            json = true;
        } else if (argument == "--deny-warnings") {
            deny_warnings = true;
        } else if (argument == "--no-baseline") {
            no_baseline = true;
        } else if (argument == "--update-baseline") {
            update_baseline = true;
        } else if (argument == "--show-acked") {
            show_acked = true;
        } else if (argument == "--ai-hints" || argument == "--strict-ai") {
            ai_hints = true;
        } else if (argument == "--ack-all") {
            ack_all = true;
        } else if (argument == "--baseline" && i + 1 < argc) {
            baseline_option = argv[++i] ? argv[i] : "";
        } else if (argument.starts_with("--baseline=")) {
            baseline_option = std::string(argument.substr(11));
        } else if (argument == "--ack" && i + 1 < argc) {
            ack_id = argv[++i] ? argv[i] : "";
        } else if (argument.starts_with("--ack=")) {
            ack_id = std::string(argument.substr(6));
        } else if (argument == "--reason" && i + 1 < argc) {
            reason = argv[++i] ? argv[i] : "";
            reason_set = true;
        } else if (argument.starts_with("--reason=")) {
            reason = std::string(argument.substr(9));
            reason_set = true;
        } else if (argument == "--help" || argument == "-h") {
            help = true;
        } else if (argument == "--") {
            for (++i; i < argc; ++i) inputs.emplace_back(argv[i] ? argv[i] : "");
        } else if (!argument.empty() && argument.front() == '-') {
            std::cerr << "error: unknown lint option `" << argument << "`\n";
            return 2;
        } else {
            inputs.emplace_back(argument);
        }
    }
    if (help) {
        std::cout
            << "Usage: keelc lint [file|dir|./...] [--fix] [--format=json|--json]\n"
            << "                    [--deny-warnings] [--ai-hints|--strict-ai]\n"
            << "                    [--baseline <path>|--no-baseline] [--show-acked]\n"
            << "                    [--ack <finding_id> --reason \"...\"]\n"
            << "                    [--ack-all --reason \"...\"] [--update-baseline [--reason \"...\"]]\n";
        return 0;
    }
    if ((!ack_id.empty() || ack_all) && (!reason_set || detail::trim_copy(reason).empty())) {
        std::cerr << "error: --ack/--ack-all require a nonblank --reason \"...\"\n";
        return 2;
    }
    if ((!ack_id.empty() || ack_all || update_baseline) && no_baseline) {
        std::cerr << "error: acknowledgement flags cannot be combined with --no-baseline\n";
        return 2;
    }
    if (!ack_id.empty() && ack_all) {
        std::cerr << "error: use either --ack <finding_id> or --ack-all, not both\n";
        return 2;
    }

    detail::TargetDiscovery discovery;
    std::string error;
    if (!detail::discover_targets(inputs, discovery, error)) {
        std::cerr << "error: " << error << '\n';
        return 2;
    }
    const std::set<std::string> targets(discovery.files.begin(), discovery.files.end());

    detail::fs::path baseline_path;
    if (!no_baseline) {
        if (!baseline_option.empty()) {
            baseline_path = detail::fs::path(baseline_option);
            if (baseline_path.is_relative())
                baseline_path = detail::fs::current_path() / baseline_path;
        } else {
            baseline_path = baseline_path_for_project(discovery.project_root, discovery.files);
        }
        baseline_path = baseline_path.lexically_normal();
    }
    BaselineLedger ledger;
    if (!no_baseline) {
        if (!read_baseline(baseline_path, ledger, error)) {
            std::cerr << "error: " << error << '\n';
            return 2;
        }
    }

    std::string compiler;
#if !KEEL_HOST_ONLY
    if (argc > 0 && (has_stage1_analyzer() || detail::is_keel_compiler(argv[0] ? argv[0] : "")))
        compiler = argv[0];
#endif

    std::size_t applied = 0;
    if (fix) {
        for (int pass = 0; pass < 2; ++pass) {
            const auto report = detail::lint_targets(discovery.files, compiler,
                                                     discovery.project_root, ai_hints);
            if (!report.errors.empty()) break;
            const auto count = detail::apply_fixes(report, targets, compiler);
            applied += count;
            if (count == 0) break;
        }
    }
    auto report = detail::lint_targets(discovery.files, compiler,
                                       discovery.project_root, ai_hints);
    report.baseline_path = no_baseline ? std::string{} : baseline_path.generic_string();
    detail::apply_baseline_statuses(report, ledger);

    bool wrote_baseline = false;
    if (!no_baseline && !ack_id.empty()) {
        const auto found = std::ranges::find_if(
            report.warnings, [&](const detail::LintWarning& warning) {
                return !warning.info.stale && warning.info.finding_id == ack_id;
            });
        if (found == report.warnings.end()) {
            std::cerr << "error: finding id `" << ack_id
                      << "` does not match a current warning; run `keelc lint --format=json` "
                         "to list finding_id values\n";
            return 2;
        }
        if (found->lint.severity == "error" || found->lint.code.starts_with("E")) {
            std::cerr << "error: hard errors cannot be acknowledged\n";
            return 2;
        }
        ledger.upsert(make_baseline_entry(
            found->info.finding_id, found->lint.rule,
            detail::source_relative_path(found->lint.file, discovery.project_root),
            found->info.symbol, reason));
        if (!write_baseline(baseline_path, ledger, error)) {
            std::cerr << "error: " << error << '\n';
            return 2;
        }
        wrote_baseline = true;
    } else if (!no_baseline && ack_all) {
        std::size_t added = 0;
        for (const auto& warning : report.warnings) {
            if (warning.info.stale || warning.info.ack_status != "unacked") continue;
            ledger.upsert(make_baseline_entry(
                warning.info.finding_id, warning.lint.rule,
                detail::source_relative_path(warning.lint.file, discovery.project_root),
                warning.info.symbol, reason));
            ++added;
        }
        if (added > 0 || ledger.file_exists) {
            if (!write_baseline(baseline_path, ledger, error)) {
                std::cerr << "error: " << error << '\n';
                return 2;
            }
            wrote_baseline = true;
        }
    }

    if (!no_baseline && update_baseline) {
        std::map<std::string, bool> valid_ids;
        for (const auto& warning : report.warnings) {
            if (!warning.info.stale) valid_ids[warning.info.finding_id] = true;
        }
        ledger.prune(valid_ids, report.analyzed_files);
        if (reason_set) {
            for (const auto& warning : report.warnings) {
                if (warning.info.stale || warning.info.ack_status != "unacked") continue;
                ledger.upsert(make_baseline_entry(
                    warning.info.finding_id, warning.lint.rule,
                    detail::source_relative_path(warning.lint.file, discovery.project_root),
                    warning.info.symbol, reason));
            }
        }
        if (!write_baseline(baseline_path, ledger, error)) {
            std::cerr << "error: " << error << '\n';
            return 2;
        }
        wrote_baseline = true;
    }

    if (wrote_baseline) {
        detail::apply_baseline_statuses(report, ledger);
    }
    detail::append_stale_baseline(report, ledger, report.analyzed_files,
                                  show_acked || ai_hints);

    const auto visible = detail::visible_warnings(report, show_acked, ai_hints);
    const auto unacked = detail::unacked_warning_count(report);
    const bool clean = report.errors.empty() && unacked == 0;

    if (json) {
        std::ostringstream out;
        out << "{\"schema_version\":1,\"command\":\"lint\",\"checked\":"
            << discovery.files.size()
            << ",\"error_count\":" << report.errors.size()
            << ",\"warning_count\":" << visible.size()
            << ",\"acked_count\":" << report.acked_count
            << ",\"stale_baseline_count\":" << report.stale_baseline_count
            << ",\"baseline_path\":" << detail::json_string(report.baseline_path)
            << ",\"applied_fixes\":" << applied
            << ",\"clean\":" << (clean ? "true" : "false")
            << ",\"targets\":[";
        bool first_target = true;
        for (const auto& target : discovery.files) {
            if (!first_target) out << ',';
            first_target = false;
            out << "{\"path\":" << detail::json_string(target) << '}';
        }
        out << "],\"errors\":[";
        for (std::size_t i = 0; i < report.errors.size(); ++i) {
            if (i != 0) out << ',';
            out << detail::diagnostic_json(report.errors[i].second, report.errors[i].second.file);
        }
        out << "],\"warnings\":[";
        for (std::size_t i = 0; i < visible.size(); ++i) {
            if (i != 0) out << ',';
            const auto& warning = *visible[i];
            out << detail::lint_json(warning.lint, warning.lint.file, &warning.info);
        }
        out << "]}";
        std::cout << out.str() << '\n';
    } else {
        for (const auto& [target, diagnostic] : report.errors) {
            (void)target;
            std::cout << detail::display_path(diagnostic.file) << ':' << diagnostic.line << ':'
                      << diagnostic.col << ": error[" << diagnostic.code << "]: "
                      << diagnostic.message << '\n';
        }
        for (const auto* warning : visible) {
            const auto& lint = warning->lint;
            std::cout << detail::display_path(lint.file) << ':' << lint.line << ':' << lint.col
                      << ": warning[" << lint.code << "] " << lint.rule << ": " << lint.message;
            if (warning->info.stale) {
                std::cout << " [acked: baseline] (stale)";
                if (!warning->info.ack_reason.empty())
                    std::cout << " reason: " << warning->info.ack_reason;
            } else if (warning->info.ack_status == "acked_inline") {
                std::cout << " [acked: inline] reason: " << warning->info.ack_reason;
            } else if (warning->info.ack_status == "acked_baseline") {
                std::cout << " [acked: baseline] reason: " << warning->info.ack_reason;
            }
            if (detail::fixable_lint(lint)) std::cout << " [fixable: " << lint.fix_title << ']';
            if (deny_warnings && warning->info.ack_status == "unacked" &&
                !warning->info.ack_command.empty()) {
                std::cout << " [ack: " << warning->info.ack_command << ']';
            }
            std::cout << '\n';
        }
        std::cout << "lint: checked " << discovery.files.size() << " target(s), "
                  << report.errors.size() << " error(s), " << visible.size()
                  << " warning(s), " << report.acked_count << " acknowledged";
        if (report.stale_baseline_count > 0)
            std::cout << ", " << report.stale_baseline_count << " stale baseline entr"
                      << (report.stale_baseline_count == 1 ? "y" : "ies");
        if (fix) std::cout << "; applied " << applied << " fix(es)";
        std::cout << '\n';
    }

    if (!report.errors.empty()) return 1;
    if (deny_warnings && unacked > 0) return 1;
    return 0;
}

}  // namespace keel::driver
