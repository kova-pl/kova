#include "keel/build/lint_tool.hpp"

#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <random>
#include <set>
#include <source_location>
#include <string>
#include <string_view>
#include <vector>

namespace {

namespace fs = std::filesystem;
using keel::driver::Stage1Effects;
using keel::driver::Stage1Lint;
using keel::driver::Stage1Snapshot;
using keel::driver::detail::SourceFileModel;
using keel::driver::detail::load_source_model;
using keel::driver::detail::ui_lints_for;

void check(bool condition, const std::source_location location = std::source_location::current()) {
    if (condition) return;
    std::cerr << location.file_name() << ':' << location.line() << ": check failed\n";
    std::exit(EXIT_FAILURE);
}

class TempDirectory {
public:
    TempDirectory() {
        std::random_device random;
        for (int attempt = 0; attempt < 32; ++attempt) {
            path = fs::temp_directory_path() /
                ("keel-ui-fmt-lint-" + std::to_string(random()) + "-" + std::to_string(attempt));
            std::error_code error;
            if (fs::create_directory(path, error)) return;
        }
        throw std::runtime_error("could not create UI fmt/lint fixture directory");
    }

    ~TempDirectory() {
        std::error_code error;
        fs::remove_all(path, error);
    }

    TempDirectory(const TempDirectory&) = delete;
    TempDirectory& operator=(const TempDirectory&) = delete;

    fs::path write(const std::string& name, std::string_view contents) const {
        const auto file = path / name;
        std::ofstream output(file, std::ios::binary | std::ios::trunc);
        output.write(contents.data(), static_cast<std::streamsize>(contents.size()));
        output.close();
        check(static_cast<bool>(output), std::source_location::current());
        return file;
    }

    static std::string read(const fs::path& file) {
        std::ifstream input(file, std::ios::binary);
        check(static_cast<bool>(input), std::source_location::current());
        std::string contents{std::istreambuf_iterator<char>(input),
                             std::istreambuf_iterator<char>()};
        return contents;
    }

    fs::path path;
};

std::vector<Stage1Lint> lint_source(const fs::path& file,
                                    const Stage1Snapshot* snapshot = nullptr) {
    const auto model = load_source_model(file.string(), file.filename().string());
    std::vector<Stage1Lint> lints;
    ui_lints_for(model, snapshot, lints);
    return lints;
}

const Stage1Lint* find_rule(const std::vector<Stage1Lint>& lints, std::string_view rule) {
    for (const auto& lint : lints) {
        if (lint.rule == rule) return &lint;
    }
    return nullptr;
}

std::size_t count_rule(const std::vector<Stage1Lint>& lints, std::string_view rule) {
    std::size_t count = 0;
    for (const auto& lint : lints) {
        if (lint.rule == rule) ++count;
    }
    return count;
}

void check_span(const Stage1Lint& lint, std::string_view source, std::string_view needle,
                std::source_location location = std::source_location::current()) {
    const auto offset = source.find(needle);
    check(offset != std::string_view::npos, location);
    check(lint.offset == static_cast<int64_t>(offset), location);
    check(lint.length == static_cast<int64_t>(needle.size()), location);
}

void check_span_last(const Stage1Lint& lint, std::string_view source, std::string_view needle,
                     std::source_location location = std::source_location::current()) {
    const auto offset = source.rfind(needle);
    check(offset != std::string_view::npos, location);
    check(lint.offset == static_cast<int64_t>(offset), location);
    check(lint.length == static_cast<int64_t>(needle.size()), location);
}

constexpr std::string_view kCleanView = R"(
@view
fn order_panel(state: ref OrderViewModel) -> UiNode {
    let header_title = memo(|| f"active orders: {state.total.get()}")
    return Column(ColumnProps {
        text: header_title.rx(),
        style: Style { padding: Edges.all(16), flex: 1.0 },
        macos: Some(MacOsProps { backdrop: MacBackdrop.HeaderView }),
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
)";

void test_clean_view_has_no_ui_lints(const TempDirectory& fixture) {
    const auto file = fixture.write("clean.keel", kCleanView);
    const auto lints = lint_source(file);
    for (const auto& lint : lints) {
        check(lint.rule.rfind("ui-", 0) != 0);
    }
}

void test_non_view_code_has_no_ui_lints(const TempDirectory& fixture) {
    const auto file = fixture.write("normal.keel", R"(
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
)");
    const auto lints = lint_source(file);
    for (const auto& lint : lints) {
        check(lint.rule.rfind("ui-", 0) != 0);
    }
}

void test_max_nesting_depth(const TempDirectory& fixture) {
    const auto source = R"(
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
)";
    const auto file = fixture.write("deep.keel", source);
    const auto lints = lint_source(file);
    const auto* lint = find_rule(lints, "ui-max-nesting-depth");
    check(lint != nullptr);
    check_span(*lint, source, "EProps");
    check(lint->line == 8);
    check(lint->message.find("@view") != std::string::npos);
}

void test_max_nesting_depth_boundary(const TempDirectory& fixture) {
    const auto source = R"(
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
)";
    const auto file = fixture.write("shallow.keel", source);
    check(find_rule(lint_source(file), "ui-max-nesting-depth") == nullptr);
}

void test_inline_complex_compute(const TempDirectory& fixture) {
    const auto source = R"(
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
)";
    const auto file = fixture.write("inline.keel", source);
    const auto lints = lint_source(file);
    const auto* lint = find_rule(lints, "ui-inline-complex-compute");
    check(lint != nullptr);
    check_span(*lint, source, "match");
    check(lint->message.find("memo") != std::string::npos);
}

