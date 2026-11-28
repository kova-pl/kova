#include "keel/build/lint_tool.hpp"

#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <random>
#include <source_location>
#include <string>
#include <string_view>

namespace {

namespace fs = std::filesystem;
using keel::driver::detail::run_process;
using keel::sema::JsonReader;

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

void test_ui_handler_lint(const fs::path& compiler, const TempDirectory& fixture) {
    constexpr std::string_view source = R"(
struct PanelProps { on_click: fn() -> bool }
)";
    const auto file = fixture.write("handlers.keel", source);
    const auto core = run_process(compiler.string(), {"lint", "--format=json", file.string()});
    check(core.status == 0);
    const auto core_report = JsonReader(core.out).read();
    for (const auto& warning : core_report.at("warnings").items()) {
        check(!warning.at("code").text().starts_with("W122"));
    }

    const auto ui = run_process(compiler.string(), {"ui", "lint", "--format=json", file.string()});
    check(ui.status == 0);
    const auto ui_report = JsonReader(ui.out).read();
    const auto& warnings = ui_report.at("warnings").items();
    const auto warning = std::ranges::find_if(warnings, [](const auto& item) {
        return item.at("code").text() == "W1222";
    });
    check(warning != warnings.end());
    check(warning->at("offset").number<std::size_t>() == source.find("on_click"));
    check(warning->at("length").number<std::size_t>() == std::string_view("on_click").size());
}

std::size_t position_of(const std::string& source, std::string_view needle) {
    const auto position = source.find(needle);
    check(position != std::string::npos);
    return position;
}

void test_formatter_canonical_order(const fs::path& compiler, const TempDirectory& fixture) {
    const auto file = fixture.write("format.keel", R"(
@x.ui.view
fn panel() -> UiNode {
    return Column(ColumnProps {
        children: [child],
        on_click: || refresh(),
        macos: macos_opts,
        style: Style { padding: padding, flex: 1.0 },
        text: "title",
    })
}
)");
    const auto first = run_process(compiler.string(),
                                                 {"ui", "fmt", file.string()}, fixture.path.string());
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

    const auto second = run_process(compiler.string(),
                                                  {"ui", "fmt", file.string()}, fixture.path.string());
    check(second.status == 0, std::source_location::current());
    check(TempDirectory::read(file) == formatted);
}

void test_formatter_nested_order(const fs::path& compiler, const TempDirectory& fixture) {
    const auto file = fixture.write("nested.keel", R"(
@x.ui.view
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
    const auto result = run_process(compiler.string(),
                                                  {"ui", "fmt", file.string()}, fixture.path.string());
    check(result.status == 0, std::source_location::current());
    const auto formatted = TempDirectory::read(file);
    const auto inner = formatted.find("text: \"hi\"");
    check(inner != std::string::npos);
    check(formatted.find("style:", inner) != std::string::npos);
    check(formatted.find("children:", inner) > formatted.find("style:", inner));
}

void test_formatter_preserves_effectful_children(const fs::path& compiler, const TempDirectory& fixture) {
    const auto file = fixture.write("effectful.keel", R"(
fn panel(child: UiNode) -> UiNode {
    let mut gap = 0
    let first = Row(RowProps {
        children: [if true { gap += 1; child } else { child }],
        gap: gap,
    })
    return Row(RowProps {
        children: [update_gap(child)],
        gap: gap,
    })
}
)");
    const auto result = run_process(compiler.string(), {"ui", "fmt", file.string()}, fixture.path.string());
    check(result.status == 0);
    const auto formatted = TempDirectory::read(file);
    const auto second = formatted.find("return Row");
    check(second != std::string::npos);
    for (const auto part : {formatted.substr(0, second), formatted.substr(second)})
        check(position_of(part, "children:") < position_of(part, "gap:"));
}

void test_formatter_spread_is_anchored(const fs::path& compiler,
                                       const TempDirectory& fixture) {
    const auto source = R"(
@x.ui.view
fn panel(base: ColumnProps) -> UiNode {
    return Column(ColumnProps {
        children: [],
        ..base,
        style: Style { flex: 1.0 },
    })
}
)";
    const auto file = fixture.write("spread.keel", source);
    const auto result = run_process(compiler.string(),
                                                  {"ui", "fmt", file.string()}, fixture.path.string());
    check(result.status == 0, std::source_location::current());
    const auto formatted = TempDirectory::read(file);
    const auto children_at = position_of(formatted, "children:");
    const auto spread_at = position_of(formatted, "..base");
    const auto style_at = position_of(formatted, "style:");
    check(children_at < spread_at);
    check(spread_at < style_at);

    const auto second = run_process(compiler.string(),
                                                  {"ui", "fmt", file.string()}, fixture.path.string());
    check(second.status == 0, std::source_location::current());
    check(TempDirectory::read(file) == formatted);
}

void test_formatter_comments_disable_reorder(const fs::path& compiler,
                                             const TempDirectory& fixture) {
    const auto file = fixture.write("comment.keel", R"(
@x.ui.view
fn panel() -> UiNode {
    return Column(ColumnProps {
        children: [],
        // keep this annotation attached
        style: Style { flex: 1.0 },
    })
}
)");
    const auto result = run_process(compiler.string(),
                                                  {"ui", "fmt", file.string()}, fixture.path.string());
    check(result.status == 0, std::source_location::current());
    const auto formatted = TempDirectory::read(file);
    check(position_of(formatted, "children:") < position_of(formatted, "style:"));
}

}  // namespace

int main(int argc, char** argv) {
    check(argc == 2);
    const fs::path compiler = fs::absolute(argv[1]);
    TempDirectory fixture;

    test_ui_handler_lint(compiler, fixture);
    test_formatter_canonical_order(compiler, fixture);
    test_formatter_nested_order(compiler, fixture);
    test_formatter_preserves_effectful_children(compiler, fixture);
    test_formatter_spread_is_anchored(compiler, fixture);
    test_formatter_comments_disable_reorder(compiler, fixture);
    std::cout << "ui fmt/lint tests passed\n";
    return 0;
}
