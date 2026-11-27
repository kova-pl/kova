#include "keel/driver/stage1_bridge.hpp"

#include "keel/sema/json.hpp"

#include <atomic>
#include <filesystem>
#include <string_view>
#include <unordered_map>

namespace {

namespace fs = std::filesystem;
using keel::sema::Json;
using keel::sema::JsonReader;

std::atomic<keel_stage1_analyze_fn> stage1_analyzer{nullptr};

// The Stage-1 subset cannot spell a C function-pointer type, so the generated
// analyzer is also reachable through the symbol it emits for the capture-free
// `stage1_analyze_snapshot` function. Keep the weak reference optional: the
// private bootstrap and standalone tool tests must not gain a fake analyzer.
#if defined(__GNUC__) || defined(__clang__)
extern "C" __attribute__((weak))
const char* keel_fn_stage1_analyze_snapshot(const char*, int64_t, int64_t) {
    return nullptr;
}

extern "C" __attribute__((weak)) int64_t keel_fn_stage1_analyzer_available() {
    return 0;
}

extern "C" __attribute__((weak))
const char* keel_fn_stage1_format_source(const char*, const char*) {
    return nullptr;
}

extern "C" __attribute__((weak)) int64_t keel_fn_stage1_format_available() {
    return 0;
}
#endif

keel_stage1_analyze_fn linked_analyzer() {
#if defined(__GNUC__) || defined(__clang__)
    return &keel_fn_stage1_analyze_snapshot;
#else
    return nullptr;
#endif
}

keel_stage1_analyze_fn effective_analyzer() {
    if (const auto registered = stage1_analyzer.load(std::memory_order_acquire)) return registered;
    return linked_analyzer();
}

struct OverlayView {
    std::unordered_map<std::string, std::string> files;

    explicit OverlayView(const keel::driver::ModuleLoader::Overlay& source) {
        files.reserve(source.size());
        for (const auto& [path, text] : source) files.emplace(normalize(path), text);
    }

    static std::string normalize(std::string_view path) {
        if (path.empty()) return {};
        std::error_code error;
        fs::path value(path);
        auto absolute = fs::absolute(value, error);
        if (error) absolute = value;
        auto canonical = fs::weakly_canonical(absolute, error);
        if (error) canonical = absolute.lexically_normal();
        return canonical.generic_string();
    }