void test_inline_compute_clean(const TempDirectory& fixture) {
    const auto file = fixture.write("inline_clean.keel", R"(
@view
fn panel(state: State) -> UiNode {
    let label = memo(|| match state.mode {
        Mode.A => "a",
        Mode.B => "b",
    })
    return Text(TextProps { text: label.rx(), font: FontToken.Body })
}
)");
    check(find_rule(lint_source(file), "ui-inline-complex-compute") == nullptr);
}

void test_non_void_handler_literal(const TempDirectory& fixture) {
    const auto source = R"(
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
)";
    const auto file = fixture.write("handler.keel", source);
    const auto lints = lint_source(file);
    check(count_rule(lints, "ui-non-void-handler") == 1);
    const auto* lint = find_rule(lints, "ui-non-void-handler");
    check(lint != nullptr);
    check_span_last(*lint, source, "on_click");
    check(lint->message.find("Rx[bool]") != std::string::npos);
}

void test_non_void_handler_declaration(const TempDirectory& fixture) {
    const auto source = R"(
struct DialogProps {
    pub on_open: fn() -> bool,
    pub on_close: fn() -> void,
}
)";
    const auto file = fixture.write("handler_decl.keel", source);
    const auto lints = lint_source(file);
    check(count_rule(lints, "ui-non-void-handler") == 1);
    const auto* lint = find_rule(lints, "ui-non-void-handler");
    check(lint != nullptr);
    check_span(*lint, source, "on_open");
}

void test_missing_list_key_map(const TempDirectory& fixture) {
    const auto source = R"(
@view
fn panel(rows: Vec[Row]) -> UiNode {
    return Column(ColumnProps {
        children: rows.map(|row| Text(TextProps { text: row.name })),
    })
}
)";
    const auto file = fixture.write("map.keel", source);
    const auto lints = lint_source(file);
    const auto* lint = find_rule(lints, "ui-missing-list-key");
    check(lint != nullptr);
    check_span(*lint, source, ".map");
    check(lint->message.find("key") != std::string::npos);
}

void test_missing_list_key_each_props(const TempDirectory& fixture) {
    const auto source = R"(
@view
fn panel(rows: Vec[Row]) -> UiNode {
    return Each(EachProps[Row] {
        items: rows,
        render: |row| Text(TextProps { text: row.name }),
    })
}
)";
    const auto file = fixture.write("each_missing.keel", source);
    const auto lints = lint_source(file);
    const auto* lint = find_rule(lints, "ui-missing-list-key");
    check(lint != nullptr);
    check_span(*lint, source, "EachProps");
}

void test_missing_list_key_positive(const TempDirectory& fixture) {
    const auto source = R"(
@view
fn panel(rows: Vec[Row]) -> UiNode {
    return Each(EachProps[Row] {
        items: rows,
        key: |row| row.id,
        render: |row| Text(TextProps { text: row.name }),
    })
}
)";
    const auto file = fixture.write("each_keyed.keel", source);
    check(find_rule(lint_source(file), "ui-missing-list-key") == nullptr);
}

