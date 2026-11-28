#include "keelc_client.hpp"
#include "keel/obs/agent_stream.hpp"
#include "keel/sema/json.hpp"
#include "keel/view_backend/view_hir.hpp"

#include <algorithm>
#include <chrono>
#include <cstdlib>
#include <iostream>
#include <optional>
#include <source_location>
#include <thread>

namespace {

namespace fs = std::filesystem;
using keel::sema::Json;
using keel::sema::JsonReader;
using keel::ui_tool::Arguments;
using keel::ui_tool::KeelcAnalysisWorker;
using keel::ui_tool::KeelcClient;
using keel::ui_tool::ProcessOutput;
using keel::ui_tool::ScratchDirectory;
using keel::ui_tool::read_file;
using keel::ui_tool::run_process;
using keel::ui_tool::write_file;
using keel::obs::json_quote;

void require(bool condition, std::string_view message,
             const std::source_location& at = std::source_location::current()) {
    if (condition) return;
    throw std::runtime_error(std::string(at.file_name()) + ':' + std::to_string(at.line()) +
                             ": " + std::string(message));
}

void status(const ProcessOutput& result, int expected,
            const std::source_location& at = std::source_location::current()) {
    require(result.status == expected, "exit " + std::to_string(result.status) + "\n" +
            result.out + result.err, at);
}

class Environment {
public:
    explicit Environment(std::string name) : name_(std::move(name)) {
        if (const auto* previous = std::getenv(name_.c_str())) previous_ = previous;
    }
    ~Environment() { set(previous_.value_or("")); }

    void set(const std::string& value) const {
#if defined(_WIN32)
        _putenv_s(name_.c_str(), value.c_str());
#else
        if (value.empty()) unsetenv(name_.c_str());
        else setenv(name_.c_str(), value.c_str(), 1);
#endif
    }

private:
    std::string name_;
    std::optional<std::string> previous_;
};

int mock_keelc(std::string_view command, const Arguments& args) {
    if (command == "fmt") return 0; // Leave Props ordering to keel-ui.
    if (command == "lint") {
        const bool directory = fs::is_directory(args.back());
        const auto file = fs::canonical(directory ? fs::path(args.back()) / "sema.keel" : fs::path(args.back()));
        std::string warnings;
        if (directory) {
            warnings = "{\"code\":\"W1000\",\"rule\":\"core-rule\",\"severity\":\"warning\","
                       "\"message\":\"core warning\",\"file\":" + json_quote(file.generic_string()) + '}';
        }
        std::cout << "{\"targets\":[{\"path\":" << json_quote(file.generic_string())
                  << "}],\"errors\":[],\"clean\":true,\"warnings\":[" << warnings << "]}\n";
        return 0;
    }
    if (args == Arguments{"--analysis-worker"}) {
        if (std::getenv("KEEL_UI_TEST_STALL")) {
            std::this_thread::sleep_for(std::chrono::seconds(6));
            return 2;
        }
        if (std::getenv("KEEL_UI_TEST_FALLBACK")) {
            std::cout << "unknown option\n";
            return 2;
        }
        for (std::string line; std::getline(std::cin, line);) {
            const auto request = JsonReader(line).read();
            const auto id = request.at("id").number<unsigned>().value();
            const auto entry = request.at("entry").text();
            const auto overlay = request.at("overlays").at(entry).text();
            require(request.at("filter").text() == "x.ui.view", "worker filter");
            const auto& changed = request.at("changed").items();
            require(changed.size() == 1 && changed.front().text() == entry, "worker changed path");
            const auto output = request.at("output").text();
            require(fs::path(entry).is_absolute() && fs::path(output).is_absolute(), "worker absolute paths");
            std::cout << "{\"id\":" << id;
            if (overlay.empty()) {
                std::cout << ",\"ok\":false,\"error\":\"missing source\",\"diagnostics\":[]";
            } else {
                write_file(output, std::to_string(id) + overlay);
                std::cout << ",\"ok\":true,\"output\":" << json_quote(output) << ",\"elapsed_ms\":0";
            }
            std::cout << "}" << std::endl;
        }
        return 0;
    }
    const auto emit = std::ranges::find_if(args, [](const auto& arg) { return arg.starts_with("--emit-analysis="); });
    if (emit == args.end()) return 2;
    if (std::ranges::find(args, "--analysis-filter=x.ui.view") != args.end() ||
        std::ranges::find(args, "--analysis-filter=x.ui.view,x.ui.state") != args.end()) {
        write_file(emit->substr(16), std::getenv("KEEL_UI_TEST_LEGACY_VIEW") ?
            R"({"schema":"keel.analysis.v1","functions":[]})" : "one-shot");
        return 0;
    }
    if (std::ranges::find(args, "--analysis-filter=view") != args.end()) {
        write_file(emit->substr(16), R"({"schema":"keel.analysis.v1","pointer_bytes":8,"functions":[
            {"name":"legacy_panel","annotations":[{"name":"view","qualified_name":"view"}]}
        ]})");
        return 0;
    }
    if (fs::path(args[0]).filename() == "sema.keel" && std::getenv("KEEL_UI_TEST_EFFECT")) {
        write_file(emit->substr(16), R"({"schema":"keel.analysis.v1","functions":[
            {"name":"fetch_user","qualified_name":"app.fetch_user","effects":{"may_suspend":true}}
        ]})");
        return 0;
    }
    return 1;
}