    [[nodiscard]] const std::string* find(std::string_view path) const {
        if (path.empty()) return nullptr;
        const auto found = files.find(normalize(path));
        return found == files.end() ? nullptr : &found->second;
    }
};

OverlayView* overlay(int64_t handle) {
    return reinterpret_cast<OverlayView*>(static_cast<uintptr_t>(handle));
}

int64_t integer(const Json& value, std::string_view key, int64_t fallback = 0) {
    return value.at(key).number<int64_t>().value_or(fallback);
}

bool boolean(const Json& value, std::string_view key, bool fallback = false) {
    const auto& field = value.at(key);
    if (std::holds_alternative<bool>(field.value)) return field.flag();
    return fallback;
}

std::vector<std::string> strings(const Json& value, std::string_view key) {
    std::vector<std::string> result;
    for (const auto& item : value.at(key).items()) result.push_back(item.text());
    return result;
}

keel::driver::Stage1Import import(const Json& value) {
    keel::driver::Stage1Import result;
    result.path = value.at("path").text();
    result.alias = value.at("alias").text();
    result.file = value.at("file").text();
    result.resolved_path = value.at("resolved_path").text();
    result.offset = integer(value, "offset");
    result.length = integer(value, "length");
    result.line = static_cast<int>(integer(value, "line"));
    result.col = static_cast<int>(integer(value, "col"));
    return result;
}

keel::driver::Stage1File file(const Json& value) {
    keel::driver::Stage1File result;
    result.path = value.at("path").text();
    result.package = value.at("package").text();
    result.module_doc = value.at("module_doc").text();
    result.import_names = strings(value, "imports");
    for (const auto& item : value.at("import_decls").items()) result.imports.push_back(import(item));
    return result;
}

keel::driver::Stage1Symbol symbol(const Json& value) {
    keel::driver::Stage1Symbol result;
    result.kind = value.at("kind").text();
    result.name = value.at("name").text();
    result.qualified_name = value.at("qualified_name").text();
    result.owner = value.at("owner").text();
    result.signature = value.at("signature").text();
    result.type = value.at("type").text();
    result.doc = value.at("doc").text();
    result.deprecated = value.at("deprecated").text();
    result.is_pub = boolean(value, "is_pub");
    result.effects = strings(value, "effects");
    result.file = value.at("file").text();
    result.offset = integer(value, "offset");
    result.length = integer(value, "length");
    result.line = static_cast<int>(integer(value, "line"));
    result.col = static_cast<int>(integer(value, "col"));
    result.end_line = static_cast<int>(integer(value, "end_line"));
    result.end_col = static_cast<int>(integer(value, "end_col"));
    return result;
}

keel::driver::Stage1Reference reference(const Json& value) {
    keel::driver::Stage1Reference result;
    result.name = value.at("name").text();
    result.file = value.at("file").text();
    result.offset = integer(value, "offset");
    result.length = integer(value, "length");
    result.line = static_cast<int>(integer(value, "line"));
    result.col = static_cast<int>(integer(value, "col"));
    result.target_file = value.at("target_file").text();
    result.target_offset = integer(value, "target_offset");
    result.target_line = static_cast<int>(integer(value, "target_line"));
    result.target_col = static_cast<int>(integer(value, "target_col"));
    result.target_name = value.at("target_name").text();
    result.target_kind = value.at("target_kind").text();
    result.type = value.at("type").text();
    return result;
}

keel::driver::Stage1Diagnostic diagnostic(const Json& value) {
    keel::driver::Stage1Diagnostic result;
    result.code = value.at("code").text();
    result.severity = value.at("severity").text();
    result.message = value.at("message").text();
    result.hint = value.at("hint").text();
    result.file = value.at("file").text();
    result.offset = integer(value, "offset");
    result.length = integer(value, "length");
    result.line = static_cast<int>(integer(value, "line"));
    result.col = static_cast<int>(integer(value, "col"));
    result.end_line = static_cast<int>(integer(value, "end_line"));
    result.end_col = static_cast<int>(integer(value, "end_col"));
    return result;
}

keel::driver::Stage1Lint lint(const Json& value) {
    keel::driver::Stage1Lint result;
    result.rule = value.at("rule").text();
    result.code = value.at("code").text();
    result.severity = value.at("severity").text();
    result.message = value.at("message").text();
    result.file = value.at("file").text();
    result.offset = integer(value, "offset");
    result.length = integer(value, "length");
    result.line = static_cast<int>(integer(value, "line"));
    result.col = static_cast<int>(integer(value, "col"));
    result.end_line = static_cast<int>(integer(value, "end_line"));
    result.end_col = static_cast<int>(integer(value, "end_col"));
    result.fix_title = value.at("fix_title").text();
    result.fix_start = integer(value, "fix_start");
    result.fix_end = integer(value, "fix_end");
    result.fix_replacement = value.at("fix_replacement").text();
    return result;
}

std::optional<keel::driver::Stage1Snapshot> parse_snapshot(std::string_view text) {
    if (text.empty()) return std::nullopt;
    try {
        const auto root = JsonReader(text).read();
        keel::driver::Stage1Snapshot snapshot;
        snapshot.schema_version = integer(root, "schema_version");
        for (const auto& item : root.at("files").items()) snapshot.files.push_back(file(item));
        for (const auto& item : root.at("symbols").items()) snapshot.symbols.push_back(symbol(item));
        for (const auto& item : root.at("references").items()) snapshot.references.push_back(reference(item));
        for (const auto& item : root.at("diagnostics").items())
            snapshot.diagnostics.push_back(diagnostic(item));
        for (const auto& item : root.at("lints").items()) snapshot.lints.push_back(lint(item));
        return snapshot;
    } catch (const std::exception&) {
        return std::nullopt;
    }
}

}  // namespace

