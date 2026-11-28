#pragma once

#include "keel/driver/stage1_bridge.hpp"
#include "keel/common/json.hpp"

#include "json_string.hpp"

#if !KEEL_HOST_ONLY
#include "keel/driver/query_session.hpp"
#include "semantic_tooling.hpp"
#endif

#include <algorithm>
#include <array>
#include <atomic>
#include <chrono>
#include <cctype>
#include <cstdint>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <map>
#include <memory>
#include <optional>
#include <set>
#include <sstream>
#include <string>
#include <string_view>
#include <system_error>
#include <unordered_map>
#include <unordered_set>
#include <utility>
#include <vector>

#if defined(_WIN32)
#include <process.h>
#else
#include <sys/wait.h>
#include <unistd.h>
#endif

namespace keel::driver {
namespace doc_detail {

namespace fs = std::filesystem;

// ---------------------------------------------------------------------------
// Small text and filesystem helpers
// ---------------------------------------------------------------------------

inline bool is_ident_start(char ch) {
    return std::isalpha(static_cast<unsigned char>(ch)) || ch == '_';
}

inline bool is_ident_char(char ch) {
    return std::isalnum(static_cast<unsigned char>(ch)) || ch == '_';
}

inline std::string_view trim_view(std::string_view text) {
    while (!text.empty() && std::isspace(static_cast<unsigned char>(text.front()))) text.remove_prefix(1);
    while (!text.empty() && std::isspace(static_cast<unsigned char>(text.back()))) text.remove_suffix(1);
    return text;
}

inline std::string trim(std::string_view text) {
    return std::string(trim_view(text));
}

inline bool starts_with(std::string_view text, std::string_view prefix) {
    return text.size() >= prefix.size() && text.substr(0, prefix.size()) == prefix;
}

inline bool ends_with(std::string_view text, std::string_view suffix) {
    return text.size() >= suffix.size() && text.substr(text.size() - suffix.size()) == suffix;
}

inline std::string lower(std::string_view text) {
    std::string result(text);
    for (auto& ch : result) ch = static_cast<char>(std::tolower(static_cast<unsigned char>(ch)));
    return result;
}

inline std::string replace_all(std::string text, std::string_view from, std::string_view to) {
    if (from.empty()) return text;
    size_t offset = 0;
    while ((offset = text.find(from, offset)) != std::string::npos) {
        text.replace(offset, from.size(), to);
        offset += to.size();
    }
    return text;
}

inline std::string canonical_path(const fs::path& path) {
    std::error_code error;
    auto absolute = fs::absolute(path, error);
    if (error) absolute = path;
    auto canonical = fs::weakly_canonical(absolute, error);
    if (error) canonical = absolute.lexically_normal();
    return canonical.generic_string();
}

inline std::string read_file(const fs::path& path) {
    std::ifstream input(path, std::ios::binary);
    if (!input) return {};
    std::ostringstream text;
    text << input.rdbuf();
    return text.str();
}

inline bool write_file(const fs::path& path, std::string_view contents) {
    std::error_code error;
    if (const auto parent = path.parent_path(); !parent.empty()) fs::create_directories(parent, error);
    std::ofstream output(path, std::ios::binary);
    output.write(contents.data(), static_cast<std::streamsize>(contents.size()));
    return static_cast<bool>(output);
}

inline std::string sanitize_slug(std::string_view text) {
    std::string result;
    for (char ch : text) {
        if (std::isalnum(static_cast<unsigned char>(ch)) || ch == '-' || ch == '_') {
            result += static_cast<char>(std::tolower(static_cast<unsigned char>(ch)));
        } else if (!result.empty() && result.back() != '-') {
            result += '-';
        }
    }
    while (!result.empty() && result.back() == '-') result.pop_back();
    return result.empty() ? "module" : result;
}

inline std::string sanitize_anchor(std::string_view text) {
    std::string result;
    for (char ch : text) {
        if (std::isalnum(static_cast<unsigned char>(ch)) || ch == '.' || ch == '_' || ch == '-') {
            result += ch;
        } else if (ch == ' ') {
            result += '-';
        }
    }
    return result.empty() ? "item" : result;
}

inline std::string html_escape(std::string_view text) {
    std::string result;
    result.reserve(text.size());
    for (char ch : text) {
        switch (ch) {
            case '&': result += "&amp;"; break;
            case '<': result += "&lt;"; break;
            case '>': result += "&gt;"; break;
            case '"': result += "&quot;"; break;
            case '\'': result += "&#39;"; break;
            default: result += ch; break;
        }
    }
    return result;
}

inline std::string json_quote(std::string_view value) {
    return json_string(value);
}

inline std::vector<std::string> split_lines(std::string_view text) {
    std::vector<std::string> lines;
    size_t start = 0;
    while (start <= text.size()) {
        const auto newline = text.find('\n', start);
        auto line = newline == std::string_view::npos ? text.substr(start) : text.substr(start, newline - start);
        if (!line.empty() && line.back() == '\r') line.remove_suffix(1);
        lines.emplace_back(line);
        if (newline == std::string_view::npos) break;
        start = newline + 1;
    }
    return lines;
}

inline bool skip_scan_directory(std::string_view name) {
    return name == ".git" || name == "build" || name == "keel-out" || name == ".keel-cache" ||
           name == "node_modules";
}

inline std::vector<fs::path> discover_keel_files(const fs::path& root, bool skip_tests) {
    std::vector<fs::path> files;
    std::error_code error;
    if (fs::is_regular_file(root, error)) {
        if (root.extension() == ".keel") files.push_back(fs::absolute(root));
        return files;
    }
    if (!fs::is_directory(root, error)) return files;
    fs::recursive_directory_iterator iterator(root, fs::directory_options::skip_permission_denied, error);
    const fs::recursive_directory_iterator end;
    while (iterator != end) {
        if (error) {
            error.clear();
            iterator.increment(error);
            continue;
        }
        const auto entry = *iterator;
        const auto name = entry.path().filename().string();
        if (entry.is_directory(error)) {
            const bool skip = skip_scan_directory(name) || (skip_tests && name == "tests");
            if (skip) iterator.disable_recursion_pending();
        } else if (entry.is_regular_file(error) && entry.path().extension() == ".keel") {
            files.push_back(fs::absolute(entry.path()));
        }
        iterator.increment(error);
    }
    std::ranges::sort(files, {}, [](const fs::path& path) { return path.generic_string(); });
    return files;
}

inline fs::path find_project_root(const fs::path& input) {
    std::error_code error;
    fs::path start = input;
    if (fs::is_regular_file(start, error)) start = start.parent_path();
    for (fs::path dir = start; !dir.empty(); dir = dir.parent_path()) {
        if (fs::is_regular_file(dir / "keel.mod", error)) return dir;
        if (dir == dir.parent_path()) break;
    }
    return start;
}

inline std::string manifest_package_name(const fs::path& root) {
    const auto text = read_file(root / "keel.mod");
    for (const auto& line : split_lines(text)) {
        const auto view = trim_view(line);
        if (!starts_with(view, "name:")) continue;
        auto rest = trim_view(view.substr(5));
        if (rest.size() >= 2 && (rest.front() == '"' || rest.front() == '\'')) {
            const char quote = rest.front();
            rest.remove_prefix(1);
            rest = rest.substr(0, rest.find(quote));
            return std::string(rest);
        }
    }
    return {};
}

inline std::string module_display_name(const fs::path& path) {
    return path.stem().string();
}

// ---------------------------------------------------------------------------
// Process execution
// ---------------------------------------------------------------------------

inline std::string shell_quote(std::string_view value) {
#if defined(_WIN32)
    std::string result = "\"";
    for (char ch : value) {
        if (ch == '"') result += "\\\"";
        else result += ch;
    }
    return result + '"';
#else
    std::string result = "'";
    for (char ch : value) {
        if (ch == '\'') result += "'\\''";
        else result += ch;
    }
    return result + "'";
#endif
}

inline int decode_process_status(int status) {
#if defined(_WIN32)
    return status;
#else
    if (status == -1) return -1;
    if (WIFEXITED(status)) return WEXITSTATUS(status);
    if (WIFSIGNALED(status)) return 128 + WTERMSIG(status);
    return status;
#endif
}

struct ProcessResult {
    int status = -1;
    std::string out;
    std::string err;
};

inline ProcessResult run_process(const std::string& executable, const std::vector<std::string>& arguments,
                                 const fs::path& working_directory = {}) {
    static std::atomic<uint64_t> sequence{0};
    std::error_code error;
    const auto id = sequence.fetch_add(1, std::memory_order_relaxed);
    auto temp = fs::temp_directory_path(error);
    if (error) temp = fs::current_path(error);
    const auto stem = "keel-doc-proc-" + std::to_string(
#if defined(_WIN32)
        _getpid()
#else
        static_cast<long long>(getpid())
#endif
        ) + "-" + std::to_string(
            static_cast<unsigned long long>(std::chrono::steady_clock::now().time_since_epoch().count())) +
        "-" + std::to_string(id);
    const auto out_path = temp / (stem + ".out");
    const auto err_path = temp / (stem + ".err");

    std::string command;
    if (!working_directory.empty()) {
#if defined(_WIN32)
        command += "cd /d " + shell_quote(working_directory.string()) + " && ";
#else
        command += "cd " + shell_quote(working_directory.string()) + " && ";
#endif
    }
    command += shell_quote(executable);
    for (const auto& argument : arguments) command += " " + shell_quote(argument);
    command += " > " + shell_quote(out_path.string()) + " 2> " + shell_quote(err_path.string());

    const int raw_status = std::system(command.c_str());
    ProcessResult result;
    result.status = decode_process_status(raw_status);
    result.out = read_file(out_path);
    result.err = read_file(err_path);
    fs::remove(out_path, error);
    fs::remove(err_path, error);
    return result;
}

class TempDirectory {
public:
    explicit TempDirectory(fs::path parent = {}) {
        static std::atomic<uint64_t> sequence{0};
        std::error_code error;
        auto base = parent.empty() ? fs::temp_directory_path(error) : std::move(parent);
        if (error) base = fs::current_path(error);
        fs::create_directories(base, error);
        const auto id = sequence.fetch_add(1, std::memory_order_relaxed);
        path_ = base / ("keel-doc-" + std::to_string(
#if defined(_WIN32)
            _getpid()
#else
            static_cast<long long>(getpid())
#endif
            ) + "-" + std::to_string(
                static_cast<unsigned long long>(std::chrono::steady_clock::now().time_since_epoch().count())) +
            "-" + std::to_string(id));
        fs::create_directories(path_, error);
    }

    ~TempDirectory() {
        std::error_code error;
        fs::remove_all(path_, error);
    }

    TempDirectory(const TempDirectory&) = delete;
    TempDirectory& operator=(const TempDirectory&) = delete;

