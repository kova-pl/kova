#pragma once

#include "keel/driver/baseline.hpp"
#include "keel/driver/query_session.hpp"
#include "keel/driver/stage1_bridge.hpp"
#include "keel/sema/json.hpp"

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

inline int64_t json_integer(const sema::Json& value, std::string_view key, int64_t fallback = 0) {
    return value.at(key).number<int64_t>().value_or(fallback);
}

inline int json_int(const sema::Json& value, std::string_view key, int fallback = 0) {
    return static_cast<int>(json_integer(value, key, fallback));
}

inline std::vector<std::string> json_strings(const sema::Json& value, std::string_view key) {
    std::vector<std::string> result;
    for (const auto& item : value.at(key).items()) result.push_back(item.text());
    return result;
}

inline Stage1Import parse_import(const sema::Json& value) {
    Stage1Import result;
    result.path = value.at("path").text();
    result.alias = value.at("alias").text();
    result.file = value.at("file").text();
    result.resolved_path = value.at("resolved_path").text();
    result.offset = json_integer(value, "offset");
    result.length = json_integer(value, "length");
    result.line = json_int(value, "line");
    result.col = json_int(value, "col");
    return result;
}

inline Stage1File parse_file(const sema::Json& value) {
    Stage1File result;
    result.path = value.at("path").text();
    result.package = value.at("package").text();
    result.module_doc = value.at("module_doc").text();
    result.import_names = json_strings(value, "imports");
    for (const auto& item : value.at("import_decls").items()) result.imports.push_back(parse_import(item));
    return result;
}

inline Stage1Diagnostic parse_diagnostic(const sema::Json& value) {
    Stage1Diagnostic result;
    result.code = value.at("code").text();
    result.severity = value.at("severity").text("error");
    result.message = value.at("message").text();
    result.hint = value.at("hint").text();
    result.file = value.at("file").text();
    result.offset = json_integer(value, "offset");
    result.length = json_integer(value, "length");
    result.line = json_int(value, "line", 1);
    result.col = json_int(value, "col", 1);
    result.end_line = json_int(value, "end_line", result.line);
    result.end_col = json_int(value, "end_col", result.col);
    return result;
}

inline Stage1Lint parse_lint(const sema::Json& value) {
    Stage1Lint result;
    result.rule = value.at("rule").text();
    result.code = value.at("code").text();
    result.severity = value.at("severity").text("warning");
    result.message = value.at("message").text();
    result.file = value.at("file").text();
    result.offset = json_integer(value, "offset");
    result.length = json_integer(value, "length");
    result.line = json_int(value, "line", 1);
    result.col = json_int(value, "col", 1);
    result.end_line = json_int(value, "end_line", result.line);
    result.end_col = json_int(value, "end_col", result.col);
    result.fix_title = value.at("fix_title").text();
    result.fix_start = json_integer(value, "fix_start");
    result.fix_end = json_integer(value, "fix_end");
    result.fix_replacement = value.at("fix_replacement").text();
    return result;
}

inline std::optional<Stage1Snapshot> parse_snapshot_json(std::string_view text) {
    if (text.empty()) return std::nullopt;
    try {
        const auto root = sema::JsonReader(text).read();
        if (!std::holds_alternative<sema::Json::Object>(root.value)) return std::nullopt;
        Stage1Snapshot snapshot;
        snapshot.schema_version = json_integer(root, "schema_version", 1);
        for (const auto& item : root.at("files").items()) snapshot.files.push_back(parse_file(item));
        for (const auto& item : root.at("diagnostics").items())
            snapshot.diagnostics.push_back(parse_diagnostic(item));
        for (const auto& item : root.at("lints").items()) snapshot.lints.push_back(parse_lint(item));
        return snapshot;
    } catch (const std::exception&) {
        return std::nullopt;
    }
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
        if (canonical_string(file) == source) file = target;
    };
    for (auto& file : snapshot.files) remap(file.path);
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

