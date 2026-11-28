#ifdef _WIN32
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <winsock2.h>
#include <io.h>
#else
#include <netinet/in.h>
#include <sys/socket.h>
#include <unistd.h>
#endif

#include "keel/dev/dev_daemon.hpp"
#include "keel/sema/json.hpp"
#include "keel/view_backend/kview_verifier.hpp"

#include <algorithm>
#include <bit>
#include <charconv>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <future>
#include <iomanip>
#include <iostream>
#include <random>
#include <source_location>
#include <string_view>
#include <thread>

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
           "@x.ui.view\npub fn card() -> View { return Text { text: " + std::string(text) + " } }\n"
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
    classify("// @x.ui.view fn fake() {}\n" +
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
            "@x.ui.view fn card() -> View { return Text { style: card_style(), text: \"" +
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
    workspace.write(view_file, "@x.ui.view fn card() { Text { text: \"initial\" } }\n");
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
    workspace.write(view_file, "@x.ui.view fn card() { Text { text: \"patched\" } }\n");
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

void test_multi_view_artifact_refresh_and_deletion() {
    TempWorkspace workspace;
    const DevCompileTarget target{"cards", "ui"};
    const fs::path file = "cards.view_hir.json";
    auto first = make_view(1, target.package, 8, 0x123456ff, "first");
    const auto second = make_view(2, target.package, 8, 0x123456ff, "second");
    const auto write_artifact = [&] {
        workspace.write(file, serialize_view_hir_json(first) + "\r\n \t\r\n" +
            serialize_view_hir_json(second) + "\n" +
            R"({"schema":"keel.ui_state_schemas.v1","target_abi_id":1,"ui_state_schemas":[]})" + "\n");
    };
    write_artifact();
    DevPatchEngine engine(WorkspaceWatcher(workspace.root, {{".", target}}));
    engine.initialize();
    const auto before_first = engine.cached_view(first.view_id);
    const auto before_second = engine.cached_view(second.view_id);
    check(before_first && before_second);

    first.templates.front().nodes.front().props.front().value.text = "updated first";
    write_artifact();
    const auto edit = engine.refresh();
    check(edit.path == DevRefreshPath::Path0 && edit.patch && edit.patch->dirty_views.size() == 1);
    check(edit.patch->dirty_views.front().view_id == first.view_id);
    check(engine.cached_view(first.view_id)->ssr_html.find("updated first") != std::string::npos);
    check(engine.cached_view(second.view_id) == before_second);

    fs::remove(workspace.root / file);
    const auto deletion = engine.refresh();
    check(deletion.path == DevRefreshPath::PathA_LogicHotSwap &&
          deletion.affected_targets == std::vector<DevCompileTarget>{target});
    engine.complete_compiled_refresh({});
    check(!engine.cached_view(first.view_id) && !engine.cached_view(second.view_id));

    workspace.write("moved.view_hir.json", serialize_view_hir_json(first) + "\n" +
                    serialize_view_hir_json(second));
    check(engine.refresh().path == DevRefreshPath::PathA_LogicHotSwap);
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

class PreviewClient {
public:
    explicit PreviewClient(uint16_t port) : port_(port) {
        socket_ = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
#ifdef _WIN32
        check(socket_ != INVALID_SOCKET);
        const DWORD timeout = 2500;
        check(setsockopt(socket_, SOL_SOCKET, SO_RCVTIMEO, reinterpret_cast<const char*>(&timeout),
                         sizeof(timeout)) == 0);
#else
        check(socket_ >= 0);
        const timeval timeout{2, 500000};
        check(setsockopt(socket_, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout)) == 0);
#endif
        sockaddr_in address{};
        address.sin_family = AF_INET;
        address.sin_port = htons(port);
        address.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        check(connect(socket_, reinterpret_cast<const sockaddr*>(&address), sizeof(address)) == 0);
    }

    ~PreviewClient() {
#ifdef _WIN32
        closesocket(socket_);
#else
        close(socket_);
#endif
    }

    void get(std::string_view path, std::string_view headers = {}, std::string_view host = {}) {
        std::string request = "GET " + std::string(path) + " HTTP/1.1\r\nHost: ";
        request += host.empty() ? "127.0.0.1:" + std::to_string(port_) : std::string(host);
        request += "\r\n";
        request += headers;
        request += "\r\n";
        std::string_view pending = request;
        while (!pending.empty()) {
            const auto sent = send(socket_, pending.data(), static_cast<int>(pending.size()), 0);
            check(sent > 0, "sending preview request failed");
            pending.remove_prefix(static_cast<size_t>(sent));
        }
    }

    std::string through(std::string_view delimiter) {
        for (;;) {
            const auto end = buffered_.find(delimiter);
            if (end != buffered_.npos) return take(end + delimiter.size());
            receive();
        }
    }

    std::string body(size_t size) {
        while (buffered_.size() < size) receive();
        return take(size);
    }

    void expect_eof() {
        char byte;
        check(buffered_.empty() && recv(socket_, &byte, 1, 0) == 0, "preview socket remained open");
    }

private:
#ifdef _WIN32
    SOCKET socket_;
#else
    int socket_;
#endif
    uint16_t port_;
    std::string buffered_;

    void receive() {
        char block[4096];
        const auto received = recv(socket_, block, sizeof(block), 0);
        check(received > 0, "timed out or disconnected while reading preview response");
        buffered_.append(block, static_cast<size_t>(received));
    }

    std::string take(size_t count) {
        auto taken = buffered_.substr(0, count);
        buffered_.erase(0, count);
        return taken;
    }
};

struct HttpResponse {
    std::string header;
    std::string body;
};

HttpResponse get(uint16_t port, std::string_view path, std::string_view host = {}) {
    PreviewClient client(port);
    client.get(path, {}, host);
    auto header = client.through("\r\n\r\n");
    auto body = client.body(read_number(after(header, "Content-Length: "), 10));
    return {std::move(header), std::move(body)};
}

void expect_event(std::string_view message, uint64_t generation, uint64_t view) {
    check(message.starts_with("id: " + std::to_string(generation) + "\n"
                              "event: fast_refresh_path0\n"));
    const auto data = after(message, "data: ");
    const auto payload = keel::sema::JsonReader(data).read();
    check(payload.at("generation").number<uint64_t>() == generation);
    const auto& ids = payload.at("dirty_views").items();
    check(ids.size() == 1 && ids.front().text() == std::to_string(view));
    check(payload.at("kview_url").text() == "/patch.kview");
}

void test_loopback_preview_and_agent_stream() {
    TempWorkspace workspace;
    constexpr uint64_t root_id = 1;
    constexpr uint64_t leaf_id = (uint64_t{1} << 60) + 23;
    const auto leaf = make_view(leaf_id, "card", 8, 0x123456ff, "initial card");
    auto root = make_view(root_id, "shell", 4, 0x654321ff, "workspace shell");
    root.templates.front().nodes.front().primitive = PrimitiveKind::View;
    import_child(root, leaf, 7);
    const fs::path leaf_path = "card/card.view_hir.json";
    workspace.write("shell/shell.view_hir.json", serialize_view_hir_json(root));
    workspace.write(leaf_path, serialize_view_hir_json(leaf));

    const auto agent_log = workspace.root / "agent.jsonl";
    const auto close_stream = [](std::FILE* stream) { std::fclose(stream); };
#ifdef _WIN32
    std::unique_ptr<std::FILE, decltype(close_stream)> stream(_wfopen(agent_log.c_str(), L"w+b"), close_stream);
#else
    std::unique_ptr<std::FILE, decltype(close_stream)> stream(std::fopen(agent_log.c_str(), "w+b"), close_stream);
#endif
    check(bool(stream), "opening the agent stream output failed");
#ifdef _WIN32
    AgentStreamSink agent(_fileno(stream.get()));
#else
    AgentStreamSink agent(fileno(stream.get()));
#endif
    DevIsolationController isolation(7, agent);
    DevPatchOptions options;
    options.isolation = &isolation;
    DevPatchEngine engine(WorkspaceWatcher(workspace.root, {
        {"card", {"card", "card.cgu"}}, {"shell", {"shell", "shell.cgu"}},
    }), std::move(options));
    engine.initialize();

    DevPreviewServer server(engine);
    const auto port = server.start(0);
    check(port != 0 && port == server.port());
    const auto initial = get(port, "/");
    check(initial.header.starts_with("HTTP/1.1 200 OK\r\n"));
    check(initial.header.find("X-Keel-Generation: 7\r\n") != initial.header.npos);
    check(initial.body.find("workspace shell") != initial.body.npos);
    check(initial.body.find("initial card") != initial.body.npos);
    check(initial.body.find("<style id=\"keel-dev-css\">") != initial.body.npos);
    check(initial.body.find("padding:8px") != initial.body.npos);
    check(initial.body.find("from '/keel-ui-resume.mjs'") != initial.body.npos);
    const auto module = get(port, "/keel-ui-resume.mjs");
    check(module.header.find("Content-Type: text/javascript") != module.header.npos);
    check(module.body.find("export function resumeKeelRoot") != module.body.npos);
    const auto root_wire = get(port, "/patch.kview");
    check(root_wire.body.starts_with("KVW1"));
    const auto root_output = engine.cached_view(root_id);
    check(std::ranges::equal(root_wire.body, root_output->kview_bytes, [](char byte, uint8_t expected) {
        return static_cast<uint8_t>(byte) == expected;
    }));
    check(get(port, "/", "preview.example").header.starts_with("HTTP/1.1 400 Bad Request"));

    PreviewClient first(port);
    first.get("/events?generation=7");
    const auto sse_header = first.through("\r\n\r\n");
    check(sse_header.find("Content-Type: text/event-stream\r\n") != sse_header.npos);
    check(first.through("\n\n") == ": connected\n\n");
    PreviewClient second(port);
    second.get("/events");
    check(second.through("\r\n\r\n").starts_with("HTTP/1.1 200 OK"));
    check(second.through("\n\n") == ": connected\n\n");

    // A parse failure must leave the preview live and the watch loop retryable.
    workspace.write(leaf_path, "{incomplete");
    std::promise<void> failed_scan;
    auto failure = failed_scan.get_future();
    std::promise<DevRefreshResult> published;
    auto publication = published.get_future();
    DevWatchOptions watch_options;
    bool reported_failure = false;
    watch_options.on_error = [&](std::string_view error) {
        check(error.find("card.view_hir.json") != error.npos, error);
        if (!reported_failure) {
            reported_failure = true;
            failed_scan.set_value();
        }
    };
    watch_options.on_refresh = [&](const DevRefreshResult& refreshed) { published.set_value(refreshed); };
    std::jthread daemon([&](std::stop_token stop) { engine.watch(stop, watch_options); });
    check(failure.wait_for(std::chrono::seconds(2)) == std::future_status::ready, "watch did not report malformed HIR");
    check(engine.generation() == 7);

    auto edited = make_view(leaf_id, "card", 24, 0xccddeeff, "live <card>");
    workspace.write(leaf_path, serialize_view_hir_json(edited));
    expect_event(first.through("\n\n"), 8, leaf_id);
    expect_event(second.through("\n\n"), 8, leaf_id);
    check(publication.wait_for(std::chrono::seconds(2)) == std::future_status::ready, "watch did not publish Path 0");
    const auto refresh = publication.get();
    check(refresh.path == DevRefreshPath::Path0 && refresh.patch->generation == 8);
    daemon.request_stop();
    daemon.join();

    PreviewClient reconnect(port);
    reconnect.get("/events?generation=0", "Last-Event-ID: 7\r\n");
    check(reconnect.through("\r\n\r\n").starts_with("HTTP/1.1 200 OK"));
    check(reconnect.through("\n\n") == ": connected\n\n");
    expect_event(reconnect.through("\n\n"), 8, leaf_id);
    const auto updated = get(port, "/");
    check(updated.body.find("live &lt;card&gt;") != updated.body.npos);
    check(updated.body.find("workspace shell") != updated.body.npos);
    check(updated.body.find("initial card") == updated.body.npos);
    check(engine.cached_view(root_id) == root_output);
    const auto css = get(port, "/app.css");
    check(css.header.find("Content-Type: text/css") != css.header.npos);
    check(css.body.find("color:#ccddeeff") != css.body.npos && css.body.find("padding:24px") != css.body.npos);
    check(css.body.find("padding:8px") == css.body.npos);

    const auto leaf_wire = get(port, "/patch.kview");
    check(leaf_wire.header.find("X-Keel-Generation: 8\r\n") != leaf_wire.header.npos);
    const auto span = std::span(reinterpret_cast<const uint8_t*>(leaf_wire.body.data()), leaf_wire.body.size());
    const auto& patch = refresh.patch->dirty_views.front();
    check(patch.view_id == leaf_id && std::ranges::equal(span, patch.kview_bytes()));
    verify_wire(*patch.output, edited);
    check(get(port, "/patch.kview?view_id=" + std::to_string(leaf_id)).body == leaf_wire.body);
    check(get(port, "/patch.kview?view_id=1").body == root_wire.body);
    check(get(port, "/patch.kview?view_id=999").header.starts_with("HTTP/1.1 404 Not Found"));

    std::rewind(stream.get());
    char jsonl_buffer[4096];
    const auto length = std::fread(jsonl_buffer, 1, sizeof(jsonl_buffer), stream.get());
    check(std::feof(stream.get()) && !std::ferror(stream.get()));
    const std::string_view agent_jsonl(jsonl_buffer, length);
    check(agent_jsonl.ends_with('\n') && agent_jsonl.find('\n') == agent_jsonl.size() - 1);
    const auto event = keel::sema::JsonReader(agent_jsonl).read();
    check(event.at("event").text() == "fast_refresh_path0");
    check(event.at("path").text() == "path0");
    check(event.at("generation").number<uint64_t>() == 8 && isolation.active_generation() == 8);

    server.stop();
    check(server.port() == 0);
    first.expect_eof();
    second.expect_eof();
    reconnect.expect_eof();
}

void test_watch_stop_wakes_poll() {
    TempWorkspace workspace;
    const fs::path file = "entry.view_hir.json";
    workspace.write(file, serialize_view_hir_json(make_view(1, "entry", 8, 0xaabbccff, "initial")));
    DevPatchEngine engine(WorkspaceWatcher(workspace.root, {{".", {"entry", "main"}}}));
    engine.initialize();
    workspace.write(file, serialize_view_hir_json(make_view(1, "entry", 9, 0xaabbccff, "updated")));
    std::promise<void> polled;
    auto first_poll = polled.get_future();
    DevWatchOptions options;
    options.poll_interval = std::chrono::hours(1);
    options.on_refresh = [&](const DevRefreshResult& result) {
        check(result.path == DevRefreshPath::Path0);
        polled.set_value();
    };
    std::jthread daemon([&](std::stop_token stop) { engine.watch(stop, options); });
    check(first_poll.wait_for(std::chrono::seconds(2)) == std::future_status::ready);
    std::this_thread::sleep_for(std::chrono::milliseconds(25));
    const auto start = std::chrono::steady_clock::now();
    daemon.request_stop();
    daemon.join();
    check(std::chrono::steady_clock::now() - start < std::chrono::seconds(1),
          "stop did not interrupt the watch poll delay");
}

} // namespace

int main() {
    test_workspace_watcher();
    test_fifty_package_path0_latency();
    test_refresh_routing_and_retry();
    test_multi_view_artifact_refresh_and_deletion();
    test_reactive_ssr_and_atomic_publication();
    test_loopback_preview_and_agent_stream();
    test_watch_stop_wakes_poll();
}
