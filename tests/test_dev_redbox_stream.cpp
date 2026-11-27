#include "keel/dev/redbox_stream.hpp"
#include "keel/sema/json.hpp"
#include "keel/view_backend/kview_wire.hpp"

#include <array>
#include <barrier>
#include <cstdint>
#include <cstdlib>
#include <iostream>
#include <source_location>
#include <string>
#include <string_view>
#include <thread>
#include <vector>

#if !defined(_WIN32)
#include <cerrno>
#include <pthread.h>
#include <signal.h>
#include <sys/wait.h>
#include <unistd.h>
#endif

using namespace keel::dev;
using namespace keel::view_backend;

namespace {

void check(bool condition, std::string_view message = "check failed",
           const std::source_location location = std::source_location::current()) {
    if (condition) return;
    std::cerr << location.file_name() << ':' << location.line() << ": " << message << '\n';
    std::exit(EXIT_FAILURE);
}

struct SourceMapFixture {
    std::vector<uint8_t> module;
    KviewSourceMap source_map;
    KviewSourceMapEntry entry;
};

SourceMapFixture make_source_map_fixture() {
    ViewHirUnit unit;
    unit.target_abi_id = target_abi_id(8);
    unit.state_layout_fingerprint = compute_state_layout_fingerprint(unit.target_abi_id, {});

    ViewNode root;
    root.structural_slot_id = 1;
    root.primitive = PrimitiveKind::Text;
    root.source_span = {"src/ui/memo.keel", 42, 7, 42, 31};
    unit.templates = {{1, {root}}};

    KviewEncodeOptions options;
    options.include_source_map = true;
    auto bytes = encode_kview_module(unit, options);

    const auto module = KviewModuleView::read(bytes);
    const auto program = read_kview_program(*module.section(SectionTag::PROG), 0);
    auto decoded = decode_kview_source_map(bytes);
    check(decoded.has_value(), "fixture must contain a decoded SMAP");
    check(decoded->entries().size() == 1, "fixture must contain exactly one SMAP entry");

    const auto entry = decoded->entries().front();
    check(entry.pc == program.offset, "fixture source map must point at the program start");
    check(entry.location == SourceLocation{"src/ui/memo.keel", 42, 7},
          "fixture source map must preserve file, line, and column");
    return {std::move(bytes), std::move(*decoded), entry};
}

keel::sema::Json parse_line(const std::string& line) {
    check(!line.empty() && line.back() == '\n', "JSONL line must end with a newline");
    check(line.find('\n') == line.size() - 1,
          "JSONL line contains an unescaped interior newline");
    keel::sema::JsonReader reader(std::string_view(line).substr(0, line.size() - 1));
    auto result = reader.read();
    check(std::holds_alternative<keel::sema::Json::Object>(result.value),
          "JSONL line must parse as an object");
    return result;
}

void test_smap_resolution() {
    auto fixture = make_source_map_fixture();

    TrapRecord trap;
    trap.trap_kind = TrapKind::BoundsCheck;
    trap.kview_pc = fixture.entry.pc;
    trap.native_location = {"generated/native_stub.cpp", 900, 4};
    trap.message = "memo index out of bounds";

    const auto mapped = resolve_view_trap(trap, &fixture.source_map);
    check(mapped.origin == SourceOrigin::KviewSmap, "SMAP match must take precedence");
    check(mapped.location == SourceLocation{"src/ui/memo.keel", 42, 7},
          "SMAP must restore the exact file:line:col");
    check(mapped.kview_pc == fixture.entry.pc, "resolved kview PC must be preserved");

    trap.kview_pc = fixture.entry.pc + 1;
    const auto native = resolve_view_trap(trap, &fixture.source_map);
    check(native.origin == SourceOrigin::NativeDwarf,
          "unmatched kview PC must fall back to native DWARF");
    check(native.location == trap.native_location,
          "native DWARF fallback must preserve its source location");

    trap.kview_pc.reset();
    trap.native_location = {};
    const auto unresolved = resolve_view_trap(trap, &fixture.source_map);
    check(unresolved.origin == SourceOrigin::Unresolved,
          "missing SMAP and DWARF information must be unresolved");
}

void test_trap_redbox_recovery_cycle() {
    const auto fixture = make_source_map_fixture();
    std::vector<std::string> lines;
    AgentStreamSink sink([&lines](std::string_view line) { lines.emplace_back(line); });
    DevIsolationController controller(7, 6, sink);

    TrapRecord trap;
    trap.trap_kind = TrapKind::BoundsCheck;
    trap.kview_pc = fixture.entry.pc;
    trap.native_location = {"generated/native_stub.cpp", 900, 4};
    trap.message = "memo index 3 out of bounds";
    trap.component_stack = {"App", "OrderPanel", "memo_total"};
    trap.trigger_events = {{"pointerdown", 11, 1}, {"recompute_memo", 12, 2}};

    controller.on_isolated_trap(trap, &fixture.source_map);

    check(controller.state() == DevHostState::RedboxIsolated, "trap must enter Redbox isolation");
    check(controller.last_good_generation() == 6, "trap must preserve the last good generation");
    check(controller.active_generation() == 6, "host must stay on the last good generation");
    const auto& redbox = controller.active_redbox();
    check(redbox.has_value(), "Redbox diagnostic must be active");
    check(redbox->trap_kind == TrapKind::BoundsCheck, "Redbox must retain the trap kind");
    check(redbox->source == SourceLocation{"src/ui/memo.keel", 42, 7},
          "Redbox must expose the resolved source location");
    check(redbox->rollback_generation == 6, "Redbox must expose the rollback generation");
    check(redbox->component_stack == trap.component_stack,
          "Redbox must retain the component stack");
    check(redbox->trigger_events == trap.trigger_events,
          "Redbox must retain the trigger sequence");

    check(lines.size() == 1, "isolation must emit exactly one trap event");
    const auto trap_json = parse_line(lines[0]);
    check(trap_json.at("event").text() == "trap", "trap JSONL event name");
    check(trap_json.at("trap_kind").text() == "BoundsCheck", "trap JSONL kind");
    check(trap_json.at("file").text() == "src/ui/memo.keel", "trap JSONL file");
    check(trap_json.at("line").number<uint64_t>() == 42, "trap JSONL line");
    check(trap_json.at("col").number<uint64_t>() == 7, "trap JSONL column");
    check(trap_json.at("generation").number<uint64_t>() == 7,
          "trap JSONL failing generation");
    check(trap_json.at("rollback_generation").number<uint64_t>() == 6,
          "trap JSONL rollback generation");
    const auto stack = trap_json.at("component_stack").items();
    check(stack.size() == 3 && stack[2].text() == "memo_total",
          "trap JSONL component stack");
    const auto triggers = trap_json.at("trigger_events").items();
    check(triggers.size() == 2 &&
              triggers[0].at("name").text() == "pointerdown" &&
              triggers[1].at("sequence").number<uint64_t>() == 2,
          "trap JSONL trigger sequence");

    controller.on_generation_published(8, FastRefreshPath::Path0, 1);

    check(controller.state() == DevHostState::Active, "published generation must clear Redbox");
    check(controller.active_generation() == 8, "published generation must become active");
    check(controller.last_good_generation() == 8, "published generation must become last good");
    check(!controller.active_redbox().has_value(), "recovered host must drop the Redbox");
    check(lines.size() == 3, "recovery must emit path0 and recovered events");

    const auto refresh_json = parse_line(lines[1]);
    check(refresh_json.at("event").text() == "fast_refresh_path0",
          "Path 0 fast-refresh event name");
    check(refresh_json.at("generation").number<uint64_t>() == 8,
          "Path 0 fast-refresh generation");
    check(refresh_json.at("latency_ms").number<uint64_t>() == 1,
          "Path 0 fast-refresh latency");

    const auto recovered_json = parse_line(lines[2]);
    check(recovered_json.at("event").text() == "recovered", "recovered event name");
    check(recovered_json.at("generation").number<uint64_t>() == 8,
          "recovered event generation");
    check(recovered_json.at("recovered_from_redbox").flag(),
          "recovered event must identify the Redbox transition");
}

void test_failed_path_b_rollback() {
    std::vector<std::string> lines;
    AgentStreamSink sink([&lines](std::string_view line) { lines.emplace_back(line); });
    DevIsolationController controller(5, 5, sink);

    controller.on_migration_failed(6, "snapshot field type mismatch");

    check(controller.state() == DevHostState::Active, "migration failure must not isolate the host");
    check(controller.active_generation() == 5, "failed candidate must not become active");
    check(controller.last_good_generation() == 5, "last good generation must remain untouched");
    check(!controller.active_redbox().has_value(), "rollback warning is not an isolated trap");
    check(controller.redbox_warning().has_value() &&
              controller.redbox_warning()->find("snapshot field type mismatch") !=
                  std::string::npos,
          "migration failure must be recorded as a Redbox warning");

    check(lines.size() == 1, "migration failure must emit exactly one rollback event");
    const auto rollback_json = parse_line(lines[0]);
    check(rollback_json.at("event").text() == "rollback", "rollback JSONL event name");
    check(rollback_json.at("path").text() == "path_b", "rollback JSONL refresh path");
    check(rollback_json.at("attempted_generation").number<uint64_t>() == 6,
          "rollback JSONL attempted generation");
    check(rollback_json.at("last_good_generation").number<uint64_t>() == 5,
          "rollback JSONL last good generation");
    check(rollback_json.at("reason").text() == "snapshot field type mismatch",
          "rollback JSONL reason");
}

#if !defined(_WIN32)
void test_broken_pipe_preserves_sigpipe_state() {
    const pid_t child = fork();
    check(child >= 0, "fork broken-pipe test child");
    if (child == 0) {
        struct sigaction action{};
        action.sa_handler = SIG_DFL;
        sigemptyset(&action.sa_mask);
        sigset_t sigpipe;
        sigemptyset(&sigpipe);
        sigaddset(&sigpipe, SIGPIPE);
        int fds[2];
        if (sigaction(SIGPIPE, &action, nullptr) != 0 ||
            pthread_sigmask(SIG_UNBLOCK, &sigpipe, nullptr) != 0 ||
            pipe(fds) != 0 || close(fds[0]) != 0) _exit(1);

        AgentStreamSink sink(fds[1]);
        sigset_t mask;
        if (sink.emit("probe") || errno != EPIPE) _exit(2);
        if (pthread_sigmask(SIG_BLOCK, nullptr, &mask) != 0 ||
            sigismember(&mask, SIGPIPE) != 0) _exit(3);

        sigset_t pending;
        if (pthread_sigmask(SIG_BLOCK, &sigpipe, nullptr) != 0 ||
            pthread_kill(pthread_self(), SIGPIPE) != 0 ||
            sigpending(&pending) != 0 || sigismember(&pending, SIGPIPE) != 1) _exit(4);
        if (sink.emit("probe") || errno != EPIPE) _exit(5);
        if (pthread_sigmask(SIG_BLOCK, nullptr, &mask) != 0 ||
            sigismember(&mask, SIGPIPE) != 1 ||
            sigpending(&pending) != 0 || sigismember(&pending, SIGPIPE) != 1) _exit(6);
        _exit(0);
    }

    int status = 0;
    pid_t waited;
    do {
        waited = waitpid(child, &status, 0);
    } while (waited < 0 && errno == EINTR);
    check(waited == child && WIFEXITED(status) && WEXITSTATUS(status) == 0,
          "broken-pipe child must return EPIPE and preserve SIGPIPE state");
}
#endif

void test_concurrent_jsonl_integrity_and_escaping() {
    constexpr size_t thread_count = 4;
    constexpr size_t events_per_thread = 50;
    const std::string text =
        "quote=\"host\" slash=\\ newline=\n tab=\t control=\x01 "
        "\xe8\xae\xa2\xe5\x8d\x95 \xf0\x9f\x92\xb3";

    std::vector<std::string> lines;
    AgentStreamSink sink([&lines](std::string_view line) { lines.emplace_back(line); });
    std::barrier start(static_cast<std::ptrdiff_t>(thread_count));
    std::vector<std::thread> threads;
    threads.reserve(thread_count);
    for (size_t thread_index = 0; thread_index < thread_count; ++thread_index) {
        threads.emplace_back([&, thread_index] {
            start.arrive_and_wait();
            for (size_t event_index = 0; event_index < events_per_thread; ++event_index) {
                (void)sink.emit("probe", JsonValue::object({
                    {"thread", JsonValue::integer(thread_index)},
                    {"index", JsonValue::integer(event_index)},
                    {"text", JsonValue::string(text)},
                }));
            }
        });
    }
    for (auto& thread : threads) thread.join();

    check(lines.size() == thread_count * events_per_thread,
          "each concurrent event must produce exactly one line");
    std::array<std::array<bool, events_per_thread>, thread_count> seen{};
    for (const auto& line : lines) {
        const auto json = parse_line(line);
        check(json.at("event").text() == "probe", "concurrent event name");
        const auto thread_index = json.at("thread").number<size_t>();
        const auto event_index = json.at("index").number<size_t>();
        check(thread_index && *thread_index < thread_count, "concurrent thread index");
        check(event_index && *event_index < events_per_thread, "concurrent event index");
        check(!seen[*thread_index][*event_index],
              "duplicate or interleaved concurrent event");
        seen[*thread_index][*event_index] = true;
        check(json.at("text").text() == text,
              "escaped quotes, controls, and UTF-8 must round-trip");
    }
    for (const auto& thread : seen)
        for (const auto event : thread) check(event, "missing concurrent event");
}

} // namespace

int main() {
    test_smap_resolution();
    test_trap_redbox_recovery_cycle();
    test_failed_path_b_rollback();
#if !defined(_WIN32)
    test_broken_pipe_preserves_sigpipe_state();
#endif
    test_concurrent_jsonl_integrity_and_escaping();
    std::cout << "PASS: all Redbox source-map and agent-stream tests\n";
}
