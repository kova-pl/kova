#include "keel/driver/stage1_bridge.hpp"

#include "keel/common/json.hpp"
#include "keel/runtime/rt_core.h"
#include "keel/runtime/rt_mem.h"

#include <algorithm>
#include <atomic>
#include <cstdlib>
#include <exception>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <iterator>
#include <limits>
#include <list>
#include <mutex>
#include <sstream>
#include <stdexcept>
#include <string_view>
#include <unistd.h>

namespace {

namespace fs = std::filesystem;
using keel::sema::Json;
using keel::sema::JsonReader;

std::atomic<keel_stage1_analyze_fn> stage1_analyzer{nullptr};

// The Stage-1 subset cannot spell a C function-pointer type, so the generated
// analyzer is also reachable through the symbol it emits for the capture-free
// `stage1_analyze_snapshot` function. Keep the weak reference optional: the
// private bootstrap and standalone tool tests must not gain a fake analyzer.
#if defined(_MSC_VER)
extern "C" const char* keel_fn_stage1_analyze_snapshot(const char*, int64_t, int64_t);
extern "C" int64_t keel_fn_stage1_analyzer_available();
extern "C" const char* keel_fn_stage1_format_source(const char*, const char*);
extern "C" int64_t keel_fn_stage1_format_available();

#pragma comment(linker, "/alternatename:keel_fn_stage1_analyze_snapshot=keel_missing_stage1_analyzer")
#pragma comment(linker, "/alternatename:keel_fn_stage1_analyzer_available=keel_missing_stage1_callback")
#pragma comment(linker, "/alternatename:keel_fn_stage1_format_source=keel_missing_stage1_formatter")
#pragma comment(linker, "/alternatename:keel_fn_stage1_format_available=keel_missing_stage1_callback")

extern "C" const char* keel_missing_stage1_analyzer(const char*, int64_t, int64_t) { return nullptr; }
extern "C" const char* keel_missing_stage1_formatter(const char*, const char*) { return nullptr; }
extern "C" int64_t keel_missing_stage1_callback() { return 0; }
#elif defined(__GNUC__) || defined(__clang__)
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
#if defined(_MSC_VER) || defined(__GNUC__) || defined(__clang__)
    return &keel_fn_stage1_analyze_snapshot;
#else
    return nullptr;
#endif
}

struct Analyzer {
    keel_stage1_analyze_fn fn;
    bool registered;
};

Analyzer effective_analyzer() {
    if (const auto registered = stage1_analyzer.load(std::memory_order_acquire)) return {registered, true};
    return {linked_analyzer(), false};
}

class AnalyzerArena {
public:
    AnalyzerArena()
        : arena_(keel_chunk_mgr_create(std::numeric_limits<int64_t>::max())) {
        if (!arena_) throw std::bad_alloc();
        keel_evidence_mem_push(&frame_, &cleanup_, arena_);
    }

    ~AnalyzerArena() {
        keel_evidence_mem_pop(&frame_, &cleanup_);
        keel_chunk_mgr_dispose(arena_);
    }

    AnalyzerArena(const AnalyzerArena&) = delete;
    AnalyzerArena& operator=(const AnalyzerArena&) = delete;

private:
    keel_chunk_mgr_t* arena_;
    keel_evidence_frame_t frame_;
    keel_cleanup_node_t cleanup_;
};

struct AnalyzerCall {
    keel_stage1_analyze_fn analyzer;
    const char* entry_path;
    int64_t overlay_handle;
    int64_t flags;
    const char* json = nullptr;
    std::exception_ptr exception{};
};

int64_t invoke_analyzer(void* context) {
    auto& call = *static_cast<AnalyzerCall*>(context);
    try {
        call.json = call.analyzer(call.entry_path, call.overlay_handle, call.flags);
    } catch (...) {
        // Let the runtime finish removing its isolation frame before rethrowing.
        call.exception = std::current_exception();
    }
    return 0;
}

struct AnalyzerTrap {};

void unwind_analyzer_trap() { throw AnalyzerTrap{}; }