struct FormatCase {
    std::string_view name, source, formatted;
};

const FormatCase formats[] = {
    {"format.keel", R"(
@view
fn panel() -> UiNode {
    return Column(ColumnProps {
        children: [child],
        on_click: || refresh(),
        macos: macos_opts,
        style: Style { padding: padding, flex: 1.0 },
        text: "title",
    })
}
)", R"(@view
fn panel() -> UiNode {
    return Column(ColumnProps {
        text: "title",
        style: Style { padding: padding, flex: 1.0 },
        macos: macos_opts,
        on_click: || refresh(),
        children: [child],
    })
}
)"},
    {"nested.keel", R"(
@view
fn panel() -> UiNode {
    return Column(ColumnProps {
        children: [Text(TextProps {
            children: [],
            text: "hi",
            style: Style { flex: 1.0 },
        })],
        style: Style { flex: 1.0 },
    })
}
)", R"(@view
fn panel() -> UiNode {
    return Column(ColumnProps {
        children: [Text(TextProps {
            text: "hi",
            style: Style { flex: 1.0 },
            children: [],
        })],
        style: Style { flex: 1.0 },
    })
}
)"},
    {"spread.keel", R"(
@view
fn panel(base: ColumnProps) -> UiNode {
    return Column(ColumnProps {
        children: [],
        ..base,
        style: Style { flex: 1.0 },
    })
}
)", R"(@view
fn panel(base: ColumnProps) -> UiNode {
    return Column(ColumnProps {
        children: [],
        ..base,
        style: Style { flex: 1.0 },
    })
}
)"},
    {"comment.keel", R"(
@view
fn panel() -> UiNode {
    return Column(ColumnProps {
        children: [],
        // keep this annotation attached
        style: Style { flex: 1.0 },
    })
}
)", R"(@view
fn panel() -> UiNode {
    return Column(ColumnProps {
        children: [],
        // keep this annotation attached
        style: Style { flex: 1.0 },
    })
}
)"},
};

size_t position(std::string_view text, std::string_view needle, size_t start = 0) {
    const auto found = text.find(needle, start);
    require(found != text.npos, needle);
    return found;
}

void check_props_order(std::string_view name, std::string_view result) {
    if (name == "format.keel") {
        require(position(result, "text:") < position(result, "style:") &&
                position(result, "style:") < position(result, "macos:") &&
                position(result, "macos:") < position(result, "on_click:") &&
                position(result, "on_click:") < position(result, "children:"), "canonical order");
    } else if (name == "nested.keel") {
        const auto inner = position(result, "text: \"hi\"");
        require(position(result, "style:", inner) < position(result, "children:", inner), "nested order");
    } else if (name == "spread.keel") {
        require(position(result, "children:") < position(result, "..base") &&
                position(result, "..base") < position(result, "style:"), "spread order");
    } else {
        require(position(result, "children:") < position(result, "// keep") &&
                position(result, "// keep") < position(result, "style:"), "comment order");
    }
}

