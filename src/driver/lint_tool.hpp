#pragma once

#include "keel/driver/query_session.hpp"
#include "keel/driver/stage1_bridge.hpp"
#include "keel/sema/json.hpp"

#include <algorithm>
#include <atomic>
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

inline std::optional<Stage1Snapshot> snapshot_from_stage0(const std::string& entry) {
    try {
        SemanticQueryOptions options;
        options.local_lints = true;
        static SemanticQuerySession session;
        const auto publication = session.analyze(canonical_string(entry), options);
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

inline std::string lint_json(const Stage1Lint& lint, const std::string& file) {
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
        << ",\"fix_replacement\":" << json_string(lint.fix_replacement) << '}';
    return out.str();
}

struct LintTargetReport {
    std::string target;
    bool analyzed = false;
    std::vector<Stage1Diagnostic> diagnostics;
    std::vector<Stage1Lint> lints;
};

struct LintRunReport {
    std::vector<LintTargetReport> targets;
    std::vector<std::pair<std::string, Stage1Diagnostic>> errors;
    std::vector<std::pair<std::string, Stage1Lint>> warnings;
};

inline LintRunReport lint_targets(const std::vector<std::string>& targets,
                                  const std::string& compiler) {
    LintRunReport report;
    std::set<std::string> error_keys;
    std::set<std::string> warning_keys;
    for (const auto& target : targets) {
        LintTargetReport target_report;
        target_report.target = target;
        const auto canonical_target = canonical_string(target);
        const auto snapshot = analyze_snapshot_for(target, compiler);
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
            for (auto diagnostic : snapshot->diagnostics) {
                if (diagnostic.severity != "error") continue;
                diagnostic.file = resolve_reported_path(target, diagnostic.file);
                target_report.diagnostics.push_back(std::move(diagnostic));
            }
            for (auto lint : snapshot->lints) {
                auto resolved = resolve_reported_path(target, lint.file);
                if (resolved != canonical_target) continue;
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
                if (lint.file != canonical_target) continue;
                lint.offset = diagnostic.offset;
                lint.length = diagnostic.length;
                lint.line = diagnostic.line;
                lint.col = diagnostic.col;
                lint.end_line = diagnostic.end_line;
                lint.end_col = diagnostic.end_col;
                target_report.lints.push_back(std::move(lint));
            }
        }
        for (const auto& diagnostic : target_report.diagnostics) {
            const auto key = diagnostic.file + ":" + std::to_string(diagnostic.offset) + ":" +
                std::to_string(diagnostic.length) + ":" + diagnostic.code + ":" + diagnostic.message;
            if (error_keys.insert(key).second)
                report.errors.emplace_back(target_report.target, diagnostic);
        }
        for (const auto& lint : target_report.lints) {
            const auto key = lint.file + ":" + std::to_string(lint.offset) + ":" +
                std::to_string(lint.length) + ":" + lint.rule + ":" + lint.message;
            if (warning_keys.insert(key).second)
                report.warnings.emplace_back(target_report.target, lint);
        }
        report.targets.push_back(std::move(target_report));
    }
    std::ranges::sort(report.errors, [](const auto& left, const auto& right) {
        return std::tie(left.second.file, left.second.line, left.second.col, left.second.code) <
            std::tie(right.second.file, right.second.line, right.second.col, right.second.code);
    });
    std::ranges::sort(report.warnings, [](const auto& left, const auto& right) {
        return std::tie(left.second.file, left.second.line, left.second.col, left.second.rule) <
            std::tie(right.second.file, right.second.line, right.second.col, right.second.rule);
    });
    return report;
}

inline std::vector<FixEdit> collect_fixes(const LintRunReport& report,
                                          const std::set<std::string>& targets) {
    std::vector<FixEdit> edits;
    std::set<std::string> keys;
    for (const auto& [target, lint] : report.warnings) {
        (void)target;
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

}  // namespace keel::driver::detail

namespace keel::driver {

inline int run_lint_cli(int argc, char** argv) {
    bool fix = false;
    bool json = false;
    bool deny_warnings = false;
    bool help = false;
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
        std::cout << "Usage: keelc lint [file|dir|./...] [--fix] [--format=json|--json] "
                     "[--deny-warnings]\n";
        return 0;
    }

    detail::TargetDiscovery discovery;
    std::string error;
    if (!detail::discover_targets(inputs, discovery, error)) {
        std::cerr << "error: " << error << '\n';
        return 2;
    }
    const std::set<std::string> targets(discovery.files.begin(), discovery.files.end());

    std::string compiler;
    if (argc > 0 && (has_stage1_analyzer() || detail::is_keel_compiler(argv[0] ? argv[0] : "")))
        compiler = argv[0];

    std::size_t applied = 0;
    if (fix) {
        for (int pass = 0; pass < 2; ++pass) {
            const auto report = detail::lint_targets(discovery.files, compiler);
            if (!report.errors.empty()) break;
            const auto count = detail::apply_fixes(report, targets, compiler);
            applied += count;
            if (count == 0) break;
        }
    }
    const auto report = detail::lint_targets(discovery.files, compiler);

    if (json) {
        std::ostringstream out;
        out << "{\"schema_version\":1,\"command\":\"lint\",\"checked\":"
            << discovery.files.size()
            << ",\"error_count\":" << report.errors.size()
            << ",\"warning_count\":" << report.warnings.size()
            << ",\"applied_fixes\":" << applied
            << ",\"clean\":" << (report.errors.empty() && report.warnings.empty() ? "true" : "false")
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
        for (std::size_t i = 0; i < report.warnings.size(); ++i) {
            if (i != 0) out << ',';
            out << detail::lint_json(report.warnings[i].second, report.warnings[i].second.file);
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
        for (const auto& [target, lint] : report.warnings) {
            (void)target;
            std::cout << detail::display_path(lint.file) << ':' << lint.line << ':' << lint.col
                      << ": warning[" << lint.code << "] " << lint.rule << ": " << lint.message;
            if (detail::fixable_lint(lint)) std::cout << " [fixable: " << lint.fix_title << ']';
            std::cout << '\n';
        }
        std::cout << "lint: checked " << discovery.files.size() << " target(s), "
                  << report.errors.size() << " error(s), " << report.warnings.size()
                  << " warning(s)";
        if (fix) std::cout << "; applied " << applied << " fix(es), " << report.warnings.size()
                           << " warning(s) remaining";
        std::cout << '\n';
    }

    if (!report.errors.empty()) return 1;
    if (deny_warnings && !report.warnings.empty()) return 1;
    return 0;
}

}  // namespace keel::driver
