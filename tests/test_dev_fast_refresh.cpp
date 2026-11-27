#include "keel/dev/fast_refresh.hpp"
#include "keel/sema/json.hpp"

#include <chrono>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <source_location>
#include <stdexcept>
#include <thread>

#ifdef _WIN32
#include <process.h>
#include <windows.h>
#else
#include <cerrno>
#include <dlfcn.h>
#include <spawn.h>
#include <sys/wait.h>

extern char** environ;
#endif

using namespace keel::dev;
using namespace keel::view_backend;

namespace {

using Bytes = std::vector<uint8_t>;
namespace fs = std::filesystem;

void check(bool condition, const std::source_location location = std::source_location::current()) {
    if (condition) return;
    std::cerr << location.file_name() << ':' << location.line() << ": check failed\n";
    std::exit(EXIT_FAILURE);
}

constexpr uint64_t kCallback = 17;
constexpr uint64_t kNativeAnswer = 18;

std::shared_ptr<const ViewHostRegistry> make_registry(bool with_added_field = false) {
    auto registry = std::make_shared<ViewHostRegistry>();
    registry->target_abi_id = target_abi_id(sizeof(void*));
    registry->callback_imports = {{{kCallback, 31, CallbackRole::EventVoid, false, "update"},
                                  {}, std::nullopt}};
    registry->field_imports = {{1, 1, CodecId::U32, 4, 0, 4}};
    if (with_added_field) registry->field_imports.push_back({1, 2, CodecId::U32, 4, 4, 4});
    registry->state_layout_fingerprint = compute_state_layout_fingerprint(
        registry->target_abi_id, registry->field_imports);
    return registry;
}

RefreshView make_view(const ViewHostRegistry& registry, const std::string& text) {
    ViewHirUnit unit;
    unit.target_abi_id = registry.target_abi_id;
    unit.state_layout_fingerprint = registry.state_layout_fingerprint;
    unit.callback_imports = {registry.callback_imports.front().import};

    ViewNode scroll;
    scroll.structural_slot_id = 1;
    scroll.primitive = PrimitiveKind::Scroll;
    scroll.children = {{ChildKind::Node, 1, kNoIndex, 0, {}},
                       {ChildKind::Node, 2, kNoIndex, 0, {}}};
    ViewNode input;
    input.structural_slot_id = 2;
    input.primitive = PrimitiveKind::Input;
    input.event_bindings = {{1, 0}};
    ViewNode label;
    label.structural_slot_id = 3;
    label.primitive = PrimitiveKind::Text;
    label.props = {{PropertyId::Text, DirtyTier::DIRTY_LAYOUT, {CodecId::GermanString24, 0, text}}};
    unit.templates = {{1, {scroll, input, label}}};
    return {RefreshViewFormat::Kview, encode_kview_module(unit)};
}

std::shared_ptr<const DispatchTable> resident_dispatch() {
    auto dispatch = std::make_shared<DispatchTable>();
    dispatch->entries.emplace(kCallback, +[] {});
    return dispatch;
}

keel::sema::Json parse_line(const std::string& line) {
    check(!line.empty() && line.find('\n') == line.size() - 1);
    return keel::sema::JsonReader(std::string_view(line).substr(0, line.size() - 1)).read();
}

void test_classifier() {
    constexpr ArtifactContract current{1, 2, 3, 4, 5};
    for (unsigned edits = 0; edits < 32; ++edits) {
        const ArtifactContract next{
            current.view_hir_digest + bool(edits & 1),
            current.code_cgu_digest + bool(edits & 2),
            current.state_layout_fingerprint + bool(edits & 4),
            current.callback_sig_digest + bool(edits & 8),
            current.capture_contract_digest + bool(edits & 16),
        };
        const auto expected = (edits & 28) ? FastRefreshPath::PathB
                              : (edits & 2) ? FastRefreshPath::PathA : FastRefreshPath::Path0;
        check(classify_refresh_path(current, next) == expected);
    }
}

void test_path0() {
    const auto registry = make_registry();
    const ArtifactContract old_contract{1, 8, registry->state_layout_fingerprint, 6, 7};
    auto new_contract = old_contract;
    ++new_contract.view_hir_digest;
    const auto v1 = make_view(*registry, "before");
    const auto v2 = make_view(*registry, "after");
    check(v1.bytes != v2.bytes);

    std::vector<std::string> lines;
    AgentStreamSink sink([&](std::string_view line) { lines.emplace_back(line); });
    DevIsolationController isolation(1, sink);
    const auto island = std::make_shared<int>(49);
    const auto dispatch = resident_dispatch();
    FastRefreshCoordinator coordinator(isolation, {1, old_contract, v1, registry, dispatch, island});

    struct Host {
        std::pair<unsigned, unsigned> selection{};
        int scroll_y = 0;
        uint32_t scroll_slot = 0;
        uint32_t input_slot = 0;
        Bytes view_bytes;

        void present(const FastRefreshCoordinator::Frame& frame) {
            view_bytes = frame.state().view.bytes;
            const auto module = KviewModuleView::read(view_bytes);
            const auto program = read_kview_program(module.section(SectionTag::PROG).value(), 0);
            KviewCursor instructions(program.bytes);
            const auto open = [&](PrimitiveKind primitive) {
                check(instructions.read<uint8_t>() == static_cast<uint8_t>(Opcode::OpenNode));
                check(instructions.read<uint8_t>() == static_cast<uint8_t>(primitive));
                (void)instructions.take(2);
                const auto slot = instructions.read<uint32_t>();
                (void)instructions.read<uint32_t>();
                return slot;
            };
            const auto next_scroll = open(PrimitiveKind::Scroll);
            const auto next_input = open(PrimitiveKind::Input);
            if (next_scroll != scroll_slot) scroll_y = 0;
            if (next_input != input_slot) selection = {};
            scroll_slot = next_scroll;
            input_slot = next_input;
        }
    } host;

    unsigned llvm_calls = 0;
    unsigned lld_calls = 0;
    const RefreshRequest request{
        2, new_contract, v2,
        [&] { ++llvm_calls; ++lld_calls; return resident_dispatch(); },
        std::nullopt,
    };
    std::stop_token old_island;
    {
        auto frame = coordinator.begin_frame();
        check(frame.has_value());
        host.present(*frame);
        check(host.view_bytes == v1.bytes);
        host.selection = {3, 7};
        host.scroll_y = 228;
        old_island = frame->island_stop_token();
        check(coordinator.refresh(request).status == RefreshStatus::Busy);
        check(coordinator.active_generation() == 1);
    }

    const auto start = std::chrono::steady_clock::now();
    const auto result = coordinator.refresh(request);
    const auto elapsed = std::chrono::steady_clock::now() - start;
    std::cout << "Warm Path 0 swap: " << std::chrono::duration<double, std::micro>(elapsed).count()
              << " µs\n";
    check(result.status == RefreshStatus::Published && result.path == FastRefreshPath::Path0);
    check(elapsed < std::chrono::milliseconds(5));
    check(llvm_calls == 0 && lld_calls == 0);
    check(!coordinator.accept_async_completion(1, 9) && coordinator.accept_async_completion(2, 9));
    {
        auto frame = coordinator.begin_frame();
        check(frame && frame->state().generation == 2);
        host.present(*frame);
        check(host.view_bytes == v2.bytes);
        check(frame->state().dispatch == dispatch && frame->state().island == island);
        check(*island == 49 && frame->island_stop_token() == old_island);
        check(host.selection == std::pair{3u, 7u} && host.scroll_y == 228);
    }
    check(isolation.active_generation() == 2);
    check(lines.size() == 1 && parse_line(lines.front()).at("event").text() == "fast_refresh_path0");
    check(coordinator.refresh(request).status == RefreshStatus::StaleGeneration);

    auto malformed = request;
    malformed.generation = 3;
    malformed.view.bytes.resize(8);
    check(coordinator.refresh(std::move(malformed)).status == RefreshStatus::Rejected);
    check(coordinator.active_generation() == 2 && llvm_calls == 0 && lld_calls == 0);
    check(isolation.redbox_warning() && isolation.redbox_warning()->starts_with("Path 0 refresh rejected"));
    check(parse_line(lines.back()).at("path").text() == "path_0");

    auto html = request;
    html.generation = 3;
    const std::string web = "<p>after</p><style>p{margin:0}</style>";
    html.view = {RefreshViewFormat::HtmlCss, Bytes(web.begin(), web.end())};
    check(coordinator.refresh(std::move(html)).status == RefreshStatus::Published);
    auto frame = coordinator.begin_frame();
    check(frame && frame->state().view.format == RefreshViewFormat::HtmlCss);
    check(frame->state().view.bytes == Bytes(web.begin(), web.end()));
    check(llvm_calls == 0 && lld_calls == 0);
}

void test_path_a_rejection() {
    const auto registry = make_registry();
    const ArtifactContract before{1, 2, registry->state_layout_fingerprint, 4, 5};
    auto after = before;
    ++after.code_cgu_digest;
    const auto view = make_view(*registry, "Path A rejection");
    std::vector<std::string> lines;
    AgentStreamSink sink([&](std::string_view line) { lines.emplace_back(line); });
    DevIsolationController isolation(1, sink);
    FastRefreshCoordinator coordinator(isolation, {
        1, before, view, registry, resident_dispatch(), std::make_shared<int>(13),
    });
    const auto result = coordinator.refresh({
        2, after, view, []() -> std::shared_ptr<const DispatchTable> {
            throw std::runtime_error("dispatch build failed");
        }, std::nullopt,
    });
    check(result.status == RefreshStatus::Rejected && result.path == FastRefreshPath::PathA);
    check(coordinator.active_generation() == 1 && isolation.active_generation() == 1);
    check(isolation.redbox_warning() == "Path A refresh rejected for generation 2: dispatch build failed");
    check(lines.size() == 1);
    const auto rollback = parse_line(lines.front());
    check(rollback.at("event").text() == "rollback" && rollback.at("path").text() == "path_a");
    check(rollback.at("warning").text() == *isolation.redbox_warning());
}

class NativeFixture {
public:
    NativeFixture() {
        const auto stamp = std::chrono::steady_clock::now().time_since_epoch().count();
        for (unsigned i = 0; i < 32; ++i) {
            auto candidate = fs::temp_directory_path() /
                             ("keel-fast-refresh-" + std::to_string(stamp) + '-' + std::to_string(i));
            if (fs::create_directory(candidate)) {
                dir_ = std::move(candidate);
                return;
            }
        }
        throw std::runtime_error("could not create native fixture directory");
    }