void test_format(const fs::path& tool, const fs::path& fixture, bool mock = false) {
    const auto directory = fixture / "fmt";
    fs::create_directory(directory);
    for (const auto& format : formats) {
        const auto file = directory / format.name;
        write_file(file, format.source);
        const auto preview = run_process(tool, {"fmt", "--stdout", file.string()});
        status(preview, 0);
        require(read_file(file) == format.source, "--stdout changed the input");
        check_props_order(format.name, preview.out);
        if (!mock) require(preview.out == format.formatted, "formatter bytes differ from Stage-1");
        const auto check = run_process(tool, {"fmt", "--check", file.string()});
        status(check, preview.out == format.source ? 0 : 1);
        require(read_file(file) == format.source, "--check changed the input");
        status(run_process(tool, {"fmt", file.string()}), 0);
        require(read_file(file) == preview.out, "fmt and --stdout differ");
        status(run_process(tool, {"fmt", "--check", file.string()}), 0);
    }

    for (const auto& format : formats) write_file(directory / format.name, format.source);
    status(run_process(tool, {"fmt", directory.string()}), 0);
    status(run_process(tool, {"fmt", "--check", directory.string()}), 0);
    for (const auto& format : formats) check_props_order(format.name, read_file(directory / format.name));
}

struct Finding {
    std::string_view code, rule, message, span;
    bool use_last = false;
};

constexpr Finding nesting{
    "W1220", "ui-max-nesting-depth",
    "View nesting depth 5 exceeds 4; extract a named private `@view` helper function.", "EProps"};
constexpr Finding compute{
    "W1221", "ui-inline-complex-compute",
    "Inline `match` in a Props field; hoist it to `let xxx = memo(|| ...)` at the top of the `@view` function.",
    "match"};
constexpr Finding click{
    "W1222", "ui-non-void-handler",
    "`on_click` returns `bool`; event handlers must return `void`. Move blocking guards into a "
    "reactive `Rx[bool]` property such as `can_pop`.", "on_click", true};
constexpr Finding open_handler{
    "W1222", "ui-non-void-handler",
    "`on_open` returns `bool`; event handlers must return `void`. Move blocking guards into a "
    "reactive `Rx[bool]` property such as `can_pop`.", "on_open"};
constexpr Finding map_key{
    "W1223", "ui-missing-list-key",
    "Dynamic `.map(...)` inside `@view` has no stable identity; use `Each` or `VirtualList` with a `key:` field.",
    ".map"};
constexpr Finding each_key{
    "W1223", "ui-missing-list-key",
    "`EachProps` requires a stable `key:` field so dynamic lists rebuild by identity.", "EachProps"};

Finding suspend(std::string_view span) {
    for (const auto& finding : {
        Finding{"W1224", "ui-suspending-view",
                "`@view` functions must not suspend or block; move `sleep` into a non-view task and update the view through a signal.", "sleep"},
        Finding{"W1224", "ui-suspending-view",
                "`@view` functions must not suspend or block; move `http` into a non-view task and update the view through a signal.", "http"},
        Finding{"W1224", "ui-suspending-view",
                "`@view` functions must not suspend or block; move `await` into a non-view task and update the view through a signal.", "await"},
        Finding{"W1224", "ui-suspending-view",
                "`@view` functions must not suspend or block; move `fetch_user` into a non-view task and update the view through a signal.", "fetch_user"},
    }) {
        if (finding.span == span) return finding;
    }
    throw std::invalid_argument("unknown suspension fixture");
}

struct LintCase {
    std::string_view name, source;
    std::optional<Finding> expected = {};
};