extern "C" void keel_host_register_stage1_analyzer(keel_stage1_analyze_fn fn) {
    stage1_analyzer.store(fn, std::memory_order_release);
}

extern "C" int64_t keel_host_overlay_has(int64_t overlay_handle, const char* path) {
    auto* view = overlay(overlay_handle);
    if (!view || !path) return 0;
    return view->find(path) ? 1 : 0;
}

extern "C" const char* keel_host_overlay_read(int64_t overlay_handle, const char* path) {
    auto* view = overlay(overlay_handle);
    if (!view || !path) return "";
    const auto* text = view->find(path);
    return text ? text->c_str() : "";
}

extern "C" const char* keel_host_analyze_with_stage1_json(const char* entry_path,
                                                          int64_t overlay_handle,
                                                          int64_t include_lints) {
    thread_local std::string result;
    result.clear();
    const auto analyzer = effective_analyzer();
    if (!analyzer || !entry_path) return "";
    const auto* json = analyzer(entry_path, overlay_handle, include_lints);
    if (json) result = json;
    return result.c_str();
}

namespace keel::driver {

bool has_stage1_analyzer() {
    if (stage1_analyzer.load(std::memory_order_acquire)) return true;
#if defined(__GNUC__) || defined(__clang__)
    return keel_fn_stage1_analyzer_available != nullptr &&
        keel_fn_stage1_analyzer_available() != 0;
#else
    return false;
#endif
}

bool has_stage1_formatter() {
#if defined(__GNUC__) || defined(__clang__)
    return keel_fn_stage1_format_available != nullptr &&
        keel_fn_stage1_format_available() != 0;
#else
    return false;
#endif
}

Stage1FormatResult format_with_stage1(const std::string& path,
                                      const std::string& content) {
    Stage1FormatResult result;
#if defined(__GNUC__) || defined(__clang__)
    if (!has_stage1_formatter()) {
        result.error = "Stage-1 formatter is not linked";
        return result;
    }
    const auto* text = keel_fn_stage1_format_source(path.c_str(), content.c_str());
    if (!text) {
        result.error = "Stage-1 formatter returned no result";
        return result;
    }
    constexpr std::string_view ok_prefix = "KEELFMT1\n";
    constexpr std::string_view error_prefix = "KEELFMTE1\n";
    const std::string_view response(text);
    if (response.starts_with(ok_prefix)) {
        result.ok = true;
        result.output = std::string(response.substr(ok_prefix.size()));
    } else if (response.starts_with(error_prefix)) {
        result.error = std::string(response.substr(error_prefix.size()));
    } else {
        result.error = "Stage-1 formatter returned an invalid response";
    }
#else
    result.error = "Stage-1 formatter is unavailable on this compiler";
#endif
    return result;
}

std::optional<Stage1Snapshot> analyze_with_stage1(const std::string& entry_path,
                                                  const ModuleLoader::Overlay* source,
                                                  bool include_lints) {
    const auto analyzer = effective_analyzer();
    if (!analyzer || entry_path.empty()) return std::nullopt;
    std::optional<OverlayView> view;
    int64_t handle = 0;
    if (source && !source->empty()) {
        view.emplace(*source);
        handle = static_cast<int64_t>(reinterpret_cast<uintptr_t>(&*view));
    }
    const auto* json = analyzer(entry_path.c_str(), handle, include_lints ? 1 : 0);
    if (!json) return std::nullopt;
    return parse_snapshot(json);
}

}  // namespace keel::driver