    ~NativeFixture() {
        std::error_code error;
        fs::remove_all(dir_, error);
    }

    std::string build(std::string name, int value) const {
        const auto source = dir_ / (name + ".c");
#if defined(_WIN32)
        const auto image = dir_ / (name + ".dll");
        const char* shared = "-shared";
        const char* exported = "__declspec(dllexport) ";
#elif defined(__APPLE__)
        const auto image = dir_ / (name + ".dylib");
        const char* shared = "-dynamiclib";
        const char* exported = "";
#else
        const auto image = dir_ / (name + ".so");
        const char* shared = "-shared";
        const char* exported = "";
#endif
        std::ofstream c(source);
        c << exported << "void update(void) {}\n"
          << exported << "int answer(void) { return " << value << "; }\n"
          << exported << "const char *label(void) { return \"generation " << value << "\"; }\n";
        c.close();
        check(bool(c));

        std::vector<std::string> command{"cc", shared, "-fPIC", source.string(), "-o", image.string()};
#ifdef _WIN32
        std::vector<const char*> args;
        for (const auto& arg : command) args.push_back(arg.c_str());
        args.push_back(nullptr);
        check(_spawnvp(_P_WAIT, args.front(), args.data()) == 0);
#else
        std::vector<char*> args;
        for (auto& arg : command) args.push_back(arg.data());
        args.push_back(nullptr);
        pid_t child = 0;
        check(posix_spawnp(&child, args.front(), nullptr, nullptr, args.data(), environ) == 0);
        int status = 0;
        pid_t waited;
        do {
            waited = waitpid(child, &status, 0);
        } while (waited < 0 && errno == EINTR);
        check(waited == child && WIFEXITED(status) && WEXITSTATUS(status) == 0);
#endif
        return image.string();
    }

private:
    fs::path dir_;
};

bool loader_has_image(const std::string& path) {
#ifdef _WIN32
    return GetModuleHandleA(path.c_str()) != nullptr;
#else
    auto* handle = dlopen(path.c_str(), RTLD_NOLOAD | RTLD_NOW);
    if (!handle) return false;
    check(dlclose(handle) == 0);
    return true;
#endif
}

int answer(const DispatchTable& table) {
    return reinterpret_cast<int (*)()>(table.entries.at(kNativeAnswer))();
}

void test_path_a() {
    const NativeFixture fixture;
    const auto gen1 = fixture.build("gen1", 41);
    const auto gen2 = fixture.build("gen2", 42);
    GenerationLibraryPool pool;
    {
        const auto registry = make_registry();
        const ArtifactContract before{1, 2, registry->state_layout_fingerprint, 4, 5};
        auto after = before;
        ++after.code_cgu_digest;
        const auto view = make_view(*registry, "native callback");
        const auto island = std::make_shared<int>(13);
        const std::map<uint64_t, std::string> symbols{{kCallback, "update"}, {kNativeAnswer, "answer"}};
        AgentStreamSink sink(-1);
        DevIsolationController isolation(1, sink);
        FastRefreshCoordinator coordinator(isolation, {
            1, before, view, registry, DispatchTable::load(pool, 1, gen1, symbols), island,
        });
        auto frame = coordinator.begin_frame();
        check(frame && answer(*frame->state().dispatch) == 41);
        auto coroutine = frame->state().dispatch->library;
        auto evacuation = coroutine;
        const auto stop = frame->island_stop_token();
        const auto old_answer = reinterpret_cast<int (*)()>(coroutine.symbol("answer"));
        const auto label = reinterpret_cast<const char* (*)()>(evacuation.symbol("label"));
        const std::string_view borrowed = label();

        const RefreshRequest request{
            2, after, view, [&] { return DispatchTable::load(pool, 2, gen2, symbols); },
            std::nullopt,
        };
        check(coordinator.refresh(request).status == RefreshStatus::Busy);
        check(!loader_has_image(gen2));
        frame.reset();

        auto bad_request = request;
        bad_request.build_dispatch = [&] {
            auto incomplete = symbols;
            incomplete[kNativeAnswer] = "missing_export";
            return DispatchTable::load(pool, 2, gen2, incomplete);
        };
        check(coordinator.refresh(std::move(bad_request)).status == RefreshStatus::Rejected);
        check(!pool.is_leased(2) && !loader_has_image(gen2));
        check(coordinator.active_generation() == 1 && old_answer() == 41);

        const auto result = coordinator.refresh(request);
        check(result.status == RefreshStatus::Published && result.path == FastRefreshPath::PathA);
        auto newer = coordinator.begin_frame();
        check(newer && newer->state().island == island && *island == 13);
        check(newer->island_stop_token() == stop && !stop.stop_requested());
        check(answer(*newer->state().dispatch) == 42 && old_answer() == 41);
        check(pool.is_leased(1) && loader_has_image(gen1));

        coroutine = {};
        check(pool.is_leased(1) && loader_has_image(gen1));
        const auto evacuated = evacuation.evacuate_static_string(borrowed);
        evacuation = {};
        check(pool.is_leased(1) && loader_has_image(gen1));
        newer.reset();
        check(coordinator.refresh({3, after, view, {}, std::nullopt}).status == RefreshStatus::Published);
        check(!pool.is_leased(1) && !loader_has_image(gen1));
        check(evacuated == "generation 41");
        check(pool.is_leased(2) && loader_has_image(gen2));
    }
    check(!pool.is_leased(2) && !loader_has_image(gen2));
}

Bytes encode_u32(uint32_t value) {
    return {uint8_t(value), uint8_t(value >> 8), uint8_t(value >> 16), uint8_t(value >> 24)};
}

uint32_t decode_u32(const Bytes& bytes) {
    KviewCursor cursor(bytes);
    const auto value = cursor.read<uint32_t>();
    check(cursor.remaining() == 0);
    return value;
}

void test_trap_after_publication_rolls_back() {
    for (const auto path : {FastRefreshPath::PathA, FastRefreshPath::PathB}) {
        const auto registry = make_registry();
        const ArtifactContract before{1, 2, registry->state_layout_fingerprint, 4, 5};
        const auto view = make_view(*registry, "known good");
        const auto old_dispatch = resident_dispatch();
        const auto island = std::make_shared<uint32_t>(13);
        std::vector<std::string> lines;
        AgentStreamSink sink([&](std::string_view line) { lines.emplace_back(line); });
        DevIsolationController isolation(1, sink);
        FastRefreshCoordinator coordinator(isolation, {1, before, view, registry, old_dispatch, island});
        const auto old_stop = coordinator.begin_frame()->island_stop_token();

        const bool migrates = path == FastRefreshPath::PathB;
        const auto new_registry = migrates ? make_registry(true) : registry;
        auto after = before;
        ++after.code_cgu_digest;
        after.state_layout_fingerprint = new_registry->state_layout_fingerprint;
        const auto new_dispatch = resident_dispatch();
        RefreshRequest request{
            2, after, make_view(*new_registry, "candidate"), [&] { return new_dispatch; }, std::nullopt,
        };
        const InstanceKey key{1, std::nullopt};
        constexpr uint32_t codec = 41;
        if (migrates) {
            request.migration = PathBMigration{
                .view_registry = new_registry,
                .export_snapshot = [&](const void* old, const DispatchTable&) {
                    return StateSnapshot{{{key, "Store", "value", codec, false, {},
                                           encode_u32(*static_cast<const uint32_t*>(old))}}};
                },
                .describe_schema = [&](const StateSnapshot&) {
                    return StateSchema{{{key, "Store", "value", codec, false, true, {}}}};
                },
                .import_snapshot = [](const StateSnapshot& snapshot, const DispatchTable&) {
                    return std::make_shared<uint32_t>(decode_u32(snapshot.fields.at(0).value_bytes));
                },
                .remount = [](const RefreshGeneration& candidate) {
                    *std::static_pointer_cast<uint32_t>(candidate.island) += 29;
                },
            };
        }

        const auto result = coordinator.refresh(request);
        check(result.status == RefreshStatus::Published && result.path == path);
        check(coordinator.active_generation() == 2);
        auto rejected = request;
        rejected.generation = 3;
        rejected.view.bytes.clear();
        check(coordinator.refresh(std::move(rejected)).status == RefreshStatus::Rejected);

        TrapRecord trap;
        trap.trap_kind = TrapKind::Panic;
        trap.message = "trap in published generation";
        std::stop_token failed_stop;
        {
            auto frame = coordinator.begin_frame();
            check(frame && frame->state().generation == 2 && frame->state().dispatch == new_dispatch);
            const auto current = std::static_pointer_cast<uint32_t>(frame->state().island);
            check(migrates ? current != island && *current == 42 : current == island && *current == 13);
            failed_stop = frame->island_stop_token();
            check(!coordinator.rollback_active_trap(2, trap));
        }
        check(!old_stop.stop_requested());
        check(!coordinator.rollback_active_trap(1, trap));
        check(coordinator.rollback_active_trap(2, trap));
        check(coordinator.active_generation() == 1 && isolation.active_generation() == 1);
        check(isolation.last_good_generation() == 1 && isolation.state() == DevHostState::RedboxIsolated);
        check(isolation.active_redbox() && isolation.active_redbox()->rollback_generation == 1);
        check(failed_stop.stop_requested() == migrates);
        check(!coordinator.begin_async_completion(2, 12));
        check(coordinator.begin_async_completion(1, 12).has_value());
        {
            auto frame = coordinator.begin_frame();
            check(frame && frame->state().generation == 1);
            check(frame->state().dispatch == old_dispatch && frame->state().island == island);
            check(frame->state().view.bytes == view.bytes && frame->state().view_registry == registry);
            check(*island == 13 && frame->island_stop_token() == old_stop && !old_stop.stop_requested());
        }
        check(lines.size() == 3);
        const auto event = parse_line(lines.back());
        check(event.at("event").text() == "trap");
        check(event.at("generation").number<uint64_t>() == 2);
        check(event.at("rollback_generation").number<uint64_t>() == 1);
        check(coordinator.refresh(request).status == RefreshStatus::StaleGeneration);
        request.generation = 3;
        check(coordinator.refresh(std::move(request)).status == RefreshStatus::Published);
        check(isolation.state() == DevHostState::Active && isolation.active_generation() == 3);
    }
}

struct Signal {
    uint32_t value = 0;
    std::vector<std::function<void(uint32_t)>> subscribers;