std::string analyzer_json(Analyzer analyzer, const char* entry_path,
                          int64_t overlay_handle, int64_t flags) {
    if (!analyzer.fn) return {};
    // Keep the request scope active through callback unwinding and the JSON copy.
    AnalyzerArena arena;
    AnalyzerCall call{analyzer.fn, entry_path, overlay_handle, flags};
    const bool ok = analyzer.registered
        ? keel_rt_isolate_call_unwind(invoke_analyzer, &call, unwind_analyzer_trap)
        : keel_rt_isolate_call(invoke_analyzer, &call, nullptr, nullptr, nullptr, nullptr);
    if (!ok) return {};
    if (call.exception) std::rethrow_exception(call.exception);
    return call.json ? std::string(call.json) : std::string{};
}

struct OverlayView {
    keel::driver::SourceOverlay files;

    explicit OverlayView(const keel::driver::SourceOverlay& source) {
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
    result.is_lazy = boolean(value, "is_lazy");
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
    result.access_kind = value.at("access_kind").text();
    result.enclosing_symbol = value.at("enclosing_symbol").text();
    return result;
}

keel::driver::Stage1TypedHole typed_hole(const Json& value) {
    keel::driver::Stage1TypedHole result;
    result.name = value.at("name").text();
    result.file = value.at("file").text();
    result.offset = integer(value, "offset");
    result.length = integer(value, "length");
    result.line = static_cast<int>(integer(value, "line"));
    result.col = static_cast<int>(integer(value, "col"));
    result.expected_type = value.at("expected_type").text();
    result.enclosing_symbol = value.at("enclosing_symbol").text();
    result.required_effects = strings(value, "required_effects");
    for (const auto& b : value.at("in_scope").items()) {
        result.in_scope.push_back({
            b.at("expr").text(),
            b.at("type").text(),
            boolean(b, "is_mut"),
            boolean(b, "compatible"),
        });
    }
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

template<class T>
const T& body_field(const Json& object, std::string_view key) {
    if (const auto* value = std::get_if<T>(&object.at(key).value)) return *value;
    throw std::runtime_error("missing or malformed Stage-1 body facts field `" + std::string(key) + "`");
}

int body_line(const Json& value) {
    if (const auto line = value.at("line").number<int>(); line && *line >= 0) return *line;
    throw std::runtime_error("missing or malformed Stage-1 body facts field `line`");
}

void parse_body_facts(const Json& root, keel::driver::Stage1Snapshot& snapshot, bool allow_syntax_only) {
    snapshot.has_body_facts = body_field<bool>(root, "body_facts_available");
    const auto& calls = body_field<Json::Array>(root, "call_graph");
    const auto& uses = body_field<Json::Array>(root, "context_uses");
    (void)body_field<Json::Object>(root, "mgr_graph");
    const auto& managers = root.at("mgr_graph");
    const auto& nodes = body_field<Json::Array>(managers, "nodes");
    const auto& edges = body_field<Json::Array>(managers, "edges");
    const auto& effects = body_field<Json::Array>(root, "inferred_effects");
    if (!snapshot.has_body_facts) {
        if (!calls.empty() || !uses.empty() || !nodes.empty() || !edges.empty() || !effects.empty())
            throw std::runtime_error("Stage-1 snapshot has records for unavailable body facts");
        const bool syntax_only = allow_syntax_only && root.at("body_facts_unavailable_reason").text() == "syntax-only";
        if (!syntax_only &&
            std::ranges::none_of(snapshot.diagnostics, [](const auto& item) { return item.severity == "error"; }))
            throw std::runtime_error("Stage-1 body facts are unavailable without a diagnostic");
    }

    for (const auto& item : calls) {
        snapshot.call_graph.push_back({body_field<std::string>(item, "caller"), body_field<std::string>(item, "callee"),
            body_field<std::string>(item, "kind"), body_line(item)});
    }
    for (const auto& item : uses) {
        snapshot.context_uses.push_back({body_field<std::string>(item, "function"), body_field<std::string>(item, "slot"),
            body_field<std::string>(item, "operation"), body_field<std::string>(item, "manager")});
    }
    for (const auto& item : nodes) {
        snapshot.mgr_graph.nodes.push_back({body_field<std::string>(item, "id"), body_field<std::string>(item, "function"),
            body_field<std::string>(item, "kind"), body_field<std::string>(item, "name")});
    }
    for (const auto& item : edges) {
        snapshot.mgr_graph.edges.push_back({body_field<std::string>(item, "from"), body_field<std::string>(item, "to"),
            body_field<std::string>(item, "function"), body_field<std::string>(item, "kind"),
            body_field<std::string>(item, "field")});
    }
    for (const auto& item : effects) {
        keel::driver::Stage1Effects facts;
        facts.function = body_field<std::string>(item, "function");
        facts.may_allocate = body_field<bool>(item, "may_allocate");
        facts.may_suspend = body_field<bool>(item, "may_suspend");
        facts.has_side_effects = body_field<bool>(item, "has_side_effects");
        facts.evacuates = body_field<bool>(item, "may_evacuate");
        facts.may_cold_err = body_field<bool>(item, "may_cold_err");
        for (const auto& site : body_field<Json::Array>(item, "allocations")) {
            facts.allocations.push_back({body_line(site), body_field<std::string>(site, "kind"),
                body_field<bool>(site, "in_loop"), body_field<bool>(site, "managed")});
        }
        snapshot.inferred_effects.push_back(std::move(facts));
    }
    if (!snapshot.has_body_facts) {
        const auto& partial = root.at("partial_body_facts");
        if (std::holds_alternative<Json::Object>(partial.value)) {
            snapshot.has_partial_body_facts = true;
            for (const auto& item : partial.at("call_graph").items()) {
                snapshot.partial_call_graph.push_back({item.at("caller").text(), item.at("callee").text(),
                    item.at("kind").text(), item.at("line").number<int>().value_or(0)});
            }
            for (const auto& item : partial.at("context_uses").items()) {
                snapshot.partial_context_uses.push_back({item.at("function").text(), item.at("slot").text(),
                    item.at("operation").text(), item.at("manager").text()});
            }
            const auto& pmgr = partial.at("mgr_graph");
            for (const auto& item : pmgr.at("nodes").items()) {
                snapshot.partial_mgr_graph.nodes.push_back({item.at("id").text(), item.at("function").text(),
                    item.at("kind").text(), item.at("name").text()});
            }
            for (const auto& item : pmgr.at("edges").items()) {
                snapshot.partial_mgr_graph.edges.push_back({item.at("from").text(), item.at("to").text(),
                    item.at("function").text(), item.at("kind").text(), item.at("field").text()});
            }
            for (const auto& item : partial.at("inferred_effects").items()) {
                keel::driver::Stage1Effects facts;
                facts.function = item.at("function").text();
                facts.may_allocate = item.at("may_allocate").flag();
                facts.may_suspend = item.at("may_suspend").flag();
                facts.has_side_effects = item.at("has_side_effects").flag();
                facts.evacuates = item.at("may_evacuate").flag();
                facts.may_cold_err = item.at("may_cold_err").flag();
                for (const auto& site : item.at("allocations").items()) {
                    facts.allocations.push_back({site.at("line").number<int>().value_or(0), site.at("kind").text(),
                        site.at("in_loop").flag(), site.at("managed").flag()});
                }
                snapshot.partial_inferred_effects.push_back(std::move(facts));
            }
        }
    }
    for (const auto key : {"call_graph", "context_uses", "mgr_graph", "inferred_effects"})
        snapshot.body_json_fields += ",\"" + std::string(key) + "\":" + std::string(root.at(key).source);
}

keel::driver::Stage1Snapshot parse_snapshot(std::string_view text, bool allow_syntax_only = false) {
    if (text.empty()) throw std::runtime_error("missing Stage-1 semantic snapshot and body facts");
    Json root;
    try {
        root = JsonReader(text).read();
    } catch (const std::runtime_error& error) {
        throw std::runtime_error("malformed Stage-1 semantic snapshot: " + std::string(error.what()));
    }
    keel::driver::Stage1Snapshot snapshot;
    snapshot.schema_version = integer(root, "schema_version");
    for (const auto& item : root.at("files").items()) snapshot.files.push_back(file(item));
    for (const auto& item : root.at("symbols").items()) snapshot.symbols.push_back(symbol(item));
    for (const auto& item : root.at("references").items()) snapshot.references.push_back(reference(item));
    for (const auto& item : root.at("typed_holes").items()) snapshot.typed_holes.push_back(typed_hole(item));
    for (const auto& item : root.at("diagnostics").items()) snapshot.diagnostics.push_back(diagnostic(item));
    for (const auto& item : root.at("lints").items()) snapshot.lints.push_back(lint(item));
    parse_body_facts(root, snapshot, allow_syntax_only);
    return snapshot;
}

// Walk the analyzer's JSON without building a tree for sections that check does
// not use. Legacy analyzers can return large semantic sidecars even for check.
class CheckJsonReader {
public:
    explicit CheckJsonReader(std::string_view text) : text_(text) {}

    template <class Field>
    void object(Field field) {
        expect('{');
        if (take('}')) return;
        do {
            const auto key = JsonReader(string()).read().text();
            expect(':');
            field(key, *this);
        } while (take(','));
        expect('}');
    }

    template <class Item>
    void array(Item item) {
        expect('[');
        if (take(']')) return;
        do {
            item(*this);
        } while (take(','));
        expect(']');
    }

    Json read() {
        whitespace();
        const auto start = text_;
        skip();
        return JsonReader(start.substr(0, start.size() - text_.size())).read();
    }

    bool is_array() {
        whitespace();
        return !text_.empty() && text_.front() == '[';
    }

    void skip() {
        whitespace();
        if (text_.empty()) malformed();
        if (text_.front() == '"') {
            (void)string();
            return;
        }
        if (text_.front() != '{' && text_.front() != '[') {
            const auto end = text_.find_first_of(" \t\r\n,]}");
            if (end == 0) malformed();
            text_.remove_prefix(std::min(end, text_.size()));
            return;
        }

        char closers[128];
        std::size_t depth = 0;
        while (!text_.empty()) {
            const char ch = text_.front();
            if (ch == '"') {
                (void)string();
                continue;
            }
            text_.remove_prefix(1);
            if (ch == '{' || ch == '[') {
                if (depth == sizeof(closers)) malformed();
                closers[depth++] = ch == '{' ? '}' : ']';
            } else if (ch == '}' || ch == ']') {
                if (ch != closers[--depth]) malformed();
                if (depth == 0) return;
            }
        }
        malformed();
    }

    void finish() {
        whitespace();
        if (!text_.empty()) malformed();
    }

private:
    std::string_view text_;

    [[noreturn]] static void malformed() {
        throw std::runtime_error("malformed Stage-1 check snapshot");
    }

    void whitespace() {
        text_.remove_prefix(std::min(text_.find_first_not_of(" \t\r\n"), text_.size()));
    }

    bool take(char ch) {
        whitespace();
        if (text_.empty() || text_.front() != ch) return false;
        text_.remove_prefix(1);
        return true;
    }

    void expect(char ch) {
        if (!take(ch)) malformed();
    }

    std::string_view string() {
        whitespace();
        const auto start = text_;
        expect('"');
        for (;;) {
            const auto end = text_.find_first_of("\"\\");
            if (end == std::string_view::npos) malformed();
            const char ch = text_[end];
            text_.remove_prefix(end + 1);
            if (ch == '"') return start.substr(0, start.size() - text_.size());
            if (text_.empty()) malformed();
            text_.remove_prefix(1);
        }
    }
};

void read_check_dependencies(CheckJsonReader& files, std::vector<std::string>& paths) {
    const auto add_path = [&](CheckJsonReader& value) {
        auto path = value.read().text();
        if (!path.empty()) paths.push_back(std::move(path));
    };
    files.array([&](CheckJsonReader& entry) {
        entry.object([&](std::string_view key, CheckJsonReader& value) {
            if (key == "path") {
                add_path(value);
            } else if (key == "import_decls") {
                value.array([&](CheckJsonReader& declaration) {
                    declaration.object([&](std::string_view field, CheckJsonReader& item) {
                        if (field == "resolved_path") add_path(item);
                        else item.skip();
                    });
                });
            } else {
                value.skip();
            }
        });
    });
}

std::optional<keel::driver::Stage1CheckResult> parse_check_result(std::string_view text,
                                                                bool include_lints,
                                                                bool collect_dependencies) {
    keel::driver::Stage1CheckResult result;
    bool saw_diagnostics = false;
    bool valid_types = true;
    try {
        CheckJsonReader reader(text);
        reader.object([&](std::string_view key, CheckJsonReader& value) {
            if (key == "diagnostics") {
                saw_diagnostics = true;
                if (!value.is_array()) {
                    valid_types = false;
                    value.skip();
                    return;
                }
                value.array([&](CheckJsonReader& item) {
                    result.diagnostics.push_back(diagnostic(item.read()));
                });
            } else if (key == "lints") {
                if (!value.is_array()) {
                    valid_types = false;
                    value.skip();
                    return;
                }
                if (!include_lints) {
                    value.skip();
                    return;
                }
                value.array([&](CheckJsonReader& item) {
                    result.lints.push_back(lint(item.read()));
                });
            } else if (key == "typed_holes") {
                if (!value.is_array()) {
                    valid_types = false;
                    value.skip();
                    return;
                }
                value.array([&](CheckJsonReader& item) {
                    result.typed_holes.push_back(typed_hole(item.read()));
                });
            } else if (key == "files") {
                if (!value.is_array()) {
                    valid_types = false;
                    value.skip();
                    return;
                }
                if (!collect_dependencies) {
                    value.skip();
                    return;
                }
                read_check_dependencies(value, result.dependency_files);
            } else {
                value.skip();
            }
        });
        reader.finish();
    } catch (const std::runtime_error&) {
        return std::nullopt;
    }
    if (!saw_diagnostics || !valid_types) return std::nullopt;
    return result;
}

}  // namespace

namespace keel::driver {
void prepare_stage1_cli();
}

extern "C" void keel_host_register_stage1_analyzer(keel_stage1_analyze_fn fn) {
    if (!fn) keel::driver::prepare_stage1_cli();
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
    if (!analyzer.fn || !entry_path) return "";
    result = analyzer_json(analyzer, entry_path, overlay_handle, include_lints);
    return result.c_str();
}

namespace keel::driver {

std::optional<Stage1Snapshot> parse_stage1_snapshot(std::string_view text) {
    return parse_snapshot(text, true);
}

bool has_stage1_analyzer() {
    if (stage1_analyzer.load(std::memory_order_acquire)) return true;
#if defined(_MSC_VER) || defined(__GNUC__) || defined(__clang__)
    return keel_fn_stage1_analyzer_available != nullptr &&
        keel_fn_stage1_analyzer_available() != 0;
#else
    return false;
#endif
}

std::string_view stage1_analysis_error() {
#if KEEL_HOST_ONLY
    if (!has_stage1_analyzer()) return "Stage-1 analyzer is not linked";
#endif
    return "Stage-1 analysis did not return a semantic snapshot";
}

bool has_stage1_formatter() {
#if defined(_MSC_VER) || defined(__GNUC__) || defined(__clang__)
    return keel_fn_stage1_format_available != nullptr &&
        keel_fn_stage1_format_available() != 0;
#else
    return false;
#endif
}

Stage1FormatResult format_with_stage1(const std::string& path,
                                      const std::string& content) {
    Stage1FormatResult result;
#if defined(_MSC_VER) || defined(__GNUC__) || defined(__clang__)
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

std::optional<Stage1CheckResult> check_with_stage1(const std::string& entry_path,
                                                  const SourceOverlay* source,
                                                  bool include_lints,
                                                  bool collect_dependencies) {
    const auto analyzer = effective_analyzer();
    if (!analyzer.fn || !has_stage1_analyzer() || entry_path.empty()) return std::nullopt;
    std::optional<OverlayView> view;
    if (source && !source->empty()) view.emplace(*source);
    const auto handle = view ? static_cast<int64_t>(reinterpret_cast<uintptr_t>(&*view)) : 0;
    const auto flags = (include_lints ? kStage1AnalyzeLints : 0) | kStage1AnalyzeCheckOnly;
    const auto json = analyzer_json(analyzer, entry_path.c_str(), handle, flags);
    if (json.empty()) return std::nullopt;
    return parse_check_result(json, include_lints, collect_dependencies);
}

std::optional<Stage1Snapshot> analyze_with_stage1(const std::string& entry_path,
                                                  const SourceOverlay* source,
                                                  bool include_lints) {
    const auto analyzer = effective_analyzer();
    if (!analyzer.fn || !has_stage1_analyzer() || entry_path.empty()) return std::nullopt;
    std::optional<OverlayView> view;
    int64_t handle = 0;
    if (source && !source->empty()) {
        view.emplace(*source);
        handle = static_cast<int64_t>(reinterpret_cast<uintptr_t>(&*view));
    }
    const auto json = analyzer_json(analyzer, entry_path.c_str(), handle, include_lints ? 1 : 0);
    return parse_snapshot(json);
}

std::string raw_stage1_snapshot(const std::string& entry_path, const SourceOverlay* source,
                                bool include_lints) {
    const auto analyzer = effective_analyzer();
    if (!analyzer.fn || !has_stage1_analyzer() || entry_path.empty()) return {};
    std::optional<OverlayView> view;
    if (source && !source->empty()) view.emplace(*source);
    const auto handle = view ? static_cast<int64_t>(reinterpret_cast<uintptr_t>(&*view)) : 0;
    auto result = analyzer_json(analyzer, entry_path.c_str(), handle, include_lints ? 1 : 0);
    (void)parse_snapshot(result);
    return result;
}

namespace {

uint64_t fnv1a_extend(uint64_t h, std::string_view bytes) {
    for (unsigned char c : bytes) {
        h ^= static_cast<uint64_t>(c);
        h *= 1099511628211ULL;
    }
    return h;
}

std::string hex64(uint64_t v) {
    std::ostringstream os;
    os << std::hex << std::setw(16) << std::setfill('0') << v;
    return os.str();
}

std::string compiler_binary_stamp() {
    std::error_code ec;
    const auto exe = fs::read_symlink("/proc/self/exe", ec);
    if (ec || exe.empty()) return "keelc-v2";
    const auto sz = fs::file_size(exe, ec);
    const auto mt = fs::last_write_time(exe, ec).time_since_epoch().count();
    return exe.generic_string() + ":" + std::to_string(ec ? 0 : sz) + ":" + std::to_string(mt);
}

fs::path locate_workspace_root_for_entry(const fs::path& entry_abs) {
    std::error_code ec;
    fs::path cur = fs::is_directory(entry_abs, ec) ? entry_abs : entry_abs.parent_path();
    while (!cur.empty()) {
        if (fs::is_regular_file(cur / "keel.mod", ec)) return cur;
        const auto parent = cur.parent_path();
        if (parent == cur) break;
        cur = parent;
    }
    return fs::is_directory(entry_abs, ec) ? entry_abs : entry_abs.parent_path();
}

std::string compute_shared_workspace_key(const std::string& entry_path,
                                         const OverlayView* view,
                                         bool include_lints) {
    const std::string norm_entry = OverlayView::normalize(entry_path);
    const fs::path ws_root = locate_workspace_root_for_entry(fs::path(norm_entry));
    uint64_t h = 14695981039346656037ULL;
    static const std::string bin_stamp = compiler_binary_stamp();
    h = fnv1a_extend(h, bin_stamp);
    h = fnv1a_extend(h, norm_entry);
    h = fnv1a_extend(h, include_lints ? ":lints=1|" : ":lints=0|");

    std::vector<fs::path> files;
    std::error_code ec;
    if (fs::is_regular_file(ws_root / "keel.mod", ec)) files.push_back(ws_root / "keel.mod");
    for (const auto& entry : fs::recursive_directory_iterator(
             ws_root, fs::directory_options::skip_permission_denied, ec)) {
        if (ec) break;
        if (!entry.is_regular_file(ec)) continue;
        const auto& p = entry.path();
        const auto generic = p.generic_string();
        if (generic.find("/.keel-cache/") != std::string::npos ||
            generic.find("/.git/") != std::string::npos) {
            continue;
        }
        const auto fname = p.filename().string();
        if (fname.starts_with("_keel_batch_test_") || fname.starts_with("_holdout_oracle")) continue;
        if (p.extension() == ".keel") files.push_back(p);
    }
    if (files.empty() && fs::is_regular_file(norm_entry, ec)) {
        files.push_back(fs::path(norm_entry));
    }
    std::ranges::sort(files);

    std::unordered_map<std::string, bool> hashed_norm_paths;
    for (const auto& p : files) {
        const std::string norm_p = OverlayView::normalize(p.generic_string());
        hashed_norm_paths.emplace(norm_p, true);
        h = fnv1a_extend(h, norm_p);
        h = fnv1a_extend(h, "\0");
        if (view) {
            if (const auto* ov_txt = view->find(norm_p)) {
                h = fnv1a_extend(h, *ov_txt);
                h = fnv1a_extend(h, "\0");
                continue;
            }
        }
        std::ifstream in(p, std::ios::binary);
        std::string content((std::istreambuf_iterator<char>(in)), std::istreambuf_iterator<char>());
        h = fnv1a_extend(h, content);
        h = fnv1a_extend(h, "\0");
    }
    if (view) {
        std::vector<std::pair<std::string, std::string>> extra;
        for (const auto& [op, otxt] : view->files) {
            if (!hashed_norm_paths.contains(op)) extra.emplace_back(op, otxt);
        }
        std::ranges::sort(extra);
        for (const auto& [op, otxt] : extra) {
            h = fnv1a_extend(h, "+ov:");
            h = fnv1a_extend(h, op);
            h = fnv1a_extend(h, "\0");
            h = fnv1a_extend(h, otxt);
            h = fnv1a_extend(h, "\0");
        }
    }
    return hex64(h);
}

fs::path shared_sema_cache_dir() {
    if (const char* env_d = std::getenv("KEEL_SHARED_SEMA_CACHE_DIR"); env_d && *env_d) {
        return fs::path(env_d);
    }
    std::error_code ec;
    auto base = fs::temp_directory_path(ec);
    if (ec || base.empty()) base = "/tmp";
    return base / "keel-shared-sema-v2";
}

bool shared_disk_cache_enabled() {
    const char* dis = std::getenv("KEEL_DISABLE_SHARED_SEMA_CACHE");
    return !(dis && std::string_view(dis) == "1");
}

struct SharedWorkspaceCacheState {
    static constexpr std::size_t kMaxMemoryEntries = 32;
    std::mutex mu;
    std::list<std::pair<std::string, std::shared_ptr<const keel::driver::Stage1Snapshot>>> lru;
    std::unordered_map<
        std::string,
        std::list<std::pair<std::string, std::shared_ptr<const keel::driver::Stage1Snapshot>>>::iterator>
        index;
    uint64_t memory_hits = 0;
    uint64_t shared_disk_hits = 0;
    uint64_t misses = 0;
    std::string last_fingerprint;
};

SharedWorkspaceCacheState& shared_workspace_cache() {
    static SharedWorkspaceCacheState state;
    return state;
}

}  // namespace

std::shared_ptr<const Stage1Snapshot> analyze_with_stage1_shared(
    const std::string& entry_path,
    const SourceOverlay* source,
    bool include_lints) {
    const auto analyzer = effective_analyzer();
    if (!analyzer.fn || !has_stage1_analyzer() || entry_path.empty()) return nullptr;

    std::optional<OverlayView> view;
    int64_t handle = 0;
    if (source && !source->empty()) {
        view.emplace(*source);
        handle = static_cast<int64_t>(reinterpret_cast<uintptr_t>(&*view));
    }

    const std::string fp = compute_shared_workspace_key(entry_path, view ? &*view : nullptr, include_lints);
    auto& cache = shared_workspace_cache();
    {
        std::lock_guard<std::mutex> lk(cache.mu);
        cache.last_fingerprint = fp;
        if (const auto it = cache.index.find(fp); it != cache.index.end()) {
            cache.lru.splice(cache.lru.begin(), cache.lru, it->second);
            ++cache.memory_hits;
            return it->second->second;
        }
    }

    const bool use_disk = shared_disk_cache_enabled();
    fs::path disk_file;
    if (use_disk) {
        std::error_code ec;
        const auto dir = shared_sema_cache_dir();
        fs::create_directories(dir, ec);
        disk_file = dir / (fp + ".sema.json");
        if (fs::is_regular_file(disk_file, ec)) {
            std::ifstream in(disk_file, std::ios::binary);
            std::string raw((std::istreambuf_iterator<char>(in)), std::istreambuf_iterator<char>());
            if (!raw.empty()) {
                try {
                    auto parsed = std::make_shared<const Stage1Snapshot>(parse_snapshot(raw));
                    std::lock_guard<std::mutex> lk(cache.mu);
                    ++cache.shared_disk_hits;
                    cache.last_fingerprint = fp;
                    if (!cache.index.contains(fp)) {
                        if (cache.lru.size() >= SharedWorkspaceCacheState::kMaxMemoryEntries) {
                            cache.index.erase(cache.lru.back().first);
                            cache.lru.pop_back();
                        }
                        cache.lru.emplace_front(fp, parsed);
                        cache.index[fp] = cache.lru.begin();
                    }
                    return parsed;
                } catch (...) {
                    fs::remove(disk_file, ec);
                }
            }
        }
    }

    const std::string json = analyzer_json(analyzer, entry_path.c_str(), handle, include_lints ? 1 : 0);
    if (json.empty()) return nullptr;
    std::shared_ptr<const Stage1Snapshot> parsed;
    try {
        parsed = std::make_shared<const Stage1Snapshot>(parse_snapshot(json));
    } catch (...) {
        return nullptr;
    }

    if (use_disk && !disk_file.empty()) {
        std::error_code ec;
        const auto tmp = disk_file.string() + ".tmp." + std::to_string(::getpid());
        {
            std::ofstream out(tmp, std::ios::binary);
            out << json;
        }
        fs::rename(tmp, disk_file, ec);
        if (ec) fs::remove(tmp, ec);
    }

    {
        std::lock_guard<std::mutex> lk(cache.mu);
        ++cache.misses;
        cache.last_fingerprint = fp;
        if (const auto it = cache.index.find(fp); it != cache.index.end()) {
            cache.lru.splice(cache.lru.begin(), cache.lru, it->second);
        } else {
            if (cache.lru.size() >= SharedWorkspaceCacheState::kMaxMemoryEntries) {
                cache.index.erase(cache.lru.back().first);
                cache.lru.pop_back();
            }
            cache.lru.emplace_front(fp, parsed);
            cache.index[fp] = cache.lru.begin();
        }
    }
    return parsed;
}

Stage1WorkspaceCacheStats stage1_workspace_cache_stats() {
    auto& cache = shared_workspace_cache();
    std::lock_guard<std::mutex> lk(cache.mu);
    return {cache.memory_hits, cache.shared_disk_hits, cache.misses, cache.last_fingerprint};
}

void clear_stage1_workspace_cache() {
    auto& cache = shared_workspace_cache();
    std::lock_guard<std::mutex> lk(cache.mu);
    cache.lru.clear();
    cache.index.clear();
    cache.memory_hits = 0;
    cache.shared_disk_hits = 0;
    cache.misses = 0;
    cache.last_fingerprint.clear();
    if (shared_disk_cache_enabled()) {
        std::error_code ec;
        const auto dir = shared_sema_cache_dir();
        if (fs::is_directory(dir, ec)) {
            for (const auto& entry : fs::directory_iterator(dir, ec)) {
                if (entry.path().extension() == ".json") fs::remove(entry.path(), ec);
            }
        }
    }
}

}  // namespace keel::driver