void test_suspending_view_source_patterns(const TempDirectory& fixture) {
    const auto sleep_source = R"(
@view
fn panel() -> UiNode {
    sleep(10)
    return Text(TextProps { text: "done" })
}
)";
    const auto sleep_file = fixture.write("sleep.keel", sleep_source);
    const auto sleep_lints = lint_source(sleep_file);
    const auto* sleep_lint = find_rule(sleep_lints, "ui-suspending-view");
    check(sleep_lint != nullptr);
    check_span(*sleep_lint, sleep_source, "sleep");

    const auto http_source = R"(
@view
fn panel() -> UiNode {
    let data = http.get("https://example.test")
    return Text(TextProps { text: data })
}
)";
    const auto http_file = fixture.write("http.keel", http_source);
    const auto http_lints = lint_source(http_file);
    const auto* http_lint = find_rule(http_lints, "ui-suspending-view");
    check(http_lint != nullptr);
    check_span(*http_lint, http_source, "http");

    const auto await_source = R"(
@view
fn panel() -> UiNode {
    await fetch()
    return Text(TextProps { text: "done" })
}
)";
    const auto await_file = fixture.write("await.keel", await_source);
    const auto await_lints = lint_source(await_file);
    const auto* await_lint = find_rule(await_lints, "ui-suspending-view");
    check(await_lint != nullptr);
    check_span(*await_lint, await_source, "await");
}

void test_suspending_view_sema_effects(const TempDirectory& fixture) {
    const auto source = R"(
@view
fn panel() -> UiNode {
    let user = fetch_user(42)
    return Text(TextProps { text: user.name })
}
)";
    const auto file = fixture.write("sema.keel", source);
    // Source-only mode cannot know that `fetch_user` suspends.
    check(find_rule(lint_source(file), "ui-suspending-view") == nullptr);

    Stage1Snapshot snapshot;
    snapshot.schema_version = 2;
    Stage1Effects effect;
    effect.function = "app::fetch_user";
    effect.may_suspend = true;
    snapshot.inferred_effects.push_back(effect);
    const auto lints = lint_source(file, &snapshot);
    const auto* lint = find_rule(lints, "ui-suspending-view");
    check(lint != nullptr);
    check_span(*lint, source, "fetch_user");
}

void test_progressive_integration_source_only(const TempDirectory& fixture) {
    const auto source = R"(
@view
fn panel() -> UiNode {
    sleep(1)
    return Text(TextProps { text: "done" })
}
)";
    const auto file = fixture.write("progressive.keel", source);
    const auto model = load_source_model(file.string(), file.filename().string());
    const auto lints = keel::driver::detail::progressive_lints_for(model, false, nullptr);
    check(find_rule(lints, "ui-suspending-view") != nullptr);
}

void test_structured_json_diagnostic(const TempDirectory& fixture) {
    const auto source = R"(
@view
fn panel() -> UiNode {
    sleep(1)
    return Text(TextProps { text: "done" })
}
)";
    const auto file = fixture.write("json.keel", source);
    const auto lints = lint_source(file);
    const auto* lint = find_rule(lints, "ui-suspending-view");
    check(lint != nullptr);
    const auto json = keel::driver::detail::lint_json(*lint, lint->file, nullptr);
    check(json.find("\"rule\":\"ui-suspending-view\"") != std::string::npos);
    check(json.find("\"offset\":" + std::to_string(lint->offset)) != std::string::npos);
}

std::size_t position_of(const std::string& source, std::string_view needle) {
    const auto position = source.find(needle);
    check(position != std::string::npos);
    return position;
}