    [[nodiscard]] const fs::path& path() const { return path_; }

private:
    fs::path path_;
};

// ---------------------------------------------------------------------------
// Compiler discovery and Stage-1 JSON parsing
// ---------------------------------------------------------------------------

inline std::string environment_value(const char* name) {
    if (const char* value = std::getenv(name)) return value;
    return {};
}

inline std::string discover_compiler(const std::string& hint = {}) {
    for (const auto& candidate : {hint, environment_value("KEELC"), environment_value("KEELC_EXE"),
                                  environment_value("KEEL_DOC_COMPILER")}) {
        if (candidate.empty()) continue;
        std::error_code error;
        const fs::path path(candidate);
        if (path.has_parent_path() && fs::is_regular_file(path, error)) return canonical_path(path);
        return candidate;
    }
    return "keelc";
}

inline int64_t json_int(const common::Json& value, std::string_view key, int64_t fallback = 0) {
    return value.at(key).number<int64_t>().value_or(fallback);
}

inline bool json_bool(const common::Json& value, std::string_view key, bool fallback = false) {
    const auto& field = value.at(key);
    if (std::holds_alternative<bool>(field.value)) return field.flag();
    return fallback;
}

inline std::vector<std::string> json_strings(const common::Json& value, std::string_view key) {
    std::vector<std::string> result;
    for (const auto& item : value.at(key).items()) result.push_back(item.text());
    return result;
}

inline Stage1Snapshot parse_stage1_snapshot(std::string_view text) {
    Stage1Snapshot snapshot;
    if (trim_view(text).empty()) return snapshot;
    try {
        const auto root = common::JsonReader(text).read();
        snapshot.schema_version = json_int(root, "schema_version");
        for (const auto& entry : root.at("files").items()) {
            Stage1File file;
            file.path = entry.at("path").text();
            file.package = entry.at("package").text();
            file.module_doc = entry.at("module_doc").text();
            file.import_names = json_strings(entry, "imports");
            for (const auto& import : entry.at("import_decls").items()) {
                Stage1Import value;
                value.path = import.at("path").text();
                value.alias = import.at("alias").text();
                value.file = import.at("file").text();
                value.resolved_path = import.at("resolved_path").text();
                value.offset = json_int(import, "offset");
                value.length = json_int(import, "length");
                value.line = static_cast<int>(json_int(import, "line"));
                value.col = static_cast<int>(json_int(import, "col"));
                file.imports.push_back(std::move(value));
            }
            snapshot.files.push_back(std::move(file));
        }
        for (const auto& entry : root.at("symbols").items()) {
            Stage1Symbol symbol;
            symbol.kind = entry.at("kind").text();
            symbol.name = entry.at("name").text();
            symbol.qualified_name = entry.at("qualified_name").text();
            symbol.owner = entry.at("owner").text();
            symbol.signature = entry.at("signature").text();
            symbol.type = entry.at("type").text();
            symbol.doc = entry.at("doc").text();
            symbol.deprecated = entry.at("deprecated").text();
            symbol.is_pub = json_bool(entry, "is_pub");
            symbol.effects = json_strings(entry, "effects");
            symbol.file = entry.at("file").text();
            symbol.offset = json_int(entry, "offset");
            symbol.length = json_int(entry, "length");
            symbol.line = static_cast<int>(json_int(entry, "line"));
            symbol.col = static_cast<int>(json_int(entry, "col"));
            symbol.end_line = static_cast<int>(json_int(entry, "end_line"));
            symbol.end_col = static_cast<int>(json_int(entry, "end_col"));
            snapshot.symbols.push_back(std::move(symbol));
        }
        for (const auto& entry : root.at("diagnostics").items()) {
            Stage1Diagnostic diagnostic;
            diagnostic.code = entry.at("code").text();
            diagnostic.severity = entry.at("severity").text();
            diagnostic.message = entry.at("message").text();
            diagnostic.hint = entry.at("hint").text();
            diagnostic.file = entry.at("file").text();
            diagnostic.offset = json_int(entry, "offset");
            diagnostic.length = json_int(entry, "length");
            diagnostic.line = static_cast<int>(json_int(entry, "line"));
            diagnostic.col = static_cast<int>(json_int(entry, "col"));
            snapshot.diagnostics.push_back(std::move(diagnostic));
        }
        for (const auto& entry : root.at("lints").items()) {
            Stage1Lint lint;
            lint.rule = entry.at("rule").text();
            lint.code = entry.at("code").text();
            lint.severity = entry.at("severity").text();
            lint.message = entry.at("message").text();
            lint.file = entry.at("file").text();
            lint.offset = json_int(entry, "offset");
            lint.length = json_int(entry, "length");
            lint.line = static_cast<int>(json_int(entry, "line"));
            lint.col = static_cast<int>(json_int(entry, "col"));
            lint.fix_title = entry.at("fix_title").text();
            lint.fix_start = json_int(entry, "fix_start");
            lint.fix_end = json_int(entry, "fix_end");
            lint.fix_replacement = entry.at("fix_replacement").text();
            snapshot.lints.push_back(std::move(lint));
        }
    } catch (const std::exception&) {
        return {};
    }
    return snapshot;
}

inline std::optional<Stage1Snapshot> analyze_for_doc(const std::string& path, const std::string& compiler_exe) {
    if (auto snapshot = analyze_with_stage1(path); snapshot && !snapshot->files.empty()) return snapshot;
#if KEEL_HOST_ONLY
    (void)compiler_exe;
#else
    const auto compiler = discover_compiler(compiler_exe);
    if (compiler.empty()) return std::nullopt;
    const auto result = run_process(compiler, {"check", path, "--emit-sema-json"});
    auto snapshot = parse_stage1_snapshot(result.out);
    if (!snapshot.files.empty() || !snapshot.symbols.empty()) return snapshot;
#endif
    return std::nullopt;
}

// ---------------------------------------------------------------------------
// Documentation model
// ---------------------------------------------------------------------------

struct DocItem {
    std::string kind;
    std::string name;
    std::string owner;
    std::string signature;
    std::string type;
    std::string doc;
    std::string deprecated;
    std::string deprecated_since;
    std::string deprecated_note;
    std::string deprecated_replace;
    std::string file;
    std::vector<std::string> effects;
    bool is_pub = true;
    int line = 0;
    int col = 0;
    std::vector<DocItem> members;
    std::vector<DocItem> methods;
    std::vector<DocItem> impls;
};

inline std::string format_deprecation(std::string_view since, std::string_view note,
                                      std::string_view replacement) {
    std::string result;
    if (!since.empty()) result = "since " + std::string(since);
    if (!note.empty()) {
        if (!result.empty()) result += ". ";
        result += note;
    }
    if (!replacement.empty()) {
        if (!result.empty()) result += ". ";
        result += "Use `" + std::string(replacement) + "`";
    }
    return result;
}

struct DocModule {
    std::string path;
    std::string package;
    std::string name;
    std::string slug;
    std::string module_doc;
    std::vector<std::string> imports;
    std::vector<DocItem> items;
};

struct DocPackage {
    std::string name;
    std::string root;
    std::string package_doc;
    std::vector<DocModule> modules;
};

inline bool is_nominal(const DocItem& item) {
    return item.kind == "struct" || item.kind == "enum" || item.kind == "trait";
}

inline bool is_public_top(const DocItem& item) {
    if (!is_nominal(item) && item.kind != "fn" && item.kind != "const" && item.kind != "type")
        return false;
    return item.is_pub;
}

inline DocItem* find_nominal(DocModule& module, std::string_view name) {
    for (auto& item : module.items) {
        if (is_nominal(item) && item.name == name) return &item;
    }
    return nullptr;
}

inline const DocItem* find_nominal(const DocModule& module, std::string_view name) {
    for (const auto& item : module.items) {
        if (is_nominal(item) && item.name == name) return &item;
    }
    return nullptr;
}

inline std::string owner_target(std::string_view owner) {
    auto text = trim_view(owner);
    if (const auto impl = text.find(" for "); impl != std::string_view::npos) text.remove_prefix(impl + 5);
    if (const auto bracket = text.find('['); bracket != std::string_view::npos) text = text.substr(0, bracket);
    text = trim_view(text);
    if (const auto scope = text.rfind("::"); scope != std::string_view::npos) text.remove_prefix(scope + 2);
    if (const auto dot = text.rfind('.'); dot != std::string_view::npos) text.remove_prefix(dot + 1);
    return trim(text);
}

inline std::string first_component(std::string_view owner) {
    auto text = trim_view(owner);
    if (const auto dot = text.find('.'); dot != std::string_view::npos) text = text.substr(0, dot);
    return trim(text);
}

inline std::string second_component(std::string_view owner) {
    const auto text = trim_view(owner);
    const auto dot = text.find('.');
    if (dot == std::string_view::npos) return {};
    return trim(text.substr(dot + 1));
}

inline std::string strip_doc(std::string_view text) {
    std::vector<std::string> lines;
    for (auto line : split_lines(text)) {
        auto view = trim_view(line);
        if (starts_with(view, "//!")) view.remove_prefix(3);
        else if (starts_with(view, "///")) view.remove_prefix(3);
        if (starts_with(view, " ")) view.remove_prefix(1);
        lines.emplace_back(view);
    }
    std::string result;
    for (const auto& line : lines) {
        if (!result.empty()) result += '\n';
        result += line;
    }
    return result;
}

inline std::string source_module_doc(std::string_view source) {
    std::vector<std::string> docs;
    bool started = false;
    for (auto line : split_lines(source)) {
        const auto view = trim_view(line);
        if (view.empty()) {
            if (started) docs.emplace_back();
            continue;
        }
        if (starts_with(view, "//!")) {
            started = true;
            auto text = view.substr(3);
            if (starts_with(text, " ")) text.remove_prefix(1);
            docs.emplace_back(text);
            continue;
        }
        if (starts_with(view, "///")) {
            if (!started) break;
            auto text = view.substr(3);
            if (starts_with(text, " ")) text.remove_prefix(1);
            docs.emplace_back(text);
            continue;
        }
        if (started && starts_with(view, "@")) continue;
        break;
    }
    while (!docs.empty() && docs.back().empty()) docs.pop_back();
    std::string result;
    for (const auto& line : docs) {
        if (!result.empty()) result += '\n';
        result += line;
    }
    return result;
}

inline std::string doc_text_without_prefix(const std::string& text) {
    if (text.find("//!") == std::string::npos && text.find("///") == std::string::npos) return text;
    return strip_doc(text);
}

struct VariantSource {
    std::string name;
    std::string payload;
    std::string doc;
    int line = 0;
};

inline size_t skip_quoted(std::string_view source, size_t pos) {
    const char quote = source[pos];
    ++pos;
    while (pos < source.size()) {
        if (source[pos] == '\\') {
            pos += 2;
            continue;
        }
        if (source[pos] == quote) return pos + 1;
        ++pos;
    }
    return pos;
}

inline size_t skip_space_and_comments(std::string_view source, size_t pos) {
    while (pos < source.size()) {
        if (std::isspace(static_cast<unsigned char>(source[pos]))) {
            ++pos;
        } else if (source.substr(pos, 2) == "//") {
            const auto newline = source.find('\n', pos);
            pos = newline == std::string_view::npos ? source.size() : newline + 1;
        } else if (source.substr(pos, 2) == "/*") {
            const auto close = source.find("*/", pos + 2);
            pos = close == std::string_view::npos ? source.size() : close + 2;
        } else {
            break;
        }
    }
    return pos;
}

inline int line_at(std::string_view source, size_t offset) {
    return 1 + static_cast<int>(std::count(source.begin(), source.begin() + std::min(offset, source.size()), '\n'));
}

inline std::vector<VariantSource> parse_source_variants(std::string_view source, const std::string& enum_name) {
    std::vector<VariantSource> result;
    const auto is_word = [](char ch) { return is_ident_char(ch); };
    size_t pos = 0;
    size_t body_start = std::string_view::npos;
    while (pos < source.size()) {
        pos = source.find("enum", pos);
        if (pos == std::string_view::npos) break;
        const bool left_ok = pos == 0 || !is_word(source[pos - 1]);
        size_t after = pos + 4;
        const bool right_ok = after >= source.size() || !is_word(source[after]);
        if (!left_ok || !right_ok) {
            pos += 4;
            continue;
        }
        after = skip_space_and_comments(source, after);
        const auto name_start = after;
        while (after < source.size() && is_ident_char(source[after])) ++after;
        if (source.substr(name_start, after - name_start) != enum_name) {
            pos = after;
            continue;
        }
        const auto brace = source.find('{', after);
        if (brace == std::string_view::npos) break;
        body_start = brace + 1;
        break;
    }
    if (body_start == std::string_view::npos) return result;
    size_t body_end = body_start;
    int depth = 1;
    while (body_end < source.size() && depth > 0) {
        const char ch = source[body_end];
        if (ch == '"' || ch == '\'') {
            body_end = skip_quoted(source, body_end);
            continue;
        }
        if (source.substr(body_end, 2) == "//") {
            const auto newline = source.find('\n', body_end);
            body_end = newline == std::string_view::npos ? source.size() : newline + 1;
            continue;
        }
        if (source.substr(body_end, 2) == "/*") {
            const auto close = source.find("*/", body_end + 2);
            body_end = close == std::string_view::npos ? source.size() : close + 2;
            continue;
        }
        if (ch == '{') ++depth;
        else if (ch == '}') --depth;
        ++body_end;
    }
    if (depth != 0) return result;
    const auto content = source.substr(body_start, body_end - body_start - 1);
    size_t segment_start = 0;
    int paren = 0, bracket = 0, brace = 0;
    for (size_t i = 0; i <= content.size(); ++i) {
        const bool at_end = i == content.size();
        const char ch = at_end ? ',' : content[i];
        if (!at_end && (ch == '"' || ch == '\'')) {
            i = skip_quoted(content, i) - 1;
            continue;
        }
        if (!at_end && content.substr(i, 2) == "//") {
            const auto newline = content.find('\n', i);
            i = newline == std::string_view::npos ? content.size() : newline;
            continue;
        }
        if (ch == '(') ++paren;
        else if (ch == ')') --paren;
        else if (ch == '[') ++bracket;
        else if (ch == ']') --bracket;
        else if (ch == '{') ++brace;
        else if (ch == '}') --brace;
        if (ch != ',' || paren != 0 || bracket != 0 || brace != 0) continue;
        if (at_end && segment_start >= content.size()) break;
        const auto segment_begin = segment_start;
        auto segment = content.substr(segment_start, i - segment_start);
        segment_start = i + 1;
        size_t cursor = 0;
        std::vector<std::string> docs;
        while (cursor < segment.size()) {
            while (cursor < segment.size() && std::isspace(static_cast<unsigned char>(segment[cursor]))) ++cursor;
            const auto view = segment.substr(cursor);
            if (starts_with(view, "///") || starts_with(view, "//!")) {
                const auto newline = segment.find('\n', cursor);
                auto line = trim(segment.substr(
                    cursor, (newline == std::string::npos ? segment.size() : newline) - cursor));
                line.erase(0, 3);
                if (starts_with(line, " ")) line.erase(0, 1);
                docs.push_back(line);
                cursor = newline == std::string::npos ? segment.size() : newline + 1;
                continue;
            }
            if (starts_with(view, "@")) {
                const auto newline = segment.find('\n', cursor);
                cursor = newline == std::string::npos ? segment.size() : newline + 1;
                continue;
            }
            if (starts_with(view, "//")) {
                const auto newline = segment.find('\n', cursor);
                cursor = newline == std::string::npos ? segment.size() : newline + 1;
                continue;
            }
            break;
        }
        cursor = skip_space_and_comments(segment, cursor);
        if (cursor >= segment.size()) {
            if (at_end) break;
            continue;
        }
        const auto name_start = cursor;
        while (cursor < segment.size() && is_ident_char(segment[cursor])) ++cursor;
        if (cursor == name_start) {
            if (at_end) break;
            continue;
        }
        VariantSource variant;
        variant.name = segment.substr(name_start, cursor - name_start);
        variant.payload = trim(segment.substr(cursor));
        while (!variant.payload.empty() && variant.payload.back() == ',') variant.payload.pop_back();
        variant.payload = trim(variant.payload);
        variant.line = line_at(source, body_start + segment_begin + name_start);
        if (!docs.empty()) {
            for (const auto& line : docs) {
                if (!variant.doc.empty()) variant.doc += '\n';
                variant.doc += line;
            }
        }
        result.push_back(std::move(variant));
        if (at_end) break;
    }
    return result;
}

inline std::vector<DocItem> parse_payload_fields(std::string_view payload, const std::string& owner) {
    std::vector<DocItem> fields;
    auto text = trim_view(payload);
    if (text.size() < 2 || text.front() != '{' || text.back() != '}') return fields;
    text.remove_prefix(1);
    text.remove_suffix(1);
    size_t start = 0;
    int depth = 0;
    for (size_t i = 0; i <= text.size(); ++i) {
        const bool at_end = i == text.size();
        const char ch = at_end ? ',' : text[i];
        if (!at_end && (ch == '"' || ch == '\'')) {
            i = skip_quoted(text, i) - 1;
            continue;
        }
        if (ch == '(' || ch == '[' || ch == '{') ++depth;
        else if (ch == ')' || ch == ']' || ch == '}') --depth;
        if (ch != ',' || depth != 0) continue;
        const auto field_text = trim_view(text.substr(start, i - start));
        start = i + 1;
        if (field_text.empty()) {
            if (at_end) break;
            continue;
        }
        const auto colon = field_text.find(':');
        if (colon == std::string_view::npos) {
            if (at_end) break;
            continue;
        }
        DocItem field;
        field.kind = "field";
        field.name = trim(field_text.substr(0, colon));
        field.type = trim(field_text.substr(colon + 1));
        field.signature = field.name + ": " + field.type;
        field.owner = owner;
        field.is_pub = true;
        fields.push_back(std::move(field));
        if (at_end) break;
    }
    return fields;
}

inline std::string json_kind(const DocItem& item) {
    if (item.kind == "fn") return "function";
    return item.kind;
}

inline unsigned effect_mask(const std::vector<std::string>& effects) {
    unsigned mask = 0;
    for (const auto& effect : effects) {
        if (effect == "no_suspend") mask |= 1;
        else if (effect == "no_alloc") mask |= 2;
        else if (effect == "pure") mask |= 4;
    }
    return mask;
}

inline bool has_effect(const DocItem& item, std::string_view effect) {
    return std::ranges::find(item.effects, effect) != item.effects.end();
}

inline std::string item_anchor(const DocItem& item, std::string_view parent = {}) {
    if (parent.empty()) return sanitize_anchor(item.kind + "." + item.name);
    return sanitize_anchor(item.kind + "." + std::string(parent) + "." + item.name);
}

// ---------------------------------------------------------------------------
// Stage-0 fallback
// ---------------------------------------------------------------------------

#if !KEEL_HOST_ONLY
inline DocItem parse_bdoc_item(const common::Json& value) {
    DocItem item;
    item.kind = value.at("kind").text();
    if (item.kind == "function") item.kind = "fn";
    item.name = value.at("name").text();
    item.type = value.at("type").text();
    item.signature = value.at("signature").text();
    item.doc = value.at("doc").text();
    item.file = value.at("file").text();
    item.line = static_cast<int>(json_int(value, "line"));
    item.col = static_cast<int>(json_int(value, "col"));
    item.is_pub = json_bool(value, "public", true);
    item.effects = json_strings(value, "effects");
    const auto& deprecated = value.at("deprecated");
    if (std::holds_alternative<common::Json::Object>(deprecated.value)) {
        item.deprecated_since = deprecated.at("since").text();
        item.deprecated_note = deprecated.at("note").text();
        item.deprecated_replace = deprecated.at("replace_with").text();
        item.deprecated = format_deprecation(item.deprecated_since, item.deprecated_note,
                                             item.deprecated_replace);
    }
    for (const auto& member : value.at("members").items()) item.members.push_back(parse_bdoc_item(member));
    return item;
}

inline std::optional<DocModule> analyze_stage0_module(const std::string& path) {
    try {
        SemanticQuerySession session;
        const auto publication = session.analyze(path);
        if (!publication.value) return std::nullopt;
        const auto& analysis = *publication.value;
        const SourceFile* primary = nullptr;
        const auto wanted = canonical_path(path);
        for (const auto& source : analysis.program.sources) {
            if (canonical_path(source->path()) == wanted) {
                primary = source.get();
                break;
            }
        }
        if (!primary && !analysis.program.sources.empty()) primary = analysis.program.sources.front().get();
        if (!primary) return std::nullopt;
        std::ostringstream output;
        const auto* semantics = analysis.semantics ? &*analysis.semantics : nullptr;
        SemanticTooling(analysis.program, semantics, *primary).doc(output, true);
        const std::string output_text = output.str();
        const auto root = common::JsonReader(output_text).read();
        const auto& payload = root.at("payload");
        DocModule module;
        module.path = canonical_path(path);
        module.package = payload.at("package").text();
        module.name = module_display_name(fs::path(path));
        module.module_doc = payload.at("package_doc").text();
        for (const auto& symbol : payload.at("symbols").items()) module.items.push_back(parse_bdoc_item(symbol));
        return module;
    } catch (const std::exception&) {
        return std::nullopt;
    }
}

#endif

// ---------------------------------------------------------------------------
// Snapshot to documentation model
// ---------------------------------------------------------------------------

class PathResolver {
public:
    PathResolver(fs::path root, fs::path entry_parent, std::vector<std::string> allowed)
        : root_(std::move(root)), entry_parent_(std::move(entry_parent)), allowed_(std::move(allowed)) {
        allowed_set_.insert(allowed_.begin(), allowed_.end());
    }

