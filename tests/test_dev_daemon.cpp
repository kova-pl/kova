#include "keel/dev/dev_daemon.hpp"
#include "keel/view_backend/kview_verifier.hpp"

#include <algorithm>
#include <bit>
#include <charconv>
#include <chrono>
#include <cstdlib>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <random>
#include <source_location>
#include <string_view>

namespace {

namespace fs = std::filesystem;
using namespace keel::dev;
using namespace keel::view_backend;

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

PropertyWrite property(PropertyId id, uint64_t bits, std::string text = {}) {
    const auto* schema = property_schema(id);
    return {id, schema->dirty_tier, {schema->codec_id, bits, std::move(text)}};
}

ViewHirUnit make_view(uint64_t id, std::string module, float padding, uint32_t color, std::string text) {
    ViewHirUnit unit;
    unit.view_id = id;
    unit.module = std::move(module);
    unit.fn_name = "card";
    unit.target_abi_id = target_abi_id(8);
    unit.state_layout_fingerprint = compute_state_layout_fingerprint(unit.target_abi_id, {});
    unit.style_constants = {{{property(PropertyId::Color, color),
                              property(PropertyId::Padding, std::bit_cast<uint32_t>(padding))}}};
    ViewNode label;
    label.structural_slot_id = 1;
    label.primitive = PrimitiveKind::Text;
    label.style_idx = 0;
    label.props.push_back(property(PropertyId::Text, 0, std::move(text)));
    unit.templates = {{0, {std::move(label)}}};
    return unit;
}

void import_child(ViewHirUnit& parent, const ViewHirUnit& child, uint32_t slot) {
    parent.templates.front().nodes.front().children.push_back({
        ChildKind::View, static_cast<uint32_t>(parent.child_imports.size()), kNoIndex, slot, {},
    });
    parent.child_imports.push_back({child.view_id, 0x1234, child.module});
}

void verify_wire(const DevCachedView& output, const ViewHirUnit& unit) {
    ViewHostRegistry registry;
    registry.target_abi_id = unit.target_abi_id;
    registry.state_layout_fingerprint = unit.state_layout_fingerprint;
    registry.field_imports = unit.field_imports;
    registry.child_imports = unit.child_imports;
    const auto verified = verify_kview_module(output.kview_bytes, registry, false);
    check(bool(verified), verified.diagnostic);
    check(verified.module->section(SectionTag::HTML).has_value());
}

std::string_view after(std::string_view source, std::string_view prefix) {
    const auto pos = source.find(prefix);
    check(pos != source.npos, "fixture edit is missing the expected field");
    return source.substr(pos + prefix.size());
}

uint32_t read_number(std::string_view text, int base) {
    uint32_t value = 0;
    const auto parsed = std::from_chars(text.data(), text.data() + text.size(), value, base);
    check(parsed.ec == std::errc{});
    return value;
}

void test_fifty_package_path0_latency() {
    TempWorkspace workspace;
    constexpr size_t package_count = 50;
    constexpr size_t iterations = 20;
    constexpr uint64_t leaf_id = package_count;
    std::vector<DevPackageRoot> packages;
    std::vector<ViewHirUnit> units;
    for (size_t i = 0; i < package_count; ++i) {
        const auto package = "ui.pkg" + std::to_string(i);
        const auto root = fs::path("packages") / ("pkg" + std::to_string(i));
        packages.push_back({root, {package, package + ".cgu"}});
        units.push_back(make_view(i + 1, package, 8, 0x123456ff, "package " + std::to_string(i)));
    }
    auto& parent = units.front();
    parent.templates.front().nodes.front().primitive = PrimitiveKind::View;
    const auto& leaf = units.back();
    for (size_t i = 1; i < units.size(); ++i)
        import_child(parent, units[i], static_cast<uint32_t>(i + 1));

    const auto source_for = [](std::string_view package, std::string_view padding,
                               std::string_view color, std::string_view text) {
        return "package " + std::string(package) +
            "\n@pure fn card_style() -> Style { return Style { padding: " + std::string(padding) +
            ", color: " + std::string(color) + " } }\n"
            "@view fn card() -> View { return Text { style: card_style(), text: \"" +
            std::string(text) + "\" } }\n"
            "fn update() -> i32 { return 0 }\n";
    };
    for (size_t i = 0; i < units.size(); ++i) {
        const auto& root = packages[i].root;
        const auto text = "package " + std::to_string(i);
        workspace.write(root / "card.keel", source_for(units[i].module, "8", "0x123456ff", text));
        workspace.write(root / "card.view_hir.json", serialize_view_hir_json(units[i]));
    }
    const auto leaf_file = packages.back().root / "card.keel";
    size_t lowerings = 0;
    DevPatchOptions options;
    options.lower_views = [&](const WorkspaceEdit& edit) {
        ++lowerings;
        check(edit.path == leaf_file && edit.target == packages.back().target && edit.contents.has_value());
        check(edit.dirty_functions == std::vector<std::string>{"card", "card_style"});
        const auto padding = read_number(after(*edit.contents, "padding: "), 10);
        const auto color = read_number(after(*edit.contents, "color: 0x"), 16);
        const auto text = after(*edit.contents, "text: \"");
        return std::vector<DevViewInput>{{
            make_view(leaf_id, edit.target.package, static_cast<float>(padding), color,
                      std::string(text.substr(0, text.find('"')))), edit.target,
        }};
    };
    DevPatchEngine engine(WorkspaceWatcher(workspace.root, packages), std::move(options));
    engine.initialize();
    check(lowerings == 0, "bootstrapping should use the existing ViewHIR artifacts");
    std::vector<std::shared_ptr<const DevCachedView>> cached;
    for (const auto& unit : units) {
        auto view = engine.cached_view(unit.view_id);
        check(bool(view));
        cached.push_back(std::move(view));
    }
    check(!engine.refresh().path, "initial warm poll unexpectedly found a change");

    std::vector<double> timings;
    for (size_t i = 0; i < iterations; ++i) {
        const auto padding = std::to_string(10 + i);
        const auto color = std::string("ab20") + (i < 10 ? "0" : "1") + std::to_string(i % 10) + "ff";
        const auto text = "edited card " + std::to_string(100 + i);
        workspace.write(leaf_file, source_for(leaf.module, padding, "0x" + color, text));
        const auto start = std::chrono::steady_clock::now();
        const auto refresh = engine.refresh();
        timings.push_back(std::chrono::duration<double, std::milli>(
                              std::chrono::steady_clock::now() - start).count());
        check(refresh.path == DevRefreshPath::Path0 && refresh.affected_targets.empty());
        check(refresh.stats.llvm_invocations == 0 && refresh.stats.lld_invocations == 0);
        check(refresh.stats.views_rebuilt == 1 && refresh.stats.view_cache_hits == package_count - 1);
        check(refresh.patch && refresh.patch->generation == i + 1 && refresh.patch->elapsed_ms > 0);
        check(refresh.patch->dirty_views.size() == 1 && refresh.patch->dirty_views.front().view_id == leaf_id);
        const auto& output = refresh.patch->dirty_views.front().output;
        verify_wire(*output, leaf);
        check(output == engine.cached_view(leaf_id) && output != cached.back());
        cached.back() = output;
        check(output->ssr_html.find(text) != output->ssr_html.npos);
        check(output->atomic_css.find("padding:" + padding + "px") != output->atomic_css.npos);
        check(output->atomic_css.find("color:#" + color) != output->atomic_css.npos);
        for (size_t j = 0; j < package_count - 1; ++j)
            check(engine.cached_view(j + 1) == cached[j], "a parent or sibling lost its cached assets");
    }

    check(lowerings == iterations && !engine.refresh().path);
    std::ranges::sort(timings);
    const double p50 = timings[9];
    const double p95 = timings[18];
    std::cout << std::fixed << std::setprecision(6)
              << "50-package Path 0 (20 warm saves) P50=" << p50 << " ms P95=" << p95 << " ms\n";
    check(p95 <= 10.0, "RFC-0005 Path 0 P95 exceeds 10 ms");
}

template <typename Action>
void rejects(Action action, std::string_view message) {
    try {
        action();
    } catch (const std::runtime_error& error) {
        check(std::string_view(error.what()).find(message) != std::string_view::npos, error.what());
        return;
    }
    check(false, "expected refresh to fail");
}

void test_refresh_routing_and_retry() {
    TempWorkspace workspace;
    const DevCompileTarget cards{"cards", "ui"};
    const DevCompileTarget model{"cards", "store"};
    const DevCompileTarget math{"math", "logic"};
    const fs::path view_file = "cards/card.keel";
    const fs::path hir_file = "cards/card.view_hir.json";
    const fs::path state_file = "cards/model/state.keel";
    const fs::path logic_file = "math/update.keel";
    const auto base = make_view(1, cards.package, 8, 0x123456ff, "initial");
    auto next = make_view(1, cards.package, 12, 0x654321ff, "patched");
    workspace.write(view_file, "@view fn card() { Text { text: \"initial\" } }\n");
    workspace.write(hir_file, serialize_view_hir_json(base));
    workspace.write(state_file, "struct AppStore { count: i32 }\n");
    workspace.write(logic_file, "fn update() -> i32 { return 1 }\n");

    bool fail = true;
    DevPatchOptions options;
    options.lower_views = [&](const WorkspaceEdit&) {
        if (fail) throw std::runtime_error("transient lowering failure");
        return std::vector<DevViewInput>{{next, cards}};
    };
    DevPatchEngine engine(WorkspaceWatcher(workspace.root, {
        {"cards", cards}, {"cards/model", model}, {"math", math},
    }), std::move(options));
    engine.initialize();
    const auto original = engine.cached_view(1);
    workspace.write(view_file, "@view fn card() { Text { text: \"patched\" } }\n");
    rejects([&] { (void)engine.refresh(); }, "cards/card.keel");
    check(engine.generation() == 0 && engine.cached_view(1) == original);
    fail = false;
    check(engine.refresh().path == DevRefreshPath::Path0, "unchanged bytes must retry after a lowering failure");
    const auto patched = engine.cached_view(1);
    check(engine.generation() == 1 && patched->ssr_html.find("patched") != patched->ssr_html.npos);

    workspace.write(hir_file, "{malformed");
    rejects([&] { (void)engine.refresh(); }, "card.view_hir.json");
    check(engine.generation() == 1 && engine.cached_view(1) == patched);
    workspace.write(hir_file, serialize_view_hir_json(next));
    check(!engine.refresh().path, "an artifact matching the cache must be a digest hit");
    workspace.write("cards/duplicate.view_hir.json", serialize_view_hir_json(next));
    rejects([&] { (void)engine.refresh(); }, "duplicate.view_hir.json");
    fs::remove(workspace.root / "cards/duplicate.view_hir.json");
    check(!engine.refresh().path);

    workspace.write(logic_file, "fn update() -> i32 { return 2 }\n");
    const auto a = engine.refresh();
    check(a.path == DevRefreshPath::PathA_LogicHotSwap && !a.patch &&
          a.affected_targets == std::vector<DevCompileTarget>{math});
    check(engine.generation() == 1 && engine.cached_view(1) == patched);
    const std::vector<DevViewInput> host_views{{next, cards}};
    // The next edit arrives while the downstream compiler is still using the old scan.
    workspace.write(state_file, "struct AppStore { count: i32, visible: bool = true }\n");
    engine.complete_compiled_refresh(host_views);
    const auto b = engine.refresh();
    check(b.path == DevRefreshPath::PathB_StateMigration && !b.patch &&
          b.affected_targets == std::vector<DevCompileTarget>{model});
    engine.complete_compiled_refresh(host_views);
    workspace.write(state_file, "struct AppStore { count: i32 }\n");
    workspace.write(logic_file, "fn update() -> i32 { return 3 }\n");
    const auto mixed = engine.refresh();
    check(mixed.path == DevRefreshPath::PathB_StateMigration &&
          mixed.affected_targets == std::vector<DevCompileTarget>{model, math});
    engine.complete_compiled_refresh(host_views);

    auto callback = next;
    callback.callback_imports.push_back({10, 20, CallbackRole::EventVoid, false, "click"});
    workspace.write(hir_file, serialize_view_hir_json(callback));
    const auto signature = engine.refresh();
    check(signature.path == DevRefreshPath::PathA_LogicHotSwap &&
          signature.affected_targets == std::vector<DevCompileTarget>{cards} &&
          engine.generation() == 4);
    callback.state_layout_fingerprint ^= 1;
    workspace.write(hir_file, serialize_view_hir_json(callback));
    check(engine.refresh().path == DevRefreshPath::PathB_StateMigration && engine.generation() == 4);
}

void test_reactive_ssr_and_atomic_publication() {
    TempWorkspace workspace;
    auto first = make_view(1, "cards", 8, 0x123456ff, "first");
    auto second = make_view(2, "cards", 8, 0x123456ff, "second");

    int32_t count = 42;
    first.field_imports = {{7, 1, CodecId::I32, 4, 0, 4}};
    for (auto* unit : {&first, &second})
        unit->state_layout_fingerprint = compute_state_layout_fingerprint(unit->target_abi_id, first.field_imports);
    auto& label = first.templates.front().nodes.front();
    label.props.clear();
    label.rx_bindings = {{PropertyId::Text, DirtyTier::DIRTY_LAYOUT, {
        {ExprOp::ReadField, {}, 0}, {ExprOp::ToString, {}, 0},
    }}};

    const fs::path left = "left.view_hir.json";
    const fs::path right = "right.view_hir.json";
    workspace.write(left, serialize_view_hir_json(first));
    workspace.write(right, serialize_view_hir_json(second));
    DevPatchOptions options;
    options.ssr_context = [&](const ViewHirUnit&) {
        DevSsrContext context;
        context.data.state = std::as_bytes(std::span(&count, 1));
        return context;
    };
    DevPatchEngine engine(WorkspaceWatcher(workspace.root, {{".", {"cards", "root"}}}), std::move(options));
    engine.initialize();
    const auto old = engine.cached_view(1);
    check(old->ssr_html.find("42") != old->ssr_html.npos);
    first.style_constants.front().props.front().value.bits = 0xabcd00ff;
    workspace.write(left, serialize_view_hir_json(first));
    const auto valid_templates = std::move(second.templates);
    workspace.write(right, serialize_view_hir_json(second));
    rejects([&] { (void)engine.refresh(); }, "right.view_hir.json");
    check(engine.generation() == 0 && engine.cached_view(1) == old);

    second.templates = valid_templates;
    second.templates.front().nodes.front().props.front().value.text = "fixed";
    workspace.write(right, serialize_view_hir_json(second));
    count = 99;
    const auto result = engine.refresh();
    check(result.path == DevRefreshPath::Path0 && result.stats.views_rebuilt == 2);
    check(result.patch->dirty_views.front().html_patch().find("99") != std::string_view::npos);
    check(result.patch->dirty_views.front().css_patch().find("color:#abcd00ff") != std::string_view::npos);
    check(result.patch->dirty_views.back().kview_bytes().size() > kKviewHeaderSize);
    check(result.patch->generation == 1);
}

} // namespace

int main() {
    test_workspace_watcher();
    test_fifty_package_path0_latency();
    test_refresh_routing_and_retry();
    test_reactive_ssr_and_atomic_publication();
}