const LintCase lints[] = {
    {"clean.keel", R"(
@view
fn order_panel(state: ref OrderViewModel) -> UiNode {
    let header_title = memo(|| f"active orders: {state.total.get()}")
    return Column(ColumnProps {
        text: header_title.rx(),
        style: Style { padding: Edges.all(16), flex: 1.0 },
        macos: macos_opts,
        desktop: Some(DesktopProps { window_drag: true }),
        on_click: || refresh(),
        children: [
            Text(TextProps { text: header_title.rx(), font: FontToken.TitleMd }),
            VirtualList(VirtualListProps[OrderRowModel, OrderId] {
                items: state.orders,
                row_height: 56,
                key: |item| item.id,
                render_row: |item| order_row_card(item),
            }),
        ],
    })
}
)"},
    {"normal.keel", R"(
fn normal(rows: Vec[Row]) -> Vec[String] {
    let mut out = rows.map(|row| row.name)
    for row in rows {
        out.push(row.label)
    }
    match rows.len() {
        0 => { return [] },
        _ => {},
    }
    return out
}
)"},
    {"deep.keel", R"(
@view
fn deep() -> UiNode {
    return A(AProps {
        children: [B(BProps {
            children: [C(CProps {
                children: [D(DProps {
                    children: [E(EProps { children: [] })],
                })],
            })],
        })],
    })
}
)", nesting},
    {"shallow.keel", R"(
@view
fn shallow() -> UiNode {
    return A(AProps {
        children: [B(BProps {
            children: [C(CProps {
                children: [D(DProps { children: [] })],
            })],
        })],
    })
}
)"},
    {"inline.keel", R"(
@view
fn panel(state: State) -> UiNode {
    return Text(TextProps {
        text: match state.mode {
            Mode.A => "a",
            Mode.B => "b",
        },
        font: FontToken.Body,
    })
}
)", compute},
    {"inline_clean.keel", R"(
@view
fn panel(state: State) -> UiNode {
    let label = memo(|| match state.mode {
        Mode.A => "a",
        Mode.B => "b",
    })
    return Text(TextProps { text: label.rx(), font: FontToken.Body })
}
)"},
    {"handler.keel", R"(
struct ButtonProps {
    pub label: String,
    pub on_click: fn() -> void,
}

@view
fn panel() -> UiNode {
    return Button(ButtonProps {
        label: "save",
        on_click: || -> bool { return true },
    })
}
)", click},
    {"handler_decl.keel", R"(
struct DialogProps {
    pub on_open: fn() -> bool,
    pub on_close: fn() -> void,
}
)", open_handler},
    {"map.keel", R"(
@view
fn panel(rows: Vec[Row]) -> UiNode {
    return Column(ColumnProps {
        children: rows.map(|row| Text(TextProps { text: row.name })),
    })
}
)", map_key},
    {"each_missing.keel", R"(
@view
fn panel(rows: Vec[Row]) -> UiNode {
    return Each(EachProps[Row] {
        items: rows,
        render: |row| Text(TextProps { text: row.name }),
    })
}
)", each_key},
    {"each_keyed.keel", R"(
@view
fn panel(rows: Vec[Row]) -> UiNode {
    return Each(EachProps[Row] {
        items: rows,
        key: |row| row.id,
        render: |row| Text(TextProps { text: row.name }),
    })
}
)"},
    {"sleep.keel", R"(
@view
fn panel() -> UiNode {
    sleep(10)
    return Text(TextProps { text: "done" })
}
)", suspend("sleep")},
    {"http.keel", R"(
@view
fn panel() -> UiNode {
    let data = http.get("https://example.test")
    return Text(TextProps { text: data })
}
)", suspend("http")},
    {"await.keel", R"(
@view
fn panel() -> UiNode {
    await fetch()
    return Text(TextProps { text: "done" })
}
)", suspend("await")},
    {"sema.keel", R"(
@view
fn panel() -> UiNode {
    let user = fetch_user(42)
    return Text(TextProps { text: user.name })
}
)"},
    {"progressive.keel", R"(
@view
fn panel() -> UiNode {
    sleep(1)
    return Text(TextProps { text: "done" })
}
)", suspend("sleep")},
    {"json.keel", R"(
@view
fn panel() -> UiNode {
    sleep(1)
    return Text(TextProps { text: "done" })
}
)", suspend("sleep")},
};