void test_formatter_canonical_order(const fs::path& compiler, const TempDirectory& fixture) {
    const auto file = fixture.write("format.keel", R"(
@view
fn panel() -> UiNode {
    return Column(ColumnProps {
        children: [Text(TextProps { text: "hi" })],
        on_click: || refresh(),
        macos: Some(MacOsProps { backdrop: MacBackdrop.HeaderView }),
        style: Style { padding: Edges.all(16), flex: 1.0 },
        text: "title",
    })
}
)");
    const auto first = keel::driver::detail::run_process(compiler.string(),
                                                 {"fmt", file.string()}, fixture.path.string());
    check(first.status == 0, std::source_location::current());
    const auto formatted = TempDirectory::read(file);
    const auto text_at = position_of(formatted, "text:");
    const auto style_at = position_of(formatted, "style:");
    const auto macos_at = position_of(formatted, "macos:");
    const auto click_at = position_of(formatted, "on_click:");
    const auto children_at = position_of(formatted, "children:");
    check(text_at < style_at);
    check(style_at < macos_at);
    check(macos_at < click_at);
    check(click_at < children_at);

    const auto second = keel::driver::detail::run_process(compiler.string(),
                                                  {"fmt", file.string()}, fixture.path.string());
    check(second.status == 0, std::source_location::current());
    check(TempDirectory::read(file) == formatted);
}

void test_formatter_nested_order(const fs::path& compiler, const TempDirectory& fixture) {
    const auto file = fixture.write("nested.keel", R"(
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
)");
    const auto result = keel::driver::detail::run_process(compiler.string(),
                                                  {"fmt", file.string()}, fixture.path.string());
    check(result.status == 0, std::source_location::current());
    const auto formatted = TempDirectory::read(file);
    const auto inner = formatted.find("text: \"hi\"");
    check(inner != std::string::npos);
    check(formatted.find("style:", inner) != std::string::npos);
    check(formatted.find("children:", inner) > formatted.find("style:", inner));
}

void test_formatter_spread_is_anchored(const fs::path& compiler,
                                       const TempDirectory& fixture) {
    const auto source = R"(
@view
fn panel(base: ColumnProps) -> UiNode {
    return Column(ColumnProps {
        children: [],
        ..base,
        style: Style { flex: 1.0 },
    })
}
)";
    const auto file = fixture.write("spread.keel", source);
    const auto result = keel::driver::detail::run_process(compiler.string(),
                                                  {"fmt", file.string()}, fixture.path.string());
    check(result.status == 0, std::source_location::current());
    const auto formatted = TempDirectory::read(file);
    const auto children_at = position_of(formatted, "children:");
    const auto spread_at = position_of(formatted, "..base");
    const auto style_at = position_of(formatted, "style:");
    check(children_at < spread_at);
    check(spread_at < style_at);

    const auto second = keel::driver::detail::run_process(compiler.string(),
                                                  {"fmt", file.string()}, fixture.path.string());
    check(second.status == 0, std::source_location::current());
    check(TempDirectory::read(file) == formatted);
}

void test_formatter_comments_disable_reorder(const fs::path& compiler,
                                             const TempDirectory& fixture) {
    const auto file = fixture.write("comment.keel", R"(
@view
fn panel() -> UiNode {
    return Column(ColumnProps {
        children: [],
        // keep this annotation attached
        style: Style { flex: 1.0 },
    })
}
)");
    const auto result = keel::driver::detail::run_process(compiler.string(),
                                                  {"fmt", file.string()}, fixture.path.string());
    check(result.status == 0, std::source_location::current());
    const auto formatted = TempDirectory::read(file);
    check(position_of(formatted, "children:") < position_of(formatted, "style:"));
}

}  // namespace

int main(int argc, char** argv) {
    check(argc == 2);
    const fs::path compiler = fs::absolute(argv[1]);
    TempDirectory fixture;

    test_clean_view_has_no_ui_lints(fixture);
    test_non_view_code_has_no_ui_lints(fixture);
    test_max_nesting_depth(fixture);
    test_max_nesting_depth_boundary(fixture);
    test_inline_complex_compute(fixture);
    test_inline_compute_clean(fixture);
    test_non_void_handler_literal(fixture);
    test_non_void_handler_declaration(fixture);
    test_missing_list_key_map(fixture);
    test_missing_list_key_each_props(fixture);
    test_missing_list_key_positive(fixture);
    test_suspending_view_source_patterns(fixture);
    test_suspending_view_sema_effects(fixture);
    test_progressive_integration_source_only(fixture);
    test_structured_json_diagnostic(fixture);
    test_formatter_canonical_order(compiler, fixture);
    test_formatter_nested_order(compiler, fixture);
    test_formatter_spread_is_anchored(compiler, fixture);
    test_formatter_comments_disable_reorder(compiler, fixture);
    std::cout << "ui fmt/lint tests passed\n";
    return 0;
}