inline std::optional<Stage1Snapshot> snapshot_from_stage0(
    const std::string& entry,
    const ModuleLoader::Overlay* overlay = nullptr) {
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

inline std::optional<Stage1Snapshot> analyze_snapshot_for(const std::string& entry,
                                                          const std::string& compiler) {
    const auto path = canonical_string(entry);
    if (has_stage1_analyzer()) {
        if (auto snapshot = analyze_with_stage1(path, nullptr, true)) return snapshot;
    }
    if (!compiler.empty()) {
        if (auto snapshot = snapshot_from_compiler(compiler, path)) return snapshot;
    }
    return snapshot_from_stage0(path);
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
    if (has_stage1_analyzer()) {
        ModuleLoader::Overlay overlay;
        overlay.emplace(path, content);
        if (const auto snapshot = analyze_with_stage1(path, &overlay, true))
            return !snapshot_has_errors(*snapshot);
    }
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
        ModuleLoader::Overlay overlay;
        overlay.emplace(path, content);
        static SemanticQuerySession session;
        const auto publication = session.analyze(path, options, {}, &overlay);
        return publication.value && !publication.value->diagnostics.has_errors();
    } catch (const std::exception&) {
        return false;
    }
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

    ModuleLoader::Overlay overlay;
    overlay.emplace(path, source);
    if (has_stage1_analyzer()) {
        if (auto snapshot = analyze_with_stage1(path, &overlay, true)) return snapshot;
    }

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
}

inline bool source_uses_memory_manager(const SourceFileModel& model,
                                       const SourceSymbol& symbol) {
    const auto compact = compact_text(model.sanitized_body(symbol));
    return compact.find("with(mem:") != std::string::npos;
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

inline bool body_has_io_call(const SourceFileModel& model,
                             const SourceSymbol& symbol) {
    static const std::set<std::string> io_names{
        "println", "print", "eprintln", "eprint", "read", "write", "open",
        "close", "flush", "sleep", "yield", "spawn", "send", "recv", "request",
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

inline std::vector<Stage1Lint> progressive_lints_for(const SourceFileModel& model,
                                                     bool ai_hints) {
    std::vector<Stage1Lint> lints;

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

        for (const auto& [open, close] : source_loops(model, symbol)) {
            if (source_uses_memory_manager(model, symbol)) continue;
            const auto allocation = loop_allocation_line(model, open, close);
            if (!allocation) continue;
            lints.push_back(make_source_lint(
                model, "W_TAIL_ALLOC_IN_LOOP", "W1201",
                "allocation inside a loop can destabilize tail latency; hoist the "
                "buffer/arena outside the loop or bind `with (mem: arena)`",
                *allocation, 1));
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
    bool stale = false;
    bool hard_error = false;
};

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
    info.suggested_annotation = meta.suggested_annotation;
    if (const auto* allow = find_valid_allow(model, lint.rule, lint.code, lint.line)) {
        info.ack_status = "acked_inline";
        info.ack_reason = allow->reason;
    }
    info.ack_command = "keelc lint " + display_path(lint.file) +
        " --ack " + info.finding_id + " --reason \"<why this is safe>\"";
    return info;
}

inline LintRunReport lint_targets(const std::vector<std::string>& targets,
                                  const std::string& compiler,
                                  const std::string& project_root = {},
                                  bool ai_hints = false) {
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
        const auto snapshot = model
            ? analyze_snapshot_for_lint(target, compiler,
                                        blank_allow_annotations(model->content))
            : analyze_snapshot_for(target, compiler);
        if (!snapshot) {
            Stage1Diagnostic diagnostic;
            diagnostic.code = "E0000";
            diagnostic.severity = "error";
            diagnostic.message = "Stage-1 analysis did not return a semantic snapshot";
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
                auto progressive = progressive_lints_for(*model, ai_hints);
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
                info.ack_command = "keelc lint " + display_path(lint.file) +
                    " --ack " + info.finding_id + " --reason \"<why this is safe>\"";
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
        info.ack_command = "keelc lint --update-baseline";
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
    if (argc > 0 && (has_stage1_analyzer() || detail::is_keel_compiler(argv[0] ? argv[0] : "")))
        compiler = argv[0];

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