void check_lint(const Json& warning, const Finding& expected, std::string_view source, const fs::path& file) {
    const auto offset = expected.use_last ? source.rfind(expected.span) : position(source, expected.span);
    const auto before = source.substr(0, offset);
    const auto line = static_cast<size_t>(std::ranges::count(before, '\n')) + 1;
    const auto last_line = before.rfind('\n');
    const auto col = last_line == before.npos ? offset + 1 : offset - last_line;
    const auto number = [&](std::string_view field) { return warning.at(field).number<size_t>(); };
    require(warning.at("code").text() == expected.code, warning.source);
    require(warning.at("rule").text() == expected.rule, warning.source);
    require(warning.at("severity").text() == "warning", warning.source);
    require(warning.at("message").text() == expected.message, warning.source);
    require(warning.at("file").text() == fs::canonical(file).generic_string(), warning.source);
    require(number("offset") == offset && number("length") == expected.span.size(), warning.source);
    require(number("line") == line && number("col") == col &&
            number("end_line") == line && number("end_col") == col + expected.span.size(), warning.source);
}

void test_lint(const fs::path& tool, const fs::path& fixture) {
    const LintCase* semantic = nullptr;
    for (const auto& lint : lints) {
        const auto file = fixture / lint.name;
        write_file(file, lint.source);
        const auto result = run_process(tool, {"lint", "--format=json", file.string()});
        status(result, 0);
        const auto report = JsonReader(result.out).read();
        const auto& warnings = report.at("warnings").items();
        require(warnings.size() == (lint.expected ? 1 : 0), result.out);
        if (lint.expected) check_lint(warnings.front(), *lint.expected, lint.source, file);
        if (lint.name == "sema.keel") semantic = &lint;
    }

    require(semantic, "missing semantic lint fixture");
    const auto directory = fixture / "effect";
    fs::create_directory(directory);
    const auto file = directory / semantic->name;
    write_file(file, semantic->source);
    const Environment effect("KEEL_UI_TEST_EFFECT");
    effect.set("1");
    const auto result = run_process(tool, {"lint", "--format=json", "--deny-warnings", directory.string()});
    status(result, 1);
    const auto report = JsonReader(result.out).read();
    const auto& warnings = report.at("warnings").items();
    require(warnings.size() == 2 && report.at("warning_count").number<int>() == 2 && !report.at("clean").flag(), result.out);
    require(warnings[0].at("code").text() == "W1000", result.out);
    check_lint(warnings[1], suspend("fetch_user"), semantic->source, file);
    const auto human = run_process(tool, {"lint", file.string()});
    status(human, 0);
    require(human.out.find("warning[W1224] ui-suspending-view") != std::string::npos, human.out);
}

void test_worker(const fs::path& fixture) {
    const KeelcClient client({});
    const auto entry = fixture / "sema.keel";
    const auto output = fixture / "analysis.json";
    KeelcAnalysisWorker worker(client);
    status(worker.check(entry, output, "x.ui.view", {{entry.string(), "first edit"}}, {entry}), 0);
    require(read_file(output) == "1first edit", "worker did not receive the first overlay");
    const auto failed = worker.check(entry, output, "x.ui.view", {}, {entry});
    status(failed, 1);
    require(JsonReader(failed.err).read().at("error").text() == "missing source", "worker error lost");
    require(!fs::exists(output), "failed check reused a stale analysis file");
    status(worker.check(entry, output, "x.ui.view", {{entry.string(), "second edit"}}, {entry}), 0);
    require(read_file(output) == "3second edit", "worker session did not survive a check error");

    const Environment fallback("KEEL_UI_TEST_FALLBACK");
    fallback.set("1");
    KeelcAnalysisWorker old_compiler(client);
    status(old_compiler.check(entry, output, "x.ui.view"), 0);
    require(read_file(output) == "one-shot", "unsupported worker did not fall back to a one-shot check");
    fallback.set("");
    status(old_compiler.check(entry, output, "x.ui.view"), 0);
    require(read_file(output) == "one-shot", "unsupported worker was retried");
    const Environment legacy_view("KEEL_UI_TEST_LEGACY_VIEW");
    legacy_view.set("1");
    const auto recovered = old_compiler.check(entry, output, "x.ui.view,x.ui.state");
    status(recovered, 0);
    require(recovered.legacy_bundled_sources.has_value() &&
            JsonReader(read_file(output)).read().at("functions").items().size() == 1,
            "legacy annotation was dropped");
}

