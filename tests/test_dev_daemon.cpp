#include "keel/dev/dev_daemon.hpp"

#include <chrono>
#include <cstdlib>
#include <fstream>
#include <iostream>
#include <random>
#include <source_location>
#include <string_view>

namespace {

namespace fs = std::filesystem;
using namespace keel::dev;

void check(bool condition, std::string_view message = "check failed",
           const std::source_location location = std::source_location::current()) {
    if (condition) return;
    std::cerr << location.file_name() << ':' << location.line() << ": " << message << '\n';
    std::exit(EXIT_FAILURE);
}

class TempWorkspace {
public:
    TempWorkspace() {
        std::random_device random;
        do {
            root = fs::temp_directory_path() / ("keel-dev-daemon-" + std::to_string(random()));
        } while (!fs::create_directory(root));
    }

    ~TempWorkspace() {
        std::error_code error;
        fs::remove_all(root, error);
    }

    void write(const fs::path& path, std::string_view contents) {
        const auto file = root / path;
        fs::create_directories(file.parent_path());
        {
            std::ofstream out(file, std::ios::binary);
            out << contents;
            out.close();
            check(bool(out), "writing workspace fixture failed");
        }
        // Give rapid same-length saves distinct timestamps on coarse filesystems.
        fs::last_write_time(file, stamp += std::chrono::seconds(2));
    }

    fs::path root;

private:
    fs::file_time_type stamp = fs::file_time_type::clock::now();
};

std::string source(std::string_view text, std::string_view padding,
                   std::string_view business, std::string_view fields) {
    return "package ui.card\n"
           "struct AppStore { " + std::string(fields) + " }\n"
           "@pure fn card_style() -> ui.Style { return Style { padding: " + std::string(padding) + " } }\n"
           "@view\npub fn card() -> View { return Text { text: " + std::string(text) + " } }\n"
           "fn update() -> i32 { return " + std::string(business) + " }\n";
}

void test_workspace_watcher() {
    TempWorkspace workspace;
    const fs::path file = "ui/card/card.keel";
    const auto initial = source(R"(f"card {format("}")}")", "8", "2", "count: Signal[i32]");
    workspace.write(file, initial);
    workspace.write("ui/card/card.view_hir.json", "{}");
    workspace.write("ui/ignored.txt", "not a watched input");

    const DevCompileTarget card{"ui.card", "card"};
    WorkspaceWatcher watcher(workspace.root, {{"ui", {"ui", "shell"}}, {"ui/card/", card}});
    const auto& first = watcher.scan();
    check(first.size() == 2 && first.front().path == file &&
          first.front().target == card && first.back().target == card);
    check(first.back().kind == WorkspaceEditKind::ViewHir);
    watcher.accept();
    check(watcher.scan().empty());

    workspace.write(file, initial);
    check(watcher.scan().empty(), "same bytes with a new timestamp must be ignored");
    watcher.accept();

    const auto classify = [&](std::string contents, WorkspaceEditKind expected,
                              std::vector<std::string> dirty = {}) {
        workspace.write(file, contents);
        const auto& edits = watcher.scan();
        check(edits.size() == 1 && edits.front().path == file && edits.front().target == card);
        check(edits.front().kind == expected);
        check(edits.front().dirty_functions == dirty);
        check(watcher.scan().front().kind == expected, "unaccepted changes must be retried");
        watcher.accept();
    };

    classify(source(R"(f"tile {format("}")}")", "8", "2", "count: Signal[i32]"),
             WorkspaceEditKind::View, {"card"});
    classify(source(R"(f"tile {format("}")}")", "9", "2", "count: Signal[i32]"),
             WorkspaceEditKind::View, {"card_style"});
    classify(source(R"(f"tile {format("}")}")", "9", "3", "count: Signal[i32]"),
             WorkspaceEditKind::Logic);
    classify(source(R"(f"tile {format("}")}")", "9", "3", "count: Signal[i32], other: i32 = 0"),
             WorkspaceEditKind::StateLayout);
    classify(source(R"(f"tile {format("}")}")", "9", "3", "count: Signal[i32], other: i32 = 1"),
             WorkspaceEditKind::Logic);
    classify(source(R"(f"tile {format("}")}")", "9", "3", "other: i32 = 1\n count: Signal[i32]"),
             WorkspaceEditKind::StateLayout);
    classify(source(R"(f"tile {format("}")}")", "9", "3", "count: Signal[i32]"),
             WorkspaceEditKind::StateLayout);
    classify("// @view fn fake() {}\n" +
              source(R"(f"tile {format("}")}")", "9", "3", "count: Signal[i32]"),
             WorkspaceEditKind::Unchanged);

    fs::remove(workspace.root / "ui/card/card.view_hir.json");
    const auto& removed = watcher.scan();
    check(removed.size() == 1 && removed.front().kind == WorkspaceEditKind::ViewHir &&
          !removed.front().contents);
}

} // namespace

int main() {
    test_workspace_watcher();
}