    [[nodiscard]] std::string resolve(std::string_view raw) const {
        if (raw.empty()) return {};
        fs::path path(raw);
        std::error_code error;
        if (path.is_absolute()) {
            const auto canonical = canonical_path(path);
            if (allowed_set_.contains(canonical)) return canonical;
            if (fs::exists(path, error)) return canonical;
            return {};
        }
        const std::array<fs::path, 4> bases{root_, entry_parent_, fs::current_path(error), fs::path(".")};
        for (const auto& base : bases) {
            const auto candidate = base / path;
            if (fs::is_regular_file(candidate, error)) {
                const auto canonical = canonical_path(candidate);
                if (allowed_set_.contains(canonical) || fs::exists(candidate, error)) return canonical;
            }
        }
        std::string suffix = path.generic_string();
        while (starts_with(suffix, "./")) suffix.erase(0, 2);
        std::vector<std::string> matches;
        for (const auto& allowed : allowed_) {
            const fs::path allowed_path(allowed);
            if (ends_with(allowed, "/" + suffix) || allowed_path.filename().generic_string() == suffix)
                matches.push_back(allowed);
        }
        std::ranges::sort(matches);
        matches.erase(std::unique(matches.begin(), matches.end()), matches.end());
        return matches.size() == 1 ? matches.front() : std::string{};
    }

private:
    fs::path root_;
    fs::path entry_parent_;
    std::vector<std::string> allowed_;
    std::unordered_set<std::string> allowed_set_;
};

inline std::optional<DocItem> item_from_symbol(const Stage1Symbol& symbol) {
    if (symbol.kind == "param" || symbol.kind == "local" || symbol.kind == "reference") return std::nullopt;
    DocItem item;
    item.kind = symbol.kind;
    if (item.kind == "function") item.kind = "fn";
    item.name = symbol.name;
    item.owner = symbol.owner;
    item.signature = symbol.signature;
    item.type = symbol.type;
    item.doc = symbol.doc;
    item.deprecated = symbol.deprecated;
    item.file = symbol.file;
    item.effects = symbol.effects;
    item.is_pub = symbol.is_pub;
    item.line = symbol.line;
    item.col = symbol.col;
    return item;
}

inline std::string unescape_quoted(std::string_view text) {
    std::string result;
    for (size_t i = 0; i < text.size(); ++i) {
        if (text[i] != '\\' || i + 1 >= text.size()) {
            result += text[i];
            continue;
        }
        const char next = text[++i];
        if (next == 'n') result += '\n';
        else if (next == 't') result += '\t';
        else result += next;
    }
    return result;
}

inline void apply_source_deprecation(DocItem& item, std::string_view source) {
    if (item.line <= 0) return;
    const auto lines = split_lines(source);
    const size_t declaration = static_cast<size_t>(std::max(0, item.line - 1));
    if (declaration > lines.size()) return;
    const size_t begin = declaration > 16 ? declaration - 16 : 0;
    std::string window;
    for (size_t i = begin; i < declaration; ++i) {
        window += lines[i];
        window += '\n';
    }
    const auto marker = window.rfind("@deprecated");
    if (marker == std::string::npos) return;
    const auto open = window.find('(', marker);
    if (open == std::string::npos) {
        item.deprecated = "deprecated";
        return;
    }
    int depth = 1;
    size_t close = open + 1;
    while (close < window.size() && depth > 0) {
        if (window[close] == '"') {
            const auto end = skip_quoted(window, close);
            close = end;
            continue;
        }
        if (window[close] == '(') ++depth;
        else if (window[close] == ')') --depth;
        ++close;
    }
    if (depth != 0) return;
    const auto body = std::string_view(window).substr(open + 1, close - open - 2);
    size_t start = 0;
    depth = 0;
    for (size_t i = 0; i <= body.size(); ++i) {
        const bool at_end = i == body.size();
        const char ch = at_end ? ',' : body[i];
        if (!at_end && ch == '"') {
            i = skip_quoted(body, i) - 1;
            continue;
        }
        if (ch == '(' || ch == '[') ++depth;
        else if (ch == ')' || ch == ']') --depth;
        if (ch != ',' || depth != 0) continue;
        const auto argument = trim_view(body.substr(start, i - start));
        start = i + 1;
        const auto colon = argument.find(':');
        if (colon == std::string_view::npos) {
            if (at_end) break;
            continue;
        }
        const auto key = trim_view(argument.substr(0, colon));
        auto value = trim_view(argument.substr(colon + 1));
        if (value.size() >= 2 && (value.front() == '"' || value.front() == '\'')) {
            value.remove_prefix(1);
            value.remove_suffix(1);
            const auto unescaped = unescape_quoted(value);
            if (key == "since") item.deprecated_since = unescaped;
            else if (key == "note") item.deprecated_note = unescaped;
            else if (key == "replace_with") item.deprecated_replace = unescaped;
        }
        if (at_end) break;
    }
    if (!item.deprecated_since.empty() || !item.deprecated_note.empty() ||
        !item.deprecated_replace.empty()) {
        item.deprecated = format_deprecation(item.deprecated_since, item.deprecated_note,
                                             item.deprecated_replace);
    }
}

inline void add_impl_block(DocModule& module, DocItem item) {
    const auto target = owner_target(item.name);
    if (auto* nominal = find_nominal(module, target)) {
        nominal->impls.push_back(std::move(item));
        return;
    }
    module.items.push_back(std::move(item));
}

inline void add_enum_source_variants(DocItem& enumeration, std::string_view source) {
    const auto variants = parse_source_variants(source, enumeration.name);
    if (variants.empty()) return;
    std::vector<DocItem> existing = std::move(enumeration.members);
    enumeration.members.clear();
    for (const auto& variant : variants) {
        DocItem item;
        item.kind = "variant";
        item.name = variant.name;
        item.owner = enumeration.name;
        if (variant.payload.empty()) item.signature = variant.name;
        else if (variant.payload.front() == '{') item.signature = variant.name + " " + variant.payload;
        else item.signature = variant.name + variant.payload;
        item.doc = variant.doc;
        item.line = variant.line;
        item.is_pub = enumeration.is_pub;
        item.members = parse_payload_fields(variant.payload, enumeration.name + "." + variant.name);
        for (auto& field : item.members) field.line = variant.line;
        for (const auto& old : existing) {
            if (old.kind != "variant" || old.name != variant.name) continue;
            for (auto& field : item.members) {
                for (const auto& old_field : old.members) {
                    if (old_field.name != field.name) continue;
                    field.doc = old_field.doc;
                    field.deprecated = old_field.deprecated;
                    field.is_pub = old_field.is_pub;
                }
            }
        }
        enumeration.members.push_back(std::move(item));
    }
    // Retain variants that only existed in semantic data.
    for (const auto& old : existing) {
        if (old.kind != "variant") continue;
        const auto found = std::ranges::find(enumeration.members, old.name, &DocItem::name);
        if (found == enumeration.members.end()) enumeration.members.push_back(old);
    }
}

inline void add_snapshot(DocPackage& package, const Stage1Snapshot& snapshot, const PathResolver& resolver,
                         std::unordered_set<std::string>& remaining) {
    std::unordered_map<std::string, size_t> module_by_file;
    for (const auto& file : snapshot.files) {
        const auto path = resolver.resolve(file.path);
        if (path.empty() || !remaining.contains(path)) continue;
        auto found = std::ranges::find(package.modules, path, &DocModule::path);
        if (found == package.modules.end()) {
            DocModule module;
            module.path = path;
            module.package = file.package;
            module.name = module_display_name(path);
            module.module_doc = file.module_doc;
            module.imports = file.import_names;
            if (module.module_doc.empty()) module.module_doc = source_module_doc(read_file(path));
            package.modules.push_back(std::move(module));
            module_by_file[path] = package.modules.size() - 1;
        } else {
            if (!file.module_doc.empty()) found->module_doc = file.module_doc;
            if (!file.package.empty()) found->package = file.package;
            module_by_file[path] = static_cast<size_t>(found - package.modules.begin());
        }
    }
    for (const auto& symbol : snapshot.symbols) {
        const auto path = resolver.resolve(symbol.file);
        if (path.empty()) continue;
        const auto module_it = module_by_file.find(path);
        if (module_it == module_by_file.end()) continue;
        auto& module = package.modules[module_it->second];
        auto item = item_from_symbol(symbol);
        if (!item) continue;
        item->file = path;
        if (!item->deprecated.empty()) apply_source_deprecation(*item, read_file(path));
        if (is_nominal(*item) && item->owner.empty()) {
            if (item->kind == "enum") add_enum_source_variants(*item, read_file(path));
            module.items.push_back(std::move(*item));
        } else if (item->kind == "type" && item->owner.empty()) {
            module.items.push_back(std::move(*item));
        } else if (item->kind == "const" && item->owner.empty()) {
            module.items.push_back(std::move(*item));
        } else if (item->kind == "fn" && item->owner.empty()) {
            module.items.push_back(std::move(*item));
        }
    }
    for (const auto& symbol : snapshot.symbols) {
        const auto path = resolver.resolve(symbol.file);
        if (path.empty()) continue;
        const auto module_it = module_by_file.find(path);
        if (module_it == module_by_file.end()) continue;
        auto& module = package.modules[module_it->second];
        auto item = item_from_symbol(symbol);
        if (!item) continue;
        item->file = path;
        if (!item->deprecated.empty()) apply_source_deprecation(*item, read_file(path));
        if (item->kind == "impl") {
            item->owner.clear();
            add_impl_block(module, std::move(*item));
        } else if (item->kind == "fn" && !item->owner.empty()) {
            const auto target = owner_target(item->owner);
            auto* parent = find_nominal(module, target);
            if (!parent) continue;
            const bool trait_method = item->owner.find(" for ") != std::string::npos ||
                                      parent->kind == "trait";
            if (!trait_method && !item->is_pub) continue;
            if (item->name.starts_with("_")) continue;
            parent->methods.push_back(std::move(*item));
        } else if (item->kind == "type" && !item->owner.empty()) {
            auto* parent = find_nominal(module, owner_target(item->owner));
            if (parent && parent->kind == "trait") parent->members.push_back(std::move(*item));
        } else if (item->kind == "field") {
            const auto target = first_component(item->owner);
            auto* parent = find_nominal(module, target);
            if (!parent) continue;
            const auto variant_name = second_component(item->owner);
            if (!variant_name.empty() && parent->kind == "enum") {
                auto variant = std::ranges::find(parent->members, variant_name, &DocItem::name);
                if (variant == parent->members.end()) {
                    DocItem created;
                    created.kind = "variant";
                    created.name = variant_name;
                    created.owner = parent->name;
                    created.signature = variant_name;
                    created.is_pub = parent->is_pub;
                    parent->members.push_back(std::move(created));
                    variant = std::prev(parent->members.end());
                }
                bool replaced = false;
                for (auto& existing : variant->members) {
                    if (existing.name != item->name) continue;
                    existing = *item;
                    replaced = true;
                    break;
                }
                if (!replaced) variant->members.push_back(std::move(*item));
            } else if (parent->kind == "struct") {
                parent->members.push_back(std::move(*item));
            }
        } else if (item->kind == "variant" && item->owner.empty()) {
            // Future Stage-1 snapshots may emit variants directly.
            for (auto& parent : module.items) {
                if (parent.kind != "enum" || parent.name != item->owner) continue;
                parent.members.push_back(std::move(*item));
                break;
            }
        }
    }
    for (const auto& file : snapshot.files) {
        const auto path = resolver.resolve(file.path);
        if (!path.empty()) remaining.erase(path);
    }
}

inline void filter_public_items(DocModule& module) {
    std::erase_if(module.items, [](const DocItem& item) {
        return !is_public_top(item) && item.kind != "impl";
    });
    for (auto& item : module.items) {
        if (item.kind == "struct" || item.kind == "enum") {
            if (item.kind == "enum") {
                for (auto& variant : item.members) {
                    variant.is_pub = item.is_pub;
                }
            }
        } else if (item.kind == "trait") {
            for (auto& member : item.members) member.is_pub = item.is_pub;
            for (auto& method : item.methods) method.is_pub = item.is_pub;
        }
    }
}

inline void assign_module_names(DocPackage& package) {
    std::map<std::string, int> stem_counts;
    for (const auto& module : package.modules) ++stem_counts[module.name];
    std::set<std::string> used;
    for (auto& module : package.modules) {
        std::string candidate = module.name;
        if (stem_counts[module.name] > 1) {
            candidate = fs::path(module.path).lexically_relative(package.root).generic_string();
            if (starts_with(candidate, "../")) candidate = module.name;
            const auto extension = candidate.rfind(".keel");
            if (extension != std::string::npos) candidate.erase(extension);
            candidate = replace_all(candidate, "/", "-");
        }
        auto slug = sanitize_slug(candidate);
        std::string unique = slug;
        int suffix = 2;
        while (used.contains(unique)) unique = slug + "-" + std::to_string(suffix++);
        used.insert(unique);
        module.slug = unique;
    }
}

inline DocPackage build_package(const fs::path& input, const std::string& compiler_hint) {
    DocPackage package;
    std::error_code error;
    const auto absolute = fs::absolute(input, error);
    const bool is_directory = fs::is_directory(absolute, error);
    package.root = canonical_path(is_directory ? absolute : find_project_root(absolute));
    auto files = discover_keel_files(absolute, is_directory);
    if (files.empty()) return package;
    std::vector<std::string> allowed;
    allowed.reserve(files.size());
    for (auto& file : files) allowed.push_back(canonical_path(file));
    std::ranges::sort(allowed);
    std::ranges::stable_sort(files, [](const fs::path& left, const fs::path& right) {
        const auto rank = [](const fs::path& path) {
            const auto stem = path.stem().string();
            if (stem == "lib") return 0;
            if (stem == "main") return 1;
            return 2;
        };
        const auto left_rank = rank(left);
        const auto right_rank = rank(right);
        if (left_rank != right_rank) return left_rank < right_rank;
        return left.generic_string() < right.generic_string();
    });
    std::unordered_set<std::string> remaining(allowed.begin(), allowed.end());
#if KEEL_HOST_ONLY
    (void)compiler_hint;
    const std::string compiler;
#else
    const auto compiler = discover_compiler(compiler_hint);
#endif
    for (const auto& file : files) {
        const auto canonical = canonical_path(file);
        if (!remaining.contains(canonical)) continue;
        PathResolver resolver(package.root, file.parent_path(), allowed);
        if (auto snapshot = analyze_for_doc(canonical, compiler)) {
            add_snapshot(package, *snapshot, resolver, remaining);
            if (!remaining.contains(canonical)) continue;
        }
#if !KEEL_HOST_ONLY
        if (auto module = analyze_stage0_module(canonical)) {
            module->path = canonical;
            module->name = module_display_name(canonical);
            if (module->module_doc.empty()) module->module_doc = source_module_doc(read_file(canonical));
            package.modules.push_back(std::move(*module));
            remaining.erase(canonical);
        }
#endif
    }
    for (const auto& path : remaining) {
        DocModule module;
        module.path = path;
        module.name = module_display_name(path);
        module.module_doc = source_module_doc(read_file(path));
        package.modules.push_back(std::move(module));
    }
    std::ranges::stable_sort(package.modules, {}, [](const DocModule& module) { return module.path; });
    for (auto& module : package.modules) filter_public_items(module);
    assign_module_names(package);
    package.name = manifest_package_name(package.root);
    if (package.name.empty()) {
        for (const auto& module : package.modules) {
            if (!module.package.empty()) {
                package.name = module.package;
                break;
            }
        }
    }
    if (package.name.empty()) {
        package.name = fs::path(package.root).filename().string();
        if (package.name.empty()) package.name = "package";
    }
    for (const auto& module : package.modules) {
        if (!module.module_doc.empty()) {
            package.package_doc = module.module_doc;
            break;
        }
    }
    return package;
}

// ---------------------------------------------------------------------------
// JSON (bdoc) output
// ---------------------------------------------------------------------------

inline void write_json_deprecated(std::ostream& out, const DocItem& item) {
    if (item.deprecated.empty()) {
        out << "null";
        return;
    }
    if (!item.deprecated_since.empty() || !item.deprecated_note.empty() ||
        !item.deprecated_replace.empty()) {
        out << '{';
        bool first = true;
        const auto field = [&](std::string_view name, const std::string& value) {
            if (value.empty()) return;
            if (!first) out << ',';
            first = false;
            out << json_quote(name) << ':' << json_quote(value);
        };
        field("since", item.deprecated_since);
        field("note", item.deprecated_note);
        field("replace_with", item.deprecated_replace);
        out << '}';
        return;
    }
    const auto deprecated = std::string_view(item.deprecated);
    const auto text = trim_view(deprecated);
    if (starts_with(text, "since ")) {
        const auto rest = text.substr(6);
        const auto period = rest.find(". ");
        const auto since = period == std::string_view::npos ? rest : rest.substr(0, period);
        const auto note = period == std::string_view::npos ? std::string_view{} : rest.substr(period + 2);
        out << "{\"since\":" << json_quote(since);
        if (!note.empty()) out << ",\"note\":" << json_quote(note);
        out << '}';
    } else {
        out << "{\"note\":" << json_quote(text) << '}';
    }
}

inline void write_json_item(std::ostream& out, const DocItem& item) {
    out << "{\"kind\":" << json_quote(json_kind(item)) << ",\"name\":" << json_quote(item.name)
        << ",\"public\":" << (item.is_pub ? "true" : "false")
        << ",\"type\":" << json_quote(item.type) << ",\"signature\":" << json_quote(item.signature)
        << ",\"doc\":" << json_quote(item.doc) << ",\"file\":" << json_quote(item.file)
        << ",\"line\":" << item.line << ",\"col\":" << item.col
        << ",\"effect_mask\":" << effect_mask(item.effects) << ",\"effects\":[";
    for (size_t i = 0; i < item.effects.size(); ++i) {
        if (i) out << ',';
        out << json_quote(item.effects[i]);
    }
    out << "],\"deprecated\":";
    write_json_deprecated(out, item);
    out << ",\"members\":[";
    bool first = true;
    const auto write_member = [&](const DocItem& member) {
        if (!first) out << ',';
        first = false;
        write_json_item(out, member);
    };
    for (const auto& member : item.members) write_member(member);
    for (const auto& method : item.methods) write_member(method);
    for (const auto& impl : item.impls) write_member(impl);
    out << "]}";
}

inline std::string render_bdoc_json(const DocPackage& package) {
    std::ostringstream out;
    out << "{\"schema_major\":1,\"schema_minor\":0,\"kind\":\"bdoc\",\"payload\":{"
        << "\"package\":" << json_quote(package.name)
        << ",\"package_doc\":" << json_quote(package.package_doc)
        << ",\"symbols\":[";
    bool first = true;
    for (const auto& module : package.modules) {
        for (const auto& item : module.items) {
            if (!is_public_top(item)) continue;
            if (!first) out << ',';
            first = false;
            write_json_item(out, item);
        }
    }
    out << "],\"modules\":[";
    first = true;
    for (const auto& module : package.modules) {
        if (!first) out << ',';
        first = false;
        out << "{\"name\":" << json_quote(module.name) << ",\"slug\":" << json_quote(module.slug)
            << ",\"path\":" << json_quote(module.path) << ",\"package\":" << json_quote(module.package)
            << ",\"doc\":" << json_quote(module.module_doc) << ",\"symbols\":[";
        bool first_symbol = true;
        for (const auto& item : module.items) {
            if (!is_public_top(item)) continue;
            if (!first_symbol) out << ',';
            first_symbol = false;
            write_json_item(out, item);
        }
        out << "]}";
    }
    out << "]}}\n";
    return out.str();
}

// ---------------------------------------------------------------------------
// Markdown output
// ---------------------------------------------------------------------------

struct TypeRef {
    std::string slug;
    std::string kind;
    std::string anchor;
};

inline std::map<std::string, TypeRef> collect_types(const DocPackage& package) {
    std::map<std::string, TypeRef> types;
    for (const auto& module : package.modules) {
        for (const auto& item : module.items) {
            if (!is_public_top(item)) continue;
            if (item.kind != "struct" && item.kind != "enum" && item.kind != "trait" && item.kind != "type")
                continue;
            types.try_emplace(item.name, TypeRef{module.slug, item.kind, item_anchor(item)});
        }
    }
    return types;
}

inline std::string markdown_type(const std::string& type, const std::map<std::string, TypeRef>& types,
                                 const std::string& current_slug, bool link = true) {
    if (!link) return "`" + type + "`";
    const auto found = types.find(type);
    if (found == types.end()) return "`" + type + "`";
    const auto target = found->second.slug == current_slug
        ? "#" + found->second.anchor
        : found->second.slug + ".md#" + found->second.anchor;
    return "[" + type + "](" + target + ")";
}

inline std::string markdown_deprecated(const std::string& deprecated) {
    if (deprecated.empty()) return {};
    if (starts_with(deprecated, "since ")) {
        const auto period = deprecated.find(". ");
        if (period != std::string::npos) {
            return "> **Deprecated " + deprecated.substr(0, period) + ".** " + deprecated.substr(period + 2) + "\n\n";
        }
        return "> **Deprecated " + deprecated + ".**\n\n";
    }
    return "> **Deprecated.** " + deprecated + "\n\n";
}

inline void write_markdown_signature(std::ostream& out, const DocItem& item) {
    out << "```keel\n";
    for (const auto& effect : item.effects) out << '@' << effect << '\n';
    out << item.signature << "\n```\n\n";
}

inline void write_markdown_item(std::ostream& out, const DocItem& item, const std::string& current_slug,
                                const std::map<std::string, TypeRef>& types, int heading_level,
                                std::string_view parent = {}) {
    if (!item.is_pub && item.kind != "impl") return;
    const std::string heading(static_cast<size_t>(heading_level), '#');
    const auto anchor = item_anchor(item, parent);
    out << "<a id=\"" << anchor << "\"></a>\n";
    out << heading << ' ' << item.name << "\n\n";
    if (item.signature != item.name) {
        write_markdown_signature(out, item);
    }
    out << markdown_deprecated(item.deprecated);
    if (!item.doc.empty()) out << item.doc << "\n\n";
    if (item.kind == "struct" && !item.members.empty()) {
        out << "| Field | Type | Documentation |\n| --- | --- | --- |\n";
        for (const auto& field : item.members) {
            if (field.kind != "field") continue;
            out << "| `" << field.name << "` | " << markdown_type(field.type, types, current_slug)
                << " | " << replace_all(field.doc, "\n", " ") << " |\n";
        }
        out << '\n';
    }
    if (item.kind == "enum" && !item.members.empty()) {
        out << "**Variants**\n\n";
        for (const auto& variant : item.members) {
            if (variant.kind != "variant") continue;
            out << "- `" << variant.signature << "`";
            if (!variant.doc.empty()) out << " — " << replace_all(variant.doc, "\n", " ");
            out << '\n';
            for (const auto& field : variant.members) {
                if (field.kind != "field") continue;
                out << "  - `" << field.signature << "`";
                if (!field.doc.empty()) out << " — " << replace_all(field.doc, "\n", " ");
                out << '\n';
            }
        }
        out << '\n';
    }
    if (item.kind == "trait") {
        for (const auto& member : item.members) {
            if (member.kind != "type") continue;
            out << "- " << member.signature;
            if (!member.doc.empty()) out << " — " << replace_all(member.doc, "\n", " ");
            out << '\n';
        }
        if (!item.members.empty()) out << '\n';
    }
    if (!item.methods.empty()) {
        out << "**Methods**\n\n";
        for (const auto& method : item.methods) {
            write_markdown_item(out, method, current_slug, types, std::min(heading_level + 1, 6), item.name);
        }
    }
    if (!item.impls.empty()) {
        out << "**Implementations**\n\n";
        for (const auto& impl : item.impls) {
            out << "<a id=\"" << item_anchor(impl, item.name) << "\"></a>\n";
            out << "```keel\n" << impl.signature << "\n```\n\n";
            if (!impl.doc.empty()) out << impl.doc << "\n\n";
        }
    }
}

inline void write_markdown_contents(std::ostream& out, const DocModule& module,
                                    const std::vector<const DocItem*>& items) {
    if (items.empty()) return;
    out << "## Contents\n\n";
    const std::array<std::pair<std::string_view, std::string_view>, 6> groups{{
        {"struct", "Structs"}, {"enum", "Enums"}, {"trait", "Traits"},
        {"type", "Type aliases"}, {"const", "Constants"}, {"fn", "Functions"},
    }};
    for (const auto& [kind, title] : groups) {
        bool wrote_group = false;
        for (const auto* item : items) {
            if (item->kind != kind) continue;
            if (!wrote_group) {
                out << "- **" << title << "**\n";
                wrote_group = true;
            }
            out << "  - [" << item->name << "](#" << item_anchor(*item) << ")\n";
        }
    }
    out << '\n';
    (void)module;
}

inline std::vector<const DocItem*> public_items(const DocModule& module) {
    std::vector<const DocItem*> items;
    for (const auto& item : module.items) {
        if (is_public_top(item)) items.push_back(&item);
    }
    const auto rank = [](const DocItem& item) {
        if (item.kind == "struct") return 0;
        if (item.kind == "enum") return 1;
        if (item.kind == "trait") return 2;
        if (item.kind == "type") return 3;
        if (item.kind == "const") return 4;
        if (item.kind == "fn") return 5;
        return 6;
    };
    std::ranges::stable_sort(items, [&](const DocItem* left, const DocItem* right) {
        if (rank(*left) != rank(*right)) return rank(*left) < rank(*right);
        return left->name < right->name;
    });
    return items;
}

inline void write_markdown_items(std::ostream& out, const DocModule& module, int heading_level,
                                 const std::map<std::string, TypeRef>& types, bool include_contents) {
    const auto items = public_items(module);
    if (include_contents) write_markdown_contents(out, module, items);
    const std::array<std::pair<std::string_view, std::string_view>, 6> groups{{
        {"struct", "Structs"}, {"enum", "Enums"}, {"trait", "Traits"},
        {"type", "Type aliases"}, {"const", "Constants"}, {"fn", "Functions"},
    }};
    for (const auto& [kind, title] : groups) {
        std::vector<const DocItem*> group;
        for (const auto* item : items) {
            if (item->kind == kind) group.push_back(item);
        }
        if (group.empty()) continue;
        out << "**" << title << "**\n\n";
        for (const auto* item : group) {
            write_markdown_item(out, *item, module.slug, types, heading_level);
        }
    }
}

inline std::string render_markdown_module(const DocPackage& package, const DocModule& module,
                                          const std::map<std::string, TypeRef>& types, bool single_module) {
    std::ostringstream out;
    out << "# " << package.name;
    if (!single_module) out << " / " << module.name;
    out << "\n\n";
    if (!module.module_doc.empty()) out << module.module_doc << "\n\n";
    if (!module.imports.empty()) {
        out << "**Imports:** ";
        for (size_t i = 0; i < module.imports.size(); ++i) {
            if (i) out << ", ";
            out << '`' << module.imports[i] << '`';
        }
        out << "\n\n";
    }
    write_markdown_items(out, module, 2, types, true);
    return out.str();
}

inline std::string render_markdown_aggregate(const DocPackage& package) {
    const auto types = collect_types(package);
    std::ostringstream out;
    out << "# " << package.name << "\n\n";
    if (!package.package_doc.empty()) out << package.package_doc << "\n\n";
    if (package.modules.size() == 1) {
        write_markdown_items(out, package.modules.front(), 2, types, true);
        return out.str();
    }
    out << "## Modules\n\n";
    for (const auto& module : package.modules) {
        out << "- [" << module.name << "](#module-" << module.slug << ")";
        if (!module.module_doc.empty()) {
            auto summary = module.module_doc.substr(0, module.module_doc.find('\n'));
            out << " — " << summary;
        }
        out << '\n';
    }
    out << '\n';
    for (const auto& module : package.modules) {
        out << "<a id=\"module-" << module.slug << "\"></a>\n";
        out << "## Module " << module.name << "\n\n";
        if (!module.module_doc.empty()) out << module.module_doc << "\n\n";
        write_markdown_items(out, module, 3, types, true);
    }
    return out.str();
}

inline std::string render_markdown_index(const DocPackage& package) {
    std::ostringstream out;
    out << "# " << package.name << "\n\n";
    if (!package.package_doc.empty()) out << package.package_doc << "\n\n";
    out << "## Modules\n\n";
    for (const auto& module : package.modules) {
        out << "- [" << module.name << "](" << module.slug << ".md)";
        if (!module.module_doc.empty()) {
            auto summary = module.module_doc.substr(0, module.module_doc.find('\n'));
            out << " — " << summary;
        }
        out << '\n';
    }
    return out.str();
}

// ---------------------------------------------------------------------------
// HTML output
// ---------------------------------------------------------------------------

inline bool keyword_token(std::string_view text) {
    static const std::set<std::string_view> keywords{
        "fn", "pub", "struct", "enum", "trait", "impl", "type", "const", "let", "mut", "move",
        "self", "Self", "extern", "comptime", "gen", "for", "where", "dyn", "ref", "own",
        "return", "if", "else", "match", "while", "test",
    };
    return keywords.contains(text);
}

inline bool primitive_token(std::string_view text) {
    static const std::set<std::string_view> primitives{
        "i8", "i16", "i32", "i64", "u8", "u16", "u32", "u64", "usize", "isize",
        "f32", "f64", "bool", "void", "String", "Bytes",
    };
    return primitives.contains(text);
}

inline std::string type_href(const std::map<std::string, TypeRef>& types, const std::string& current_slug,
                             const std::string& name) {
    const auto found = types.find(name);
    if (found == types.end()) return {};
    return found->second.slug == current_slug
        ? "#" + found->second.anchor
        : found->second.slug + ".html#" + found->second.anchor;
}

inline std::string signature_html(std::string_view signature, const std::map<std::string, TypeRef>& types,
                                  const std::string& current_slug) {
    std::string out;
    size_t pos = 0;
    while (pos < signature.size()) {
        const char ch = signature[pos];
        if (is_ident_start(ch)) {
            const auto start = pos;
            while (pos < signature.size() && is_ident_char(signature[pos])) ++pos;
            const auto token = signature.substr(start, pos - start);
            if (keyword_token(token)) {
                out += "<span class=\"kw\">" + html_escape(token) + "</span>";
            } else if (primitive_token(token)) {
                out += "<span class=\"ty\">" + html_escape(token) + "</span>";
            } else if (const auto href = type_href(types, current_slug, std::string(token)); !href.empty()) {
                out += "<a class=\"type-link\" href=\"" + html_escape(href) + "\">" + html_escape(token) + "</a>";
            } else {
                out += html_escape(token);
            }
            continue;
        }
        if (ch == '"' || ch == '\'') {
            const auto start = pos;
            pos = skip_quoted(signature, pos);
            out += "<span class=\"str\">" + html_escape(signature.substr(start, pos - start)) + "</span>";
            continue;
        }
        if (ch == '@') {
            const auto start = pos++;
            while (pos < signature.size() && is_ident_char(signature[pos])) ++pos;
            out += "<span class=\"effect\">" + html_escape(signature.substr(start, pos - start)) + "</span>";
            continue;
        }
        if (std::isdigit(static_cast<unsigned char>(ch))) {
            const auto start = pos;
            while (pos < signature.size() &&
                   (std::isalnum(static_cast<unsigned char>(signature[pos])) || signature[pos] == '_' ||
                    signature[pos] == '.'))
                ++pos;
            out += "<span class=\"num\">" + html_escape(signature.substr(start, pos - start)) + "</span>";
            continue;
        }
        if (ch == '&') {
            out += "&amp;";
            ++pos;
            continue;
        }
        out += html_escape(signature.substr(pos, 1));
        ++pos;
    }
    return out;
}

inline std::string inline_doc_markup(std::string_view text) {
    std::string escaped = html_escape(text);
    std::string out;
    bool code = false;
    for (size_t i = 0; i < escaped.size(); ++i) {
        if (escaped[i] == '`') {
            out += code ? "</code>" : "<code>";
            code = !code;
        } else {
            out += escaped[i];
        }
    }
    if (code) out += "</code>";
    return out;
}

inline std::string render_doc_html(std::string_view doc) {
    std::ostringstream out;
    std::vector<std::string> paragraph;
    std::vector<std::string> code;
    bool in_code = false;
    const auto flush_paragraph = [&] {
        if (paragraph.empty()) return;
        std::string text;
        for (size_t i = 0; i < paragraph.size(); ++i) {
            if (i) text += '\n';
            text += paragraph[i];
        }
        const auto trimmed = trim_view(text);
        if (!trimmed.empty()) {
            if (trimmed.starts_with("### ")) out << "<h4>" << inline_doc_markup(trimmed.substr(4)) << "</h4>\n";
            else if (trimmed.starts_with("## ")) out << "<h3>" << inline_doc_markup(trimmed.substr(3)) << "</h3>\n";
            else if (trimmed.starts_with("# ")) out << "<h3>" << inline_doc_markup(trimmed.substr(2)) << "</h3>\n";
            else if (std::ranges::all_of(paragraph, [](const std::string& line) {
                         return trim_view(line).empty() || trim_view(line).starts_with("- ");
                     })) {
                out << "<ul>\n";
                for (const auto& line : paragraph) {
                    const auto item = trim_view(line);
                    if (item.empty()) continue;
                    out << "<li>" << inline_doc_markup(item.substr(2)) << "</li>\n";
                }
                out << "</ul>\n";
            } else {
                out << "<p>";
                for (size_t i = 0; i < paragraph.size(); ++i) {
                    if (i) out << "<br>\n";
                    out << inline_doc_markup(paragraph[i]);
                }
                out << "</p>\n";
            }
        }
        paragraph.clear();
    };
    for (const auto& line : split_lines(doc)) {
        const auto view = trim_view(line);
        if (starts_with(view, "```")) {
            if (!in_code) {
                flush_paragraph();
                in_code = true;
            } else {
                out << "<pre class=\"doc-code\"><code>";
                for (size_t i = 0; i < code.size(); ++i) {
                    if (i) out << '\n';
                    out << html_escape(code[i]);
                }
                out << "</code></pre>\n";
                code.clear();
                in_code = false;
            }
            continue;
        }
        if (in_code) {
            code.push_back(line);
            continue;
        }
        if (view.empty()) flush_paragraph();
        else paragraph.push_back(line);
    }
    if (in_code) {
        out << "<pre class=\"doc-code\"><code>";
        for (size_t i = 0; i < code.size(); ++i) {
            if (i) out << '\n';
            out << html_escape(code[i]);
        }
        out << "</code></pre>\n";
    } else {
        flush_paragraph();
    }
    return out.str();
}

inline std::string html_sidebar(const DocPackage& package, const std::string& current_slug) {
    std::ostringstream out;
    out << "<aside class=\"sidebar\">\n"
        << "<a class=\"brand\" href=\"index.html\">" << html_escape(package.name) << "</a>\n"
        << "<div class=\"search\"><input id=\"search\" type=\"search\" placeholder=\"Search symbols…\" "
           "autocomplete=\"off\" aria-label=\"Search symbols\"></div>\n"
        << "<div id=\"search-results\" class=\"search-results\" hidden></div>\n"
        << "<nav class=\"modules\" aria-label=\"Modules\"><div class=\"nav-title\">Modules</div>\n";
    for (const auto& module : package.modules) {
        out << "<a href=\"" << html_escape(module.slug) << ".html\"";
        if (module.slug == current_slug) out << " class=\"current\"";
        out << ">" << html_escape(module.name) << "</a>\n";
    }
    out << "</nav>\n</aside>\n";
    return out.str();
}

inline std::string html_shell(const DocPackage& package, const std::string& title, const std::string& current_slug,
                              const std::string& main) {
    std::ostringstream out;
    out << "<!doctype html>\n<html lang=\"en\">\n<head>\n<meta charset=\"utf-8\">\n"
        << "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
        << "<title>" << html_escape(title) << "</title>\n"
        << "<link rel=\"stylesheet\" href=\"style.css\">\n</head>\n<body>\n"
        << "<div class=\"layout\">\n" << html_sidebar(package, current_slug)
        << "<main>\n" << main << "</main>\n</div>\n"
        << "<script src=\"search.js\"></script>\n</body>\n</html>\n";
    return out.str();
}

inline std::string html_signature_block(const DocItem& item, const std::map<std::string, TypeRef>& types,
                                        const std::string& current_slug) {
    std::ostringstream out;
    out << "<pre class=\"signature\"><code>";
    for (const auto& effect : item.effects) {
        out << "<span class=\"effect\">@" << html_escape(effect) << "</span>\n";
    }
    out << signature_html(item.signature, types, current_slug) << "</code></pre>\n";
    return out.str();
}

inline void write_html_item(std::ostream& out, const DocItem& item, const std::string& current_slug,
                            const std::map<std::string, TypeRef>& types, int heading_level,
                            std::string_view parent = {}) {
    if (!item.is_pub && item.kind != "impl") return;
    const auto anchor = item_anchor(item, parent);
    const std::string tag = heading_level <= 2 ? "h2" : "h3";
    out << "<article class=\"item " << html_escape(item.kind) << "\" id=\"" << html_escape(anchor) << "\">\n"
        << '<' << tag << '>' << html_escape(item.name) << " <span class=\"kind\">" << html_escape(item.kind)
        << "</span></" << tag << ">\n";
    if (item.signature != item.name) out << html_signature_block(item, types, current_slug);
    if (!item.deprecated.empty()) {
        out << "<aside class=\"deprecated\"><strong>Deprecated.</strong> "
            << inline_doc_markup(item.deprecated) << "</aside>\n";
    }
    if (!item.doc.empty()) out << "<div class=\"doc\">" << render_doc_html(item.doc) << "</div>\n";
    if (item.kind == "struct" && !item.members.empty()) {
        out << "<h4>Fields</h4>\n<table><thead><tr><th>Field</th><th>Type</th><th>Documentation</th></tr></thead>"
               "<tbody>\n";
        for (const auto& field : item.members) {
            if (field.kind != "field") continue;
            out << "<tr><td><code>" << html_escape(field.name) << "</code></td><td>";
            const auto href = type_href(types, current_slug, field.type);
            if (href.empty()) out << "<code>" << html_escape(field.type) << "</code>";
            else out << "<a class=\"type-link\" href=\"" << html_escape(href) << "\">"
                     << html_escape(field.type) << "</a>";
            out << "</td><td>" << render_doc_html(field.doc) << "</td></tr>\n";
        }
        out << "</tbody></table>\n";
    }
    if (item.kind == "enum" && !item.members.empty()) {
        out << "<h4>Variants</h4>\n<div class=\"variants\">\n";
        for (const auto& variant : item.members) {
            if (variant.kind != "variant") continue;
            out << "<div class=\"variant\" id=\"" << html_escape(item_anchor(variant, item.name)) << "\">"
                << "<code class=\"variant-name\">" << html_escape(variant.signature) << "</code>";
            if (!variant.doc.empty()) out << "<div class=\"doc\">" << render_doc_html(variant.doc) << "</div>";
            if (!variant.members.empty()) {
                out << "<ul class=\"payload\">";
                for (const auto& field : variant.members) {
                    out << "<li><code>" << html_escape(field.signature) << "</code>";
                    if (!field.doc.empty()) out << " — " << inline_doc_markup(field.doc);
                    out << "</li>";
                }
                out << "</ul>";
            }
            out << "</div>\n";
        }
        out << "</div>\n";
    }
    if (item.kind == "trait" && !item.members.empty()) {
        out << "<h4>Associated types</h4>\n<ul class=\"associated\">\n";
        for (const auto& member : item.members) {
            if (member.kind != "type") continue;
            out << "<li><code>" << html_escape(member.signature) << "</code>";
            if (!member.doc.empty()) out << " — " << inline_doc_markup(member.doc);
            out << "</li>\n";
        }
        out << "</ul>\n";
    }
    if (!item.methods.empty()) {
        out << "<h4>Methods</h4>\n<div class=\"methods\">\n";
        for (const auto& method : item.methods) write_html_item(out, method, current_slug, types, 3, item.name);
        out << "</div>\n";
    }
    if (!item.impls.empty()) {
        out << "<h4>Implementations</h4>\n<div class=\"impls\">\n";
        for (const auto& impl : item.impls) {
            out << "<div class=\"impl\" id=\"" << html_escape(item_anchor(impl, item.name)) << "\">"
                << "<pre class=\"signature\"><code>" << signature_html(impl.signature, types, current_slug)
                << "</code></pre>";
            if (!impl.doc.empty()) out << "<div class=\"doc\">" << render_doc_html(impl.doc) << "</div>";
            out << "</div>\n";
        }
        out << "</div>\n";
    }
    out << "</article>\n";
}

inline std::string render_module_html(const DocPackage& package, const DocModule& module,
                                      const std::map<std::string, TypeRef>& types) {
    std::ostringstream main;
    main << "<div class=\"breadcrumb\"><a href=\"index.html\">" << html_escape(package.name)
         << "</a><span>/</span><span>" << html_escape(module.name) << "</span></div>\n"
         << "<header class=\"module-header\"><h1>" << html_escape(module.name) << "</h1>\n";
    if (!module.package.empty()) main << "<div class=\"package\">" << html_escape(module.package) << "</div>\n";
    if (!module.module_doc.empty()) main << "<div class=\"doc lead\">" << render_doc_html(module.module_doc) << "</div>\n";
    if (!module.imports.empty()) {
        main << "<div class=\"imports\"><span>Imports</span>";
        for (const auto& import : module.imports) main << "<code>" << html_escape(import) << "</code>";
        main << "</div>\n";
    }
    main << "</header>\n";
    const auto items = public_items(module);
    const std::array<std::pair<std::string_view, std::string_view>, 6> groups{{
        {"struct", "Structs"}, {"enum", "Enums"}, {"trait", "Traits"},
        {"type", "Type aliases"}, {"const", "Constants"}, {"fn", "Functions"},
    }};
    for (const auto& [kind, title] : groups) {
        std::vector<const DocItem*> group;
        for (const auto* item : items) if (item->kind == kind) group.push_back(item);
        if (group.empty()) continue;
        main << "<section class=\"group\"><h2 class=\"group-title\">" << title << "</h2>\n";
        for (const auto* item : group) write_html_item(main, *item, module.slug, types, 2);
        main << "</section>\n";
    }
    const bool has_orphans = std::ranges::any_of(module.items, [](const DocItem& item) { return item.kind == "impl"; });
    if (has_orphans) {
        main << "<section class=\"group\"><h2 class=\"group-title\">Implementations</h2>\n";
        for (const auto& item : module.items) {
            if (item.kind == "impl") write_html_item(main, item, module.slug, types, 2);
        }
        main << "</section>\n";
    }
    return html_shell(package, package.name + " · " + module.name, module.slug, main.str());
}

inline std::string render_index_html(const DocPackage& package) {
    std::ostringstream main;
    main << "<header class=\"hero\"><div class=\"eyebrow\">Keel package</div><h1>"
         << html_escape(package.name) << "</h1>\n";
    if (!package.package_doc.empty()) main << "<div class=\"doc lead\">" << render_doc_html(package.package_doc) << "</div>\n";
    main << "</header>\n<section class=\"module-grid\">\n";
    for (const auto& module : package.modules) {
        main << "<a class=\"module-card\" href=\"" << html_escape(module.slug) << ".html\"><div class=\"module-card-head\">"
             << "<span class=\"module-name\">" << html_escape(module.name) << "</span>"
             << "<span class=\"module-package\">" << html_escape(module.package) << "</span></div>\n";
        if (!module.module_doc.empty()) main << "<div class=\"doc\">" << render_doc_html(module.module_doc) << "</div>";
        main << "</a>\n";
    }
    main << "</section>\n";
    return html_shell(package, package.name + " documentation", "", main.str());
}

struct SearchEntry {
    std::string name;
    std::string kind;
    std::string module;
    std::string url;
    std::string signature;
    std::string doc;
};

inline void collect_search_entries(const DocItem& item, const DocModule& module,
                                   const std::string& anchor_parent, std::vector<SearchEntry>& entries) {
    if (!item.is_pub && item.kind != "impl") return;
    SearchEntry entry;
    entry.name = item.name;
    entry.kind = item.kind;
    entry.module = module.name;
    entry.url = module.slug + ".html#" + item_anchor(item, anchor_parent);
    entry.signature = item.signature;
    entry.doc = item.doc;
    entries.push_back(std::move(entry));
    for (const auto& member : item.members)
        collect_search_entries(member, module, item.name, entries);
    for (const auto& method : item.methods)
        collect_search_entries(method, module, item.name, entries);
    for (const auto& impl : item.impls)
        collect_search_entries(impl, module, item.name, entries);
}

inline std::string render_search_json(const DocPackage& package) {
    std::vector<SearchEntry> entries;
    for (const auto& module : package.modules) {
        for (const auto& item : module.items) {
            if (!is_public_top(item)) continue;
            collect_search_entries(item, module, {}, entries);
        }
    }
    std::ranges::stable_sort(entries, [](const SearchEntry& left, const SearchEntry& right) {
        if (left.name != right.name) return left.name < right.name;
        return left.url < right.url;
    });
    std::ostringstream out;
    out << '[';
    for (size_t i = 0; i < entries.size(); ++i) {
        if (i) out << ',';
        const auto& entry = entries[i];
        out << "{\"name\":" << json_quote(entry.name) << ",\"kind\":" << json_quote(entry.kind)
            << ",\"module\":" << json_quote(entry.module) << ",\"url\":" << json_quote(entry.url)
            << ",\"signature\":" << json_quote(entry.signature) << ",\"doc\":" << json_quote(entry.doc) << '}';
    }
    out << "]\n";
    return out.str();
}

inline constexpr std::string_view kDocStyle = R"CSS(:root {
  --bg: #f7f5ef;
  --surface: #fffdf8;
  --surface-2: #efebe1;
  --ink: #1d2528;
  --muted: #657176;
  --line: #d9d2c6;
  --accent: #0f766e;
  --accent-soft: #d7efe9;
  --warn: #9a3412;
  --warn-soft: #ffedd5;
  --code: #102a2f;
  --code-ink: #d9f3ec;
  --radius: 12px;
  --shadow: 0 8px 30px rgba(30, 35, 36, .08);
}
* { box-sizing: border-box; }
html { scroll-behavior: smooth; }
body {
  margin: 0; background: var(--bg); color: var(--ink);
  font: 15px/1.65 ui-serif, Georgia, "Times New Roman", serif;
}
code, pre, input, .kind, .package, .module-name, .module-package, .eyebrow, .nav-title {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}
.layout { display: grid; grid-template-columns: 250px minmax(0, 1fr); min-height: 100vh; }
.sidebar {
  position: sticky; top: 0; align-self: start; height: 100vh; overflow: auto;
  padding: 24px 18px; border-right: 1px solid var(--line); background: var(--surface-2);
}
.brand { display: block; color: var(--ink); text-decoration: none; font-weight: 700; font-size: 20px; margin-bottom: 20px; }
.search input {
  width: 100%; padding: 9px 11px; border: 1px solid var(--line); border-radius: 9px;
  background: var(--surface); color: var(--ink); outline: none;
}
.search input:focus { border-color: var(--accent); box-shadow: 0 0 0 3px var(--accent-soft); }
.search-results {
  margin-top: 10px; border: 1px solid var(--line); border-radius: 10px;
  background: var(--surface); box-shadow: var(--shadow); overflow: hidden;
}
.search-results a {
  display: block; padding: 9px 11px; color: inherit; text-decoration: none; border-bottom: 1px solid var(--line);
}
.search-results a:last-child { border-bottom: 0; }
.search-results a:hover, .search-results a:focus { background: var(--accent-soft); }
.search-hit-kind { color: var(--muted); font-size: 11px; margin-left: 6px; }
.search-hit-doc { color: var(--muted); font-size: 12px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.modules { margin-top: 26px; }
.nav-title { color: var(--muted); text-transform: uppercase; letter-spacing: .09em; font-size: 11px; margin-bottom: 8px; }
.modules a { display: block; padding: 6px 9px; border-radius: 7px; color: var(--muted); text-decoration: none; }
.modules a:hover { color: var(--ink); background: var(--surface); }
.modules a.current { color: var(--accent); background: var(--surface); font-weight: 700; }
main { padding: 42px clamp(22px, 5vw, 74px) 90px; max-width: 1080px; width: 100%; }
h1, h2, h3, h4 { line-height: 1.2; font-family: ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }
h1 { font-size: clamp(34px, 5vw, 54px); margin: 0 0 10px; letter-spacing: -.03em; }
h2 { font-size: 28px; margin: 0 0 14px; }
h3 { font-size: 20px; margin: 0 0 12px; }
h4 { font-size: 13px; text-transform: uppercase; letter-spacing: .08em; color: var(--muted); margin: 26px 0 10px; }
.eyebrow { color: var(--accent); text-transform: uppercase; letter-spacing: .14em; font-size: 11px; }
.package { color: var(--muted); margin-top: -2px; }
.breadcrumb { display: flex; gap: 8px; color: var(--muted); font-size: 13px; margin-bottom: 28px; }
.breadcrumb a { color: var(--accent); text-decoration: none; }
.module-header { padding-bottom: 26px; border-bottom: 1px solid var(--line); margin-bottom: 16px; }
.lead { font-size: 17px; max-width: 74ch; }
.imports { margin-top: 16px; display: flex; flex-wrap: wrap; gap: 7px; align-items: center; color: var(--muted); font-size: 12px; }
.imports code { background: var(--surface); border: 1px solid var(--line); border-radius: 999px; padding: 2px 8px; }
.group { margin-top: 40px; }
.group-title { border-bottom: 1px solid var(--line); padding-bottom: 8px; }
.item { padding: 24px 0 30px; border-bottom: 1px solid var(--line); scroll-margin-top: 24px; }
.item:last-child { border-bottom: 0; }
.item h2, .item h3 { display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap; }
.item h3 { font-size: 18px; }
.kind { font-size: 10px; text-transform: uppercase; letter-spacing: .1em; color: var(--accent); background: var(--accent-soft); border-radius: 999px; padding: 2px 7px; vertical-align: middle; }
.signature {
  margin: 0 0 16px; padding: 15px 17px; border-radius: var(--radius); overflow: auto;
  background: var(--code); color: var(--code-ink); box-shadow: var(--shadow);
}
.signature code { white-space: pre; }
.signature .kw { color: #7dd3fc; }
.signature .ty { color: #fbbf24; }
.signature .str { color: #86efac; }
.signature .num { color: #fca5a5; }
.signature .effect { color: #c4b5fd; }
.type-link { color: var(--accent); text-decoration: underline; text-decoration-thickness: 1px; text-underline-offset: 2px; }
.signature .type-link { color: #5eead4; }
.deprecated { background: var(--warn-soft); color: var(--warn); border-left: 4px solid var(--warn); padding: 10px 13px; border-radius: 6px; margin: 0 0 16px; font-size: 14px; }
.doc p { margin: 0 0 12px; }
.doc ul { margin: 0 0 12px; padding-left: 22px; }
.doc-code { background: var(--code); color: var(--code-ink); border-radius: 8px; padding: 12px 14px; overflow: auto; }
table { width: 100%; border-collapse: collapse; font-size: 14px; background: var(--surface); border: 1px solid var(--line); border-radius: var(--radius); overflow: hidden; }
th, td { text-align: left; padding: 9px 11px; border-bottom: 1px solid var(--line); vertical-align: top; }
th { background: var(--surface-2); font-size: 12px; color: var(--muted); }
tr:last-child td { border-bottom: 0; }
.variants, .methods, .impls { display: grid; gap: 14px; }
.variant, .method, .impl { padding-left: 14px; border-left: 3px solid var(--accent-soft); scroll-margin-top: 20px; }
.variant-name { font-weight: 700; }
.payload { margin: 8px 0 0; }
.method .signature, .impl .signature { margin-bottom: 10px; }
.module-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 16px; margin-top: 26px; }
.module-card { display: block; padding: 18px; background: var(--surface); border: 1px solid var(--line); border-radius: var(--radius); color: inherit; text-decoration: none; box-shadow: var(--shadow); }
.module-card:hover { border-color: var(--accent); }
.module-card-head { display: flex; justify-content: space-between; gap: 10px; margin-bottom: 8px; }
.module-name { font-weight: 700; }
.module-package { color: var(--muted); font-size: 11px; }
@media (max-width: 780px) {
  .layout { display: block; }
  .sidebar { position: static; height: auto; border-right: 0; border-bottom: 1px solid var(--line); }
  .modules { display: flex; flex-wrap: wrap; gap: 4px; }
  main { padding: 28px 18px 60px; }
}
)CSS";

inline constexpr std::string_view kDocScript = R"JS(() => {
  const input = document.getElementById('search');
  const results = document.getElementById('search-results');
  if (!input || !results) return;
  let entries = [];
  let loading = fetch('search-index.json')
    .then(response => response.ok ? response.json() : [])
    .then(data => { entries = Array.isArray(data) ? data : []; })
    .catch(() => { entries = []; });
  const clear = () => { results.replaceChildren(); results.hidden = true; };
  const score = (entry, query) => {
    const name = entry.name.toLowerCase();
    const signature = (entry.signature || '').toLowerCase();
    const doc = (entry.doc || '').toLowerCase();
    if (name === query) return 100;
    if (name.startsWith(query)) return 80;
    if (name.includes(query)) return 60;
    if (signature.includes(query)) return 30;
    if (doc.includes(query)) return 10;
    return 0;
  };
  const render = async () => {
    await loading;
    const query = input.value.trim().toLowerCase();
    if (!query) return clear();
    const matches = entries.map(entry => ({ entry, score: score(entry, query) }))
      .filter(hit => hit.score > 0)
      .sort((a, b) => b.score - a.score || a.entry.name.localeCompare(b.entry.name))
      .slice(0, 12);
    results.replaceChildren();
    if (!matches.length) {
      const empty = document.createElement('div');
      empty.className = 'search-hit-doc';
      empty.textContent = 'No matching symbols';
      results.append(empty);
      results.hidden = false;
      return;
    }
    for (const { entry } of matches) {
      const link = document.createElement('a');
      link.href = entry.url;
      const name = document.createElement('span');
      name.textContent = entry.name;
      const kind = document.createElement('span');
      kind.className = 'search-hit-kind';
      kind.textContent = entry.kind + ' · ' + entry.module;
      link.append(name, kind);
      if (entry.doc) {
        const doc = document.createElement('div');
        doc.className = 'search-hit-doc';
        doc.textContent = entry.doc.replace(/\s+/g, ' ');
        link.append(doc);
      }
      results.append(link);
    }
    results.hidden = false;
  };
  input.addEventListener('input', render);
  input.addEventListener('focus', render);
  document.addEventListener('keydown', event => {
    if (event.key === '/' && document.activeElement !== input) {
      event.preventDefault();
      input.focus();
    }
    if (event.key === 'Escape') { input.value = ''; clear(); input.blur(); }
  });
})();
)JS";

inline bool write_html_site(const DocPackage& package, const fs::path& output) {
    std::error_code error;
    fs::create_directories(output, error);
    const auto types = collect_types(package);
    if (!write_file(output / "style.css", kDocStyle)) return false;
    if (!write_file(output / "search.js", kDocScript)) return false;
    if (!write_file(output / "search-index.json", render_search_json(package))) return false;
    if (!write_file(output / "index.html", render_index_html(package))) return false;
    for (const auto& module : package.modules) {
        if (!write_file(output / (module.slug + ".html"), render_module_html(package, module, types))) return false;
    }
    return true;
}

// ---------------------------------------------------------------------------
// Doc-test runner
// ---------------------------------------------------------------------------

enum class DocTestMode { Run, NoRun, CompileFail, Ignore };

struct DocTest {
    fs::path file;
    int line = 0;
    std::string code;
    DocTestMode mode = DocTestMode::Run;
};

inline std::string dedent(std::string_view code) {
    const auto lines = split_lines(code);
    size_t indent = std::string::npos;
    for (const auto& line : lines) {
        if (trim_view(line).empty()) continue;
        size_t spaces = 0;
        while (spaces < line.size() && (line[spaces] == ' ' || line[spaces] == '\t')) ++spaces;
        indent = std::min(indent, spaces);
    }
    if (indent == std::string::npos || indent == 0) return std::string(code);
    std::string result;
    for (size_t i = 0; i < lines.size(); ++i) {
        const auto& line = lines[i];
        const auto begin = std::min(indent, line.size());
        result += line.substr(begin);
        if (i + 1 < lines.size()) result += '\n';
    }
    return result;
}

inline std::vector<DocTest> scan_doc_tests(std::string_view source, const fs::path& path) {
    std::vector<DocTest> tests;
    bool in_fence = false;
    bool supported = false;
    std::size_t fence_ticks = 0;
    int start_line = 0;
    DocTestMode mode = DocTestMode::Run;
    std::vector<std::string> code;
    const auto flush = [&] {
        if (in_fence && supported) {
            DocTest test;
            test.file = path;
            test.line = start_line;
            test.mode = mode;
            std::string joined;
            for (size_t i = 0; i < code.size(); ++i) {
                if (i) joined += '\n';
                joined += code[i];
            }
            test.code = dedent(joined);
            tests.push_back(std::move(test));
        }
        in_fence = false;
        supported = false;
        fence_ticks = 0;
        code.clear();
    };
    int line_number = 0;
    for (const auto& line : split_lines(source)) {
        ++line_number;
        const auto view = trim_view(line);
        const bool doc_line = starts_with(view, "//!") || starts_with(view, "///");
        if (!doc_line) {
            if (in_fence) flush();
            continue;
        }
        auto text = view;
        text.remove_prefix(3);
        if (starts_with(text, " ")) text.remove_prefix(1);
        if (!in_fence && starts_with(text, "```")) {
            fence_ticks = 0;
            while (fence_ticks < text.size() && text[fence_ticks] == '`') ++fence_ticks;
            in_fence = true;
            start_line = line_number;
            code.clear();
            std::string info = trim(text.substr(fence_ticks));
            std::vector<std::string> parts;
            for (std::size_t start = 0; start < info.size();) {
                while (start < info.size() &&
                       (std::isspace(static_cast<unsigned char>(info[start])) || info[start] == ',')) ++start;
                const auto end = info.find_first_of(", \t", start);
                if (end == start) break;
                parts.push_back(lower(info.substr(start, end == std::string::npos
                                                           ? std::string::npos : end - start)));
                start = end == std::string::npos ? info.size() : end;
            }
            const auto flag = [](std::string_view value) {
                return value == "ignore" || value == "no_run" || value == "compile_fail";
            };
            supported = true;
            bool language_seen = false;
            mode = DocTestMode::Run;
            for (const auto& part : parts) {
                if (!flag(part) && !language_seen) {
                    language_seen = true;
                    supported = part.empty() || part == "keel";
                    continue;
                }
                if (part == "ignore") mode = DocTestMode::Ignore;
                else if (part == "ignore") mode = DocTestMode::Ignore;
                else if (part == "no_run" && mode != DocTestMode::Ignore) mode = DocTestMode::NoRun;
                else if (part == "compile_fail" && mode != DocTestMode::Ignore) mode = DocTestMode::CompileFail;
            }
            continue;
        }
        if (in_fence && starts_with(text, "```")) {
            std::size_t ticks = 0;
            while (ticks < text.size() && text[ticks] == '`') ++ticks;
            if (ticks == fence_ticks && trim_view(text.substr(ticks)).empty()) {
                flush();
                continue;
            }
        }
        if (in_fence && supported) code.emplace_back(text);
    }
    if (in_fence) flush();
    return tests;
}

inline bool contains_fn_main(std::string_view code) {
    for (size_t pos = 0; pos < code.size();) {
        if (code[pos] == '"' || code[pos] == '\'') {
            pos = skip_quoted(code, pos);
            continue;
        }
        if (code.substr(pos, 2) == "//" || code.substr(pos, 2) == "/*") {
            pos = skip_space_and_comments(code, pos);
            continue;
        }
        if (!is_ident_start(code[pos])) {
            ++pos;
            continue;
        }
        const auto begin = pos++;
        while (pos < code.size() && is_ident_char(code[pos])) ++pos;
        if (code.substr(begin, pos - begin) != "fn") continue;
        auto after = skip_space_and_comments(code, pos);
        if (code.substr(after, 4) == "main" &&
            (after + 4 >= code.size() || !is_ident_char(code[after + 4])))
            return true;
    }
    return false;
}

inline std::size_t delimiter_delta(std::string_view line) {
    std::size_t depth = 0;
    char quote = '\0';
    for (std::size_t i = 0; i < line.size(); ++i) {
        const char ch = line[i];
        if (quote != '\0') {
            if (ch == '\\') ++i;
            else if (ch == quote) quote = '\0';
            continue;
        }
        if (ch == '"' || ch == '\'') {
            quote = ch;
        } else if (ch == '/' && i + 1 < line.size() && line[i + 1] == '/') {
            break;
        } else if (ch == '(' || ch == '[' || ch == '{') {
            ++depth;
        } else if (ch == ')' || ch == ']' || ch == '}') {
            if (depth > 0) --depth;
        }
    }
    return depth;
}

inline bool doc_test_declaration(std::string_view line) {
    auto view = trim_view(line);
    if (starts_with(view, "pub ")) view = trim_view(view.substr(4));
    for (const auto prefix : {"import ", "package ", "struct ", "enum ", "trait ", "impl ",
                              "fn ", "const ", "type "}) {
        if (starts_with(view, prefix)) return true;
    }
    return false;
}

inline std::string prepare_doc_test_snippet(std::string_view code) {
    if (contains_fn_main(code)) return std::string(code);
    std::string declarations;
    std::string body;
    std::vector<std::string> annotations;
    std::size_t depth = 0;
    bool in_declaration = false;
    const auto lines = split_lines(code);
    for (const auto& line : lines) {
        const auto view = trim_view(line);
        if (!in_declaration && depth == 0 && starts_with(view, "@")) {
            annotations.push_back(line);
            continue;
        }
        if (!in_declaration && depth == 0 && doc_test_declaration(view)) {
            for (const auto& annotation : annotations) {
                declarations += annotation;
                declarations += '\n';
            }
            annotations.clear();
            in_declaration = true;
        }
        if (in_declaration) {
            declarations += line;
            declarations += '\n';
            depth += delimiter_delta(line);
            if (depth == 0) in_declaration = false;
        } else {
            body += line;
            body += '\n';
        }
    }
    for (const auto& annotation : annotations) body += annotation + '\n';
    if (trim_view(body).empty()) body = "// empty doc-test\n";
    std::string result = declarations;
    if (!result.empty()) result += '\n';
    result += "fn main() {\n";
    for (const auto& line : split_lines(body)) {
        if (line.empty()) result += '\n';
        else result += "    " + line + "\n";
    }
    result += "}\n";
    return result;
}

inline int run_doctest_cli(int argc, char** argv, const std::string& compiler_exe) {
    std::string compiler = compiler_exe;
    fs::path input;
    bool after_separator = false;
    for (int i = 1; i < argc; ++i) {
        const std::string_view arg = argv[i];
        if (arg == "--") {
            after_separator = true;
            continue;
        }
        if (!after_separator && ((i == 1 && arg == "test") || arg == "--doc")) continue;
        if (arg == "--help" || arg == "-h") {
            std::cout << "Usage: keelc test --doc [file|dir] [--compiler <keelc>]\n";
            return 0;
        }
        if (arg == "--compiler" && i + 1 < argc) {
            compiler = argv[++i];
            continue;
        }
        if (!arg.empty() && arg.front() == '-') {
            std::cerr << "invalid doc-test argument: " << arg << '\n';
            return 2;
        }
        if (input.empty()) input = arg;
        else {
            std::cerr << "unexpected doc-test argument: " << arg << '\n';
            return 2;
        }
    }
#if KEEL_HOST_ONLY
    if (!has_stage1_analyzer()) {
        std::cerr << "error: " << stage1_analysis_error() << '\n';
        return 1;
    }
#endif
    if (input.empty()) input = ".";
    compiler = discover_compiler(compiler);
    const auto input_abs = fs::absolute(input);
    const auto files = discover_keel_files(input_abs, false);
    std::vector<DocTest> tests;
    for (const auto& file : files) {
        const auto source = read_file(file);
        auto found = scan_doc_tests(source, fs::path(canonical_path(file)));
        tests.insert(tests.end(), std::make_move_iterator(found.begin()), std::make_move_iterator(found.end()));
    }
    std::cout << "running " << tests.size() << " doc-tests\n";
    int passed = 0;
    int failed = 0;
    int ignored = 0;
    for (const auto& test : tests) {
        const auto label = test.file.generic_string() + ":" + std::to_string(test.line);
        if (test.mode == DocTestMode::Ignore) {
            ++ignored;
            std::cout << "test " << label << " ... ignored\n";
            continue;
        }
        const auto package_root = find_project_root(test.file);
        std::unique_ptr<TempDirectory> temp;
        if (fs::is_regular_file(package_root / "keel.mod")) {
            temp = std::make_unique<TempDirectory>(package_root);
        } else {
            temp = std::make_unique<TempDirectory>();
        }
        const auto snippet = temp->path() / "snippet.keel";
        const auto prepared = prepare_doc_test_snippet(test.code);
        if (!write_file(snippet, prepared)) {
            ++failed;
            std::cout << "test " << label << " ... FAILED (cannot write snippet)\n";
            continue;
        }
        const std::vector<std::string> arguments = test.mode == DocTestMode::Run
            ? std::vector<std::string>{"run", "snippet.keel"}
            : std::vector<std::string>{"check", "snippet.keel"};
        const auto result = run_process(compiler, arguments, temp->path());
        bool ok = false;
        if (test.mode == DocTestMode::CompileFail) ok = result.status != 0;
        else ok = result.status == 0;
        if (ok) {
            ++passed;
            std::cout << "test " << label << " ... ok\n";
        } else {
            ++failed;
            std::cout << "test " << label << " ... FAILED\n";
            if (!result.out.empty()) std::cout << result.out;
            if (!result.err.empty()) std::cout << result.err;
        }
    }
    std::cout << "doc-test result: " << (failed == 0 ? "ok" : "FAILED") << ". "
              << passed << " passed; " << failed << " failed; " << ignored << " ignored\n";
    return failed == 0 ? 0 : 1;
}

// ---------------------------------------------------------------------------
// CLI
// ---------------------------------------------------------------------------

inline void print_doc_usage(std::ostream& out) {
    out << "Usage: keelc doc [file|dir] [--html] [-o <path|dir>] [--json|--format=json]\n"
           "       keelc test --doc [file|dir]\n";
}

inline int run_doc_cli(int argc, char** argv) {
    fs::path input;
    fs::path output;
    bool html = false;
    bool json = false;
    for (int i = 1; i < argc; ++i) {
        const std::string_view arg = argv[i];
        if (i == 1 && arg == "doc") continue;
        if (arg == "--help" || arg == "-h") {
            print_doc_usage(std::cout);
            return 0;
        }
        if (arg == "--html") {
            html = true;
            continue;
        }
        if (arg == "--json" || arg == "--format=json") {
            json = true;
            continue;
        }
        if (arg == "--format") {
            if (i + 1 >= argc) {
                std::cerr << "error: --format requires a value\n";
                return 2;
            }
            const auto format = lower(argv[++i]);
            if (format == "json") json = true;
            else if (format == "markdown" || format == "md") json = false;
            else {
                std::cerr << "error: unsupported documentation format `" << format << "`\n";
                return 2;
            }
            continue;
        }
        if (arg == "-o" || arg == "--output") {
            if (i + 1 >= argc) {
                std::cerr << "error: -o requires a path\n";
                return 2;
            }
            output = argv[++i];
            continue;
        }
        if (!arg.empty() && arg.front() == '-') {
            std::cerr << "error: unknown doc argument `" << arg << "`\n";
            return 2;
        }
        if (input.empty()) input = arg;
        else {
            std::cerr << "error: unexpected doc argument `" << arg << "`\n";
            return 2;
        }
    }
    if (input.empty()) input = ".";
    if (html && json) {
        std::cerr << "error: --html and --json cannot be combined\n";
        return 2;
    }
    if (html && output.empty()) {
        std::cerr << "error: --html requires -o <dir>\n";
        return 2;
    }
#if KEEL_HOST_ONLY
    if (!has_stage1_analyzer()) {
        std::cerr << "error: " << stage1_analysis_error() << '\n';
        return 1;
    }
#endif
    const auto package = build_package(input, {});
    if (package.modules.empty()) {
        std::cerr << "error: no Keel sources found in `" << input.string() << "`\n";
        return 1;
    }
    if (html) {
        if (!write_html_site(package, output)) {
            std::cerr << "error: cannot write HTML documentation to `" << output.string() << "`\n";
            return 1;
        }
        return 0;
    }
    if (json) {
        const auto contents = render_bdoc_json(package);
        if (output.empty()) {
            std::cout << contents;
            return 0;
        }
        std::error_code error;
        auto target = output;
        if (fs::is_directory(target, error) || target.extension().empty()) target /= "doc.json";
        if (!write_file(target, contents)) {
            std::cerr << "error: cannot write JSON documentation to `" << target.string() << "`\n";
            return 1;
        }
        return 0;
    }
    std::error_code error;
    const bool output_is_directory = !output.empty() &&
        (fs::is_directory(output, error) || output.extension().empty() || output.string().ends_with("/"));
    if (output.empty()) {
        std::cout << render_markdown_aggregate(package);
        return 0;
    }
    const auto types = collect_types(package);
    if (output_is_directory) {
        fs::create_directories(output, error);
        if (!write_file(output / "INDEX.md", render_markdown_index(package))) {
            std::cerr << "error: cannot write Markdown index to `" << output.string() << "`\n";
            return 1;
        }
        const bool single = package.modules.size() == 1;
        for (const auto& module : package.modules) {
            const auto target = output / (module.slug + ".md");
            if (!write_file(target, render_markdown_module(package, module, types, single))) {
                std::cerr << "error: cannot write Markdown documentation to `" << target.string() << "`\n";
                return 1;
            }
        }
        return 0;
    }
    if (!write_file(output, render_markdown_aggregate(package))) {
        std::cerr << "error: cannot write Markdown documentation to `" << output.string() << "`\n";
        return 1;
    }
    return 0;
}

}  // namespace doc_detail

inline int run_doc_cli(int argc, char** argv) {
    return doc_detail::run_doc_cli(argc, argv);
}

inline int run_doctest_cli(int argc, char** argv, const std::string& compiler_exe) {
    return doc_detail::run_doctest_cli(argc, argv, compiler_exe);
}

}  // namespace keel::driver