void test_worker_write_timeout(const fs::path& fixture) {
    using namespace std::chrono_literals;
    const Environment stall("KEEL_UI_TEST_STALL");
    stall.set("1");
    const KeelcClient client({});
    KeelcAnalysisWorker worker(client, 300ms);
    const auto entry = fixture / "stalled.keel";
    const auto output = fixture / "timeout.json";
    const auto start = std::chrono::steady_clock::now();
    status(worker.check(entry, output, "x.ui.view", {{entry.string(), std::string(4 * 1024 * 1024, ' ')}}, {entry}), 0);
    require(std::chrono::steady_clock::now() - start < 4s, "stalled worker write exceeded its deadline");
    require(read_file(output) == "one-shot", "write timeout did not fall back to one-shot analysis");
}

void test_sim_and_dev(const fs::path& tool, const fs::path& simulator, const fs::path& fixture) {
    using namespace keel::view_backend;
    const auto directory = fixture / "preview";
    fs::create_directory(directory);
    const auto hir = directory / "hello.view_hir.json";
    ViewHirUnit unit;
    unit.view_id = 42;
    unit.module = "sample";
    unit.fn_name = "hello";
    unit.target_abi_id = 65536 + sizeof(void*);
    ViewNode node{};
    node.structural_slot_id = 1;
    node.primitive = PrimitiveKind::Text;
    node.props = {{PropertyId::Text, DirtyTier::DIRTY_LAYOUT, {CodecId::GermanString24, 0, "Hello CLI"}}};
    unit.templates = {{0, {node}}};
    write_file(hir, serialize_view_hir_json(unit));

    const auto trace = run_process(tool, {"sim", "--trace", hir.string()});
    if (simulator.empty()) {
        status(trace, 2);
        require(trace.err.find("KEEL_ENABLE_UI_SIM=ON") != std::string::npos, trace.err);
    } else {
        status(trace, 0);
        const auto reference = run_process(simulator, {"--trace", hir.string()});
        status(reference, 0);
        require(!trace.out.empty() && trace.out == reference.out, "simulator trace differs");
    }

    const auto dev = run_process(tool, {"dev", directory.string(), "--port", "0", "--agent-stream", "--once"});
    status(dev, 0);
    const auto ready = JsonReader(dev.out).read();
    require(ready.at("event").text() == "dev_ready" &&
            ready.at("port").number<unsigned>().value_or(0) != 0, dev.out);
}

} // namespace

int main(int argc, char** argv) {
    try {
        if (argc >= 2) {
            const std::string_view mode = argv[1];
            if (mode == "fmt" || mode == "lint" || mode == "check")
                return mock_keelc(mode, Arguments(argv + 2, argv + argc));
        }
        require(argc == 4, "expected paths to keel-ui, keelc, and the optional simulator");
        const fs::path tool = fs::absolute(argv[1]);
        const fs::path compiler = fs::absolute(argv[2]);
        const fs::path simulator = argv[3];
        const ScratchDirectory fixture;
        const Environment compiler_override("KEELC_BIN");
        compiler_override.set("");
        const auto help = run_process(tool, {"--help"});
        status(help, 0);
        for (const auto command : {"check", "dev", "fmt", "lint", "sim", "build"})
            require(help.out.find(command) != std::string::npos, help.out);
        const auto direct_short = run_process(tool, {"-h"});
        status(direct_short, 0);
        require(direct_short.out == help.out, direct_short.out);
        const auto dispatched = run_process(compiler, {"ui", "--help"});
        status(dispatched, 0);
        require(dispatched.out == help.out, dispatched.out);
        test_format(tool, fixture.path());
        test_sim_and_dev(tool, simulator, fixture.path());

        compiler_override.set(fs::absolute(argv[0]).string());
        test_format(tool, fixture.path(), true);
        test_lint(tool, fixture.path());
        test_worker(fixture.path());
        test_worker_write_timeout(fixture.path());
        std::cout << "keel-ui CLI tests passed\n";
        return 0;
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