    void set(uint32_t next) {
        value = next;
        for (const auto& subscriber : subscribers) subscriber(next);
    }
};

struct LiveIsland {
    std::map<std::string, uint32_t> rows;
    std::shared_ptr<Signal> primary;
    std::shared_ptr<Signal> secondary;
    uint32_t removed = 197;
};

struct CandidateIsland {
    std::map<std::string, uint32_t> rows;
    std::shared_ptr<Signal> primary;
    std::shared_ptr<Signal> secondary;
    uint32_t added = 0;
    std::optional<uint32_t> memo;
};

void test_path_b() {
    unsigned old_updates = 0;
    auto old_signal = std::make_shared<Signal>(Signal{0x81234567, {}});
    old_signal->subscribers.emplace_back([&](uint32_t) { ++old_updates; });
    auto old_island = std::make_shared<LiveIsland>(LiveIsland{
        {{"north", 0xdeadbeef}, {"south", 0xcafebabe}}, old_signal, old_signal, 197,
    });
    const auto old_registry = make_registry();
    const auto new_registry = make_registry(true);
    const ArtifactContract before{1, 2, old_registry->state_layout_fingerprint, 4, 5};
    const ArtifactContract after{2, 3, new_registry->state_layout_fingerprint, 4, 6};
    const auto old_view = make_view(*old_registry, "old island");
    const auto new_view = make_view(*new_registry, "new island");
    const auto old_dispatch = resident_dispatch();
    const auto new_dispatch = resident_dispatch();

    std::vector<std::string> lines;
    AgentStreamSink sink([&](std::string_view line) { lines.emplace_back(line); });
    DevIsolationController isolation(1, sink);
    FastRefreshCoordinator coordinator(isolation, {1, before, old_view, old_registry, old_dispatch,
                                                   old_island});
    std::stop_token old_stop;
    {
        auto frame = coordinator.begin_frame();
        check(frame.has_value());
        old_stop = frame->island_stop_token();
    }
    unsigned stops = 0;
    std::stop_callback on_stop(old_stop, [&] {
        check(coordinator.active_generation() == 5);
        ++stops;
    });

    constexpr uint32_t codec = 41;
    constexpr uint64_t signal_id = 7;
    const InstanceKey app{1, std::nullopt};
    bool missing_default = true;
    bool validator_trap = false;
    unsigned imports = 0;
    std::weak_ptr<CandidateIsland> last_import;

    const PathBMigration migration{
        .view_registry = new_registry,
        .export_snapshot = [&](const void* island, const DispatchTable& dispatch) {
            check(island == old_island.get() && &dispatch == old_dispatch.get());
            const auto& old = *static_cast<const LiveIsland*>(island);
            check(old.primary == old.secondary);
            return StateSnapshot{{
                {{9, "south"}, "Row", "count", codec, false, {}, encode_u32(old.rows.at("south"))},
                {app, "Store", "secondary", codec, true, signal_id, encode_u32(old.secondary->value)},
                {app, "Store", "removed", codec, false, {}, encode_u32(old.removed)},
                {{9, "north"}, "Row", "count", codec, false, {}, encode_u32(old.rows.at("north"))},
                {app, "Store", "primary", codec, true, signal_id, encode_u32(old.primary->value)},
            }};
        },
        .describe_schema = [&](const StateSnapshot& old) {
            StateSchema schema{{
                {app, "Store", "secondary", codec, true, true, {}},
                {app, "Store", "primary", codec, true, true, {}},
                {app, "Store", "added", codec, false, true, encode_u32(29)},
            }};
            for (const auto& field : old.fields) {
                if (field.instance_key.row_key) {
                    schema.fields.push_back({field.instance_key, "Row", "count", codec, false, true, {}});
                }
            }
            if (missing_default) {
                schema.fields.push_back({{10, {}}, "Store", "required", codec, false, true, {}});
            }
            return schema;
        },
        .import_snapshot = [&](const StateSnapshot& snapshot, const DispatchTable& dispatch) -> IslandHandle {
            check(&dispatch == new_dispatch.get());
            ++imports;
            auto candidate = std::make_shared<CandidateIsland>();
            last_import = candidate;
            std::map<uint64_t, std::shared_ptr<Signal>> slots;
            check(snapshot.fields.size() == 5);
            for (const auto& field : snapshot.fields) {
                check(field.codec_id == codec);
                const auto value = decode_u32(field.value_bytes);
                if (field.instance_key.row_key) {
                    candidate->rows.emplace(*field.instance_key.row_key, value);
                } else if (field.is_signal) {
                    check(field.shared_signal_id == signal_id);
                    auto& slot = slots[*field.shared_signal_id];
                    if (!slot) slot = std::make_shared<Signal>(Signal{value, {}});
                    check(slot->value == value);
                    if (field.field_name == "primary") candidate->primary = slot;
                    else if (field.field_name == "secondary") candidate->secondary = slot;
                    else check(false);
                } else {
                    check(field.field_name == "added");
                    candidate->added = value;
                }
            }
            return candidate;
        },
        .remount = [&](const RefreshGeneration& candidate) {
            check(candidate.view.bytes == new_view.bytes && candidate.dispatch == new_dispatch);
            const auto typed = std::static_pointer_cast<CandidateIsland>(candidate.island);
            check(typed->primary && typed->primary == typed->secondary);
            check(typed->primary != old_signal && typed->primary->subscribers.empty() && !typed->memo);
            const auto compute = [island = std::weak_ptr(typed)](uint32_t value) {
                if (const auto live = island.lock()) live->memo = value ^ live->added;
            };
            typed->primary->subscribers.emplace_back(compute);
            compute(typed->primary->value);

            const std::jthread observer([&] {
                check(!coordinator.begin_frame());
                check(!coordinator.begin_async_completion(1, 12));
                check(coordinator.active_generation() == 1);
            });
            if (validator_trap) throw std::runtime_error("candidate validator trap");
        },
    };
    const auto request = [&](uint64_t generation) {
        return RefreshRequest{generation, after, new_view, [&] { return new_dispatch; }, migration};
    };
    const auto check_rollback = [&](uint64_t generation, std::string_view reason) {
        check(coordinator.active_generation() == 1 && coordinator.accept_async_completion(1, 12));
        check(!coordinator.accept_async_completion(generation, 12));
        check(isolation.state() == DevHostState::Active && isolation.active_generation() == 1);
        check(isolation.redbox_warning() && isolation.redbox_warning()->find(reason) != std::string::npos);
        const auto rollback = parse_line(lines.back());
        check(rollback.at("event").text() == "rollback");
        check(rollback.at("attempted_generation").number<uint64_t>() == generation);
        check(rollback.at("rollback_generation").number<uint64_t>() == 1);
        check(rollback.at("reason").text() == reason);
        auto frame = coordinator.begin_async_completion(1, 12);
        check(frame && frame->state().island == old_island && frame->state().dispatch == old_dispatch);
        check(frame->state().view.bytes == old_view.bytes && !old_stop.stop_requested() && stops == 0);
        const auto live = std::static_pointer_cast<LiveIsland>(frame->state().island);
        check(live->removed == 197 && live->rows.at("south") == 0xcafebabe);
        ++live->rows.at("north");
        live->secondary->set(live->secondary->value + 1);
    };

    const auto missing = coordinator.refresh(request(2));
    check(missing.status == RefreshStatus::Rejected && missing.path == FastRefreshPath::PathB);
    check(missing.migration_error == MigrationError::MissingRequiredDefault && imports == 0);
    check(lines.size() == 1);
    check_rollback(2, "missing required default for Store.required");

    missing_default = false;
    validator_trap = true;
    const auto trapped = coordinator.refresh(request(3));
    check(trapped.status == RefreshStatus::Rejected && imports == 1 && last_import.expired());
    check(lines.size() == 2);
    check_rollback(3, "candidate validator trap");
    check(old_updates == 2);

    validator_trap = false;
    const auto migrated = coordinator.refresh(request(4));
    check(migrated.status == RefreshStatus::Published && migrated.path == FastRefreshPath::PathB);
    check(isolation.active_generation() == 4 && !isolation.redbox_warning());
    check(lines.size() == 3 && parse_line(lines.back()).at("event").text() == "fast_refresh_path_b");
    check(imports == 2 && stops == 0 && !old_stop.stop_requested());

    check(!coordinator.accept_async_completion(1, 12));
    check(!coordinator.accept_async_completion(3, 12));
    check(!coordinator.begin_async_completion(1, 12));
    check(coordinator.accept_async_completion(4, 12));
    auto frame = coordinator.begin_async_completion(4, 12);
    check(frame && frame->state().generation == 4 && frame->state().dispatch == new_dispatch);
    check(frame->state().view.bytes == new_view.bytes && frame->state().view_registry == new_registry);
    check(!frame->island_stop_token().stop_requested());
    const auto live = std::static_pointer_cast<CandidateIsland>(frame->state().island);
    check(live == last_import.lock());
    check(live->rows == old_island->rows && live->rows.at("north") == 0xdeadbef1);
    check(live->added == 29 && live->primary == live->secondary);
    check(live->primary->value == 0x81234569 && live->memo == (0x81234569 ^ 29));
    live->secondary->set(103);
    check(live->primary->value == 103 && live->memo == (103 ^ 29));
    check(old_updates == 2 && old_signal->value == 0x81234569);

    frame.reset();
    check(coordinator.refresh({5, after, new_view, {}, std::nullopt}).status == RefreshStatus::Published);
    check(stops == 1 && old_stop.stop_requested());
}

} // namespace

int main() {
    test_classifier();
    test_path0();
    test_path_a_rejection();
    test_path_a();
    test_path_b();
    test_trap_after_publication_rolls_back();
    std::cout << "Fast refresh: 6/6 PASS\n";
}
