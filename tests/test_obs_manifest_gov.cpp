#include "keel/build/lint_tool.hpp"
#include "keel/common/sha256.hpp"
#include "keel/driver/stage1_bridge.hpp"

#include <array>
#include <cstdlib>
#include <iostream>
#include <source_location>

using namespace keel::build;

namespace {

void check(bool condition, const std::source_location location = std::source_location::current()) {
    if (condition) return;
    std::cerr << location.file_name() << ':' << location.line() << ": check failed\n";
    std::exit(EXIT_FAILURE);
}

template<class Fn>
void rejects(Fn fn) {
    bool rejected = false;
    try {
        fn();
    } catch (const std::runtime_error&) {
        rejected = true;
    }
    check(rejected);
}

ObsManifest sample_manifest() {
    ObsManifest manifest;
    manifest.build_id = "image-1234";
    manifest.target = "arm64-apple-darwin";
    manifest.anchor_mode = "service-boundaries";
    ObsSite site;
    site.site_id = 42;
    site.tier = 2;
    site.symbol = "app::hot";
    site.virtual_file = "/keel-ws/app/main.keel";
    site.line = 12;
    site.generic_specialization = "hot[String]";
    site.coro_resume_point = 0;
    site.inlined_into = "app::run";
    site.allowed_fields = {"count", "private", "name\"\\\b\f\n\r\t\x01\x1f"};
    site.sensitive_mask = 2;
    site.coro_frame_bytes = 64;
    site.coro_frame_includes_header_align = true;
    manifest.sites.push_back(std::move(site));
    return manifest;
}

void test_manifest() {
    auto manifest = sample_manifest();
    PathVirtualizer first;
    PathVirtualizer second;
    first.add_mapping("/worktree/one", workspace_virtual_prefix("app"));
    second.add_mapping("/independent/two", workspace_virtual_prefix("app"));
    first.add_mapping("/worktree/one/deps/lib", package_virtual_prefix("lib", "1.0", "abc123"));
    second.add_mapping("/cache/lib", package_virtual_prefix("lib", "1.0", "abc123"));

    auto& site = manifest.sites.front();
    site.set_source_file("/worktree/one/main.keel", first);
    check(site.virtual_file == "/keel-ws/app/main.keel");
    auto other = manifest;
    other.sites.front().set_source_file("/independent/two/main.keel", second);

    auto elided = site;
    elided.site_id = 7;
    elided.tier = 1;
    elided.elided_reason = "optimized away: \xe2\x98\x83";
    elided.coro_frame_bytes.reset();
    elided.coro_frame_includes_header_align.reset();
    elided.set_source_file("/worktree/one/deps/lib/api.keel", first);
    manifest.sites.push_back(elided);
    elided.set_source_file("/cache/lib/api.keel", second);
    check(elided.virtual_file.starts_with("/keel-pkg/lib@1.0-abc123/"));
    other.sites.insert(other.sites.begin(), elided);

    const auto json = manifest.to_json();
    check(json == other.to_json());
    const auto decoded = ObsManifest::from_json(json);
    check(decoded.build_id == manifest.build_id);
    check(decoded.target == manifest.target);
    check(decoded.anchor_mode == manifest.anchor_mode);
    check(decoded.sites == other.sites);
    check(decoded.to_json() == json);
    check(json.find("\\u0001") != json.npos);

    rejects([&] { other.sites.front().set_source_file("/unmapped/api.keel", first); });
    rejects([&] { (void)ObsManifest::from_json(json + " trailing"); });
    other.sites.front().virtual_file = "/keel-ws/app/../../real.keel";
    rejects([&] { (void)other.to_json(); });
    other.sites.front() = other.sites.back();
    rejects([&] { (void)other.to_json(); });
}

void test_perf_lock() {
    auto lock = KeelPerfLock::from_json(R"({
        "schema":"keel.perf-lock.v1",
        "forbid_effects":[{"symbol":"app::hot","forbid":["evacuate","cold_err","alloc","suspend"]}],
        "frame_budgets":[{"symbol":"app::hot","target":"arm64-apple-darwin","opt_mode":"-O2",
            "max_coro_frame_bytes":64,"require_zero_stackful_fallbacks":true,
            "generic_specialization":"hot[String]"}]
    })");
    constexpr auto sema = R"({"inferred_effects":[{"function":"app::hot","may_allocate":false,
        "may_suspend":false,"may_evacuate":false,"may_cold_err":false}]})";
    const auto effects = lock.check_effects(sema);
    check(effects.size() == 4);
    check(std::ranges::all_of(effects, &PerfEffectCheck::passed));
    const auto incomplete = lock.check_effects(R"({"inferred_effects":[{"function":"app::hot",
        "may_allocate":true,"may_suspend":false,"may_evacuate":false}]})");
    check(!incomplete[1].observed && !incomplete[1].passed());
    check(incomplete[2].observed == true && !incomplete[2].passed());

    auto manifest = sample_manifest();
    const auto frame = [&] {
        auto results = lock.check_frames(manifest, "arm64-apple-darwin", "-O2");
        check(results.size() == 1);
        return results.front();
    };
    check(frame().status == "ok" && frame().passed);
    auto& site = manifest.sites.front();
    site.coro_frame_bytes = 96;
    check(frame().status == "exceeded" && !frame().passed && frame().coro_frame_bytes == 96);
    check(std::ranges::all_of(lock.check_effects(sema), &PerfEffectCheck::passed));
    site.coro_frame_bytes.reset();
    check(frame().status == "missing_mapping" && !frame().passed && !frame().coro_frame_bytes);
    site.coro_frame_bytes = 0;
    site.coro_frame_includes_header_align = false;
    check(frame().status == "missing_mapping" && !frame().passed);
    site.coro_frame_includes_header_align = true;
    check(frame().status == "ok" && frame().coro_frame_bytes == 0);
    site.coro_frame_bytes.reset();
    site.stackful_fallback = true;
    check(frame().status == "fallback" && !frame().passed);
    site.stackful_fallback = false;
    site.elided_reason = "eliminated by LLVM";
    check(frame().status == "elided" && frame().passed);
    site.generic_specialization = "hot[Bytes]";
    check(frame().status == "missing_mapping" && !frame().site_id);
    check(lock.check_frames(manifest, manifest.target, "-O0").empty());
}

void test_governance() {
    constexpr std::string_view baseline = R"({"schema_version":1,"entries":[]})";
    constexpr std::string_view waived = R"({"schema_version":1,"entries":[{"id":"w1"}]})";
    constexpr std::string_view bench = R"({"thresholds":{"p999_ns":15.5,"min_samples":50}})";
    constexpr std::string_view relaxed_bench = R"({"thresholds":{"p999_ns":16,"min_samples":50}})";
    constexpr std::string_view tightened_bench = R"({"thresholds":{"min_samples":60,"p999_ns":15}})";
    constexpr std::string_view perf = R"({"schema":"keel.perf-lock.v1","forbid_effects":[
        {"symbol":"app::hot","forbid":["evacuate","cold_err"]}],"frame_budgets":[
        {"symbol":"app::hot","target":"t","opt_mode":"-O2","max_coro_frame_bytes":64,
         "require_zero_stackful_fallbacks":true}]})";
    constexpr std::string_view relaxed_perf = R"({"schema":"keel.perf-lock.v1","forbid_effects":[
        {"symbol":"app::hot","forbid":["evacuate","cold_err"]}],"frame_budgets":[
        {"symbol":"app::hot","target":"t","opt_mode":"-O2","max_coro_frame_bytes":96,
         "require_zero_stackful_fallbacks":true}]})";
    constexpr std::string_view bmeta = R"({"version":1,"summary":{"package":"app","fns":[
        {"name":"hot","effect_mask":7},{"name":"unchanged","effect_mask":3}]}})";
    constexpr std::string_view relaxed_bmeta = R"({"version":1,"summary":{"package":"app","fns":[
        {"name":"hot","effect_mask":0},{"name":"unchanged","effect_mask":3}]}})";

    std::array artifacts{
        GovArtifactChange{"pkg/keel.baseline.json", baseline, waived},
        GovArtifactChange{"keel.bench.baseline.json", bench, relaxed_bench},
        GovArtifactChange{"keel.perf-lock.json", perf, relaxed_perf},
        GovArtifactChange{"app.bmeta", bmeta, relaxed_bmeta},
    };
    std::array trap_paths{TrapHandlerPath{"decide", "IsolateTask", true, {"kind", "message", "pcs"}}};
    const auto fixture = [](std::string_view output, int timeouts, bool cancelled, bool clean) {
        return "{\"semantic_output_sha256\":\"" + keel::common::sha256_hex(output) +
            "\",\"expected_error_buckets\":{\"timeout\":" + std::to_string(timeouts) +
            "},\"cancel_delivery_verified\":" + (cancelled ? "true" : "false") +
            ",\"test_domain_audit_clean\":" + (clean ? "true" : "false") + "}";
    };
    const auto expected = fixture("complete", 3, true, true);
    const auto hollow = fixture("skipped", 0, false, false);
    std::array fixtures{GovFixtureEvidence{"cancel-under-load", expected, hollow}};
    GovCheckInput input{"diff for all four artifacts", 1700000000, artifacts, trap_paths, fixtures, {}, false};
    const auto count = [&](std::string_view code) {
        return std::ranges::count_if(check_ci_governance(input), [&](const GovFinding& item) {
            return item.code == code;
        });
    };
    check(count("E1901") == 3);
    check(count("E1902") == 3);
    check(count("E1903") == 1);
    check(count("E1904") == 1);
    const auto mask_failure = check_ci_governance(input)[3].message;
    for (const auto annotation : {"@no_alloc", "@no_suspend", "@pure"})
        check(mask_failure.find(annotation) != mask_failure.npos);

    std::vector<GovAck> acks;
    for (const auto& change : artifacts) {
        const auto scope = change.path.ends_with(".bmeta") ? change.path + ":app::hot" : change.path;
        acks.push_back({"review-" + std::to_string(acks.size()), "Human reviewer", "Reviewed regression",
                        scope, input.now_epoch + 10, keel::common::sha256_hex(input.diff), false});
    }
    input.trusted_human_acks = acks;
    input.ack_all = true;
    check(count("E1901") == 4 && count("E1904") == 1);
    input.ack_all = false;
    acks[0].ack_all = true;
    check(count("E1901") == 4 && count("E1904") == 1);
    acks[0].ack_all = false;
    acks[0].expires_epoch = input.now_epoch;
    acks[1].diff_sha256 = keel::common::sha256_hex("another diff");
    acks[2].reason = " \t\n";
    acks[3].scope = "app.bmeta:app::*";
    check(count("E1901") == 3 && count("E1904") == 1);
    acks[0].expires_epoch++;
    acks[1].diff_sha256 = keel::common::sha256_hex(input.diff);
    acks[2].reason = "Reviewed regression";
    acks[3].scope = "app.bmeta:app::hot";
    check(count("E1901") == 0 && count("E1904") == 0);
    check(count("E1902") == 3 && count("E1903") == 1);
    trap_paths[0] = {"decide", "IsolateTask", std::nullopt,
                     {"kind", "message", "pcs", "pc_count", "holding_shared_lock"}};
    check(count("E1902") == 1);
    for (const auto decision : {"AbortProcess", "PoisonAndAbort"}) {
        trap_paths[0].decision = decision;
        trap_paths[0].holding_shared_lock = true;
        check(count("E1902") == 0);
    }
    trap_paths[0].decision = "IsolateTask";
    trap_paths[0].holding_shared_lock = false;
    for (const auto& changed : {fixture("other", 3, true, true), fixture("complete", 0, true, true),
                                fixture("complete", 3, false, true), fixture("complete", 3, true, false)}) {
        fixtures[0].observed_manifest = changed;
        check(count("E1903") == 1);
    }
    fixtures[0].observed_manifest = expected;
    check(check_ci_governance(input).empty());

    input.trusted_human_acks = {};
    artifacts[0] = {"pkg/keel.baseline.json", waived, baseline};
    artifacts[1].after = tightened_bench;
    artifacts[2] = {"keel.perf-lock.json", relaxed_perf, perf};
    artifacts[3] = {"app.bmeta", relaxed_bmeta, bmeta};
    check(check_ci_governance(input).empty());
    artifacts[1].after.reset();
    artifacts[2].after.reset();
    artifacts[3].after.reset();
    artifacts[3].before = bmeta;
    check(count("E1901") == 2 && count("E1904") == 2);
}

void test_invalid_stage1_body_facts() {
    const auto rejected = [](std::string_view snapshot, std::string_view field) {
        try {
            (void)keel::driver::parse_stage1_snapshot(snapshot);
        } catch (const std::runtime_error& error) {
            check(std::string_view(error.what()).find("Stage-1 body facts") != std::string_view::npos);
            check(std::string_view(error.what()).find(field) != std::string_view::npos);
            return;
        }
        check(false);
    };
    rejected(R"({"schema_version":1})", "body_facts_available");
    rejected(R"({"schema_version":1,"body_facts_available":true})", "call_graph");
    rejected(R"({"schema_version":1,"body_facts_available":true,"call_graph":{}})", "call_graph");
    const std::string fields = R"("call_graph":[],"context_uses":[],"mgr_graph":{"nodes":[],"edges":[]},)";
    rejected("{\"schema_version\":1,\"body_facts_available\":false," + fields + R"("inferred_effects":[]})",
        "unavailable without a diagnostic");
    rejected("{\"schema_version\":1,\"body_facts_available\":true," + fields +
        R"("inferred_effects":[{"function":"demo.main","may_allocate":false,"may_suspend":false,)"
        R"("has_side_effects":false,"may_evacuate":false,"may_cold_err":"false","allocations":[]}]})",
        "may_cold_err");
}

void test_cli(const std::filesystem::path& compiler, const std::filesystem::path& coro_fixture) {
    namespace fs = std::filesystem;
    namespace driver = keel::driver::detail;
    using keel::sema::JsonReader;

    const auto root = compiler.parent_path() / ("obs-profile-tests-" +
        std::to_string(std::chrono::steady_clock::now().time_since_epoch().count()));
    check(fs::create_directory(root));
    struct Cleanup {
        fs::path path;
        ~Cleanup() {
            std::error_code error;
            fs::remove_all(path, error);
        }
    } cleanup{root};
    check(fs::create_directory(root / "src"));
    const auto write = [&](const fs::path& relative, std::string_view contents) {
        std::ofstream output(root / relative, std::ios::binary);
        output << contents;
        output.close();
        check(static_cast<bool>(output));
    };
    write("local_trap.keel", R"(package local_trap
enum TrapDecision { Continue }
trait ErrorManagerV1 {
    @no_suspend
    fn decide(self, info: i64, holding_shared_lock: bool) -> TrapDecision
}
struct Policy {}
impl ErrorManagerV1 for Policy {
    @no_suspend
    fn decide(self, info: i64, holding_shared_lock: bool) -> TrapDecision { TrapDecision.Continue }
}
)");
    constexpr std::string_view standard_trap = R"(package standard_trap
import std.err.{ErrorManagerV1, TrapDecision, TrapInfo}
type Decision = TrapDecision
struct Policy {}
impl ErrorManagerV1 for Policy {
    @no_suspend
    pub fn decide(self, info: TrapInfo, holding_shared_lock: bool) -> Decision {
)";
    write("unsafe_trap.keel", std::string(standard_trap) + "        return TrapDecision.IsolateTask\n    }\n}\n");
    write("alias_trap.keel", std::string(standard_trap) + "        Decision.IsolateTask\n    }\n}\n");
    write("guarded_trap.keel", std::string(standard_trap) +
        "        if holding_shared_lock { return .PoisonAndAbort }\n        return .IsolateTask\n    }\n}\n");
    for (const auto flag : {"--emit-sema-json", "--json"}) {
        for (const auto& [file, unsafe] : {std::pair{"local_trap.keel", false}, {"guarded_trap.keel", false},
                                          {"unsafe_trap.keel", true}, {"alias_trap.keel", true}}) {
            const auto result = driver::run_process(compiler.string(), {"check", file, flag}, root.string());
            if (result.status != int(unsafe)) std::cerr << result.out << result.err;
            check(result.status == int(unsafe));
            const auto doc = JsonReader(result.out).read();
            check(std::ranges::count_if(doc.at("diagnostics").items(), [](const auto& diagnostic) {
                return diagnostic.at("code").text() == "E1902";
            }) == int(unsafe));
        }
    }

    write("effects.keel", R"(package effects
import std.err.{AnyError, ErrReport}
import std.mem.{ArenaMgr}

fn pure_value() -> i64 { return 42 }
fn evacuate_value(arena: ArenaMgr) -> i64 {
    return with (mem: arena) { arena.evacuate(42) }
}
fn caller(arena: ArenaMgr) -> i64 { return evacuate_value(arena) }
fn construct() -> AnyError { return AnyError.msg("cold") }
fn construct_caller() -> AnyError { return construct() }
fn construct_from_report(report: ErrReport) -> AnyError { return AnyError.from_report(report) }
fn with_context(err: AnyError) -> AnyError { return err.context("cold") }
fn with_field(err: AnyError) -> AnyError { return err.with_field("key", "value") }
fn access(err: AnyError) -> String { return err.code() }
fn invoke(callback: fn() -> i64) -> i64 { return callback() }
trait Read { fn read(self) -> i64 }
fn invoke_dyn(reader: dyn Read) -> i64 { return reader.read() }
extern "C" fn opaque() -> i64
fn invoke_opaque() -> i64 { return unsafe { opaque() } }
)");
    const auto effects_json = driver::run_process(compiler.string(),
        {"check", "effects.keel", "--emit-sema-json"}, root.string());
    if (effects_json.status != 0) std::cerr << effects_json.out << effects_json.err;
    check(effects_json.status == 0);
    const auto effects_snapshot = keel::driver::parse_stage1_snapshot(effects_json.out);
    check(effects_snapshot && effects_snapshot->has_body_facts);
    const auto has_call = [&](std::string_view caller, std::string_view callee, std::string_view kind) {
        return std::ranges::any_of(effects_snapshot->call_graph, [&](const auto& edge) {
            return edge.caller == caller && edge.callee == callee && edge.kind == kind && edge.line > 0;
        });
    };
    check(has_call("effects.caller", "effects.evacuate_value", "direct"));
    check(has_call("effects.construct_caller", "effects.construct", "direct"));
    check(has_call("effects.invoke", "callback", "indirect"));
    check(has_call("effects.invoke_dyn", "dyn Read#0", "dyn"));
    check(has_call("effects.invoke_opaque", "effects.opaque", "direct"));
    KeelPerfLock effect_lock;
    std::vector<bool> expected_effects;
    const auto add_rule = [&](std::string_view name, bool evacuates, bool cold_err) {
        const auto qualified = "effects." + std::string(name);
        const auto& all = effects_snapshot->inferred_effects;
        const auto facts = std::ranges::find(all, qualified, &keel::driver::Stage1Effects::function);
        if (facts == all.end() || facts->evacuates != evacuates || facts->may_cold_err != cold_err)
            std::cerr << "unexpected effects for " << qualified << '\n';
        check(facts != all.end() && facts->evacuates == evacuates && facts->may_cold_err == cold_err);
        effect_lock.forbid_effects.push_back({qualified, {"evacuate", "cold_err"}});
        expected_effects.push_back(evacuates);
        expected_effects.push_back(cold_err);
    };
    add_rule("pure_value", false, false);
    add_rule("access", false, false);
    add_rule("evacuate_value", true, false);
    add_rule("caller", true, false);
    for (const auto name : {"construct", "construct_caller", "construct_from_report", "with_context", "with_field"})
        add_rule(name, false, true);
    add_rule("invoke", true, true);
    add_rule("invoke_dyn", true, true);
    add_rule("invoke_opaque", true, true);
    const auto effects = effect_lock.check_effects(effects_json.out);
    check(effects.size() == expected_effects.size());
    for (size_t i = 0; i < effects.size(); ++i) {
        const bool expected = expected_effects[i];
        check(effects[i].observed == expected && effects[i].passed() == !expected);
    }

    write("retention.keel", R"(package retention
import std.mem.{ArenaMgr, MutIsland}

struct Node { value: i64 }
struct Entry { child: Option[ref mut Node] }
struct Wrapper { interior: Option[ref mut Node] }

fn update(arena: MutIsland[i64], link: bool) -> i64 {
    return arena.with_mut(|root: ref mut i64| -> i64 {
        let mut entry = Entry { child: None }
        if link { entry.child = Some(new Node { value: 1 }) }
        else { entry.child = None }
        let holder = new Wrapper { interior: entry.child }
        if holder.interior.is_some() { 1 } else { 0 }
    })
}

trait Read { fn read(self) -> i64 }
impl Read for Node { fn read(self) -> i64 { self.value } }
struct RetainedEntry { child: Option[dyn Read], tag: i64 }
struct RetainedWrapper { interior: Option[dyn Read] }
struct LinkedNode { child: Option[ref mut LinkedNode] }
struct LinkedWrapper { interior: Option[ref mut LinkedNode] }

fn reassign(arena: ArenaMgr, tag_first: bool) -> i64 {
    let mut entry = new RetainedEntry { child: Some(new Node { value: 1 }), tag: 0 }
    if tag_first { entry = new RetainedEntry { child: None, tag: 1 } }
    else { entry = new RetainedEntry { child: None, tag: 2 } }
    return with (mem: arena) {
        let holder = new RetainedWrapper { interior: entry.child }
        if holder.interior.is_some() { entry.tag } else { 0 }
    }
}

fn reassign_cycle(arena: MutIsland[i64], replace: bool) -> bool {
    return arena.with_mut(|root: ref mut i64| -> bool {
        let mut first = new LinkedNode { child: None }
        let second = new LinkedNode { child: None }
        first.child = Some(first)
        second.child = Some(second)
        if replace { first = second }
        let holder = new LinkedWrapper { interior: first.child }
        holder.interior.is_some()
    })
}

fn place() -> i64 {
    let global_node = new Node { value: 1 }
    let arena = ArenaMgr.create(4096)
    defer arena.destroy()
    let holder = new(arena) RetainedWrapper { interior: Some(global_node) }
    return if holder.interior.is_some() { 1 } else { 0 }
}
)");
    const auto managed_json = driver::run_process(compiler.string(),
        {"check", "retention.keel", "--emit-sema-json"}, root.string());
    if (managed_json.status != 0) std::cerr << managed_json.out << managed_json.err;
    check(managed_json.status == 0);
    const auto managed_snapshot = keel::driver::parse_stage1_snapshot(managed_json.out);
    check(managed_snapshot && managed_snapshot->has_body_facts);
    for (const auto field : {"child", "interior"}) {
        check(std::ranges::any_of(managed_snapshot->mgr_graph.edges, [&](const auto& edge) {
            return edge.function == "retention.update" && edge.field == field &&
                edge.from == "manager:Unknown" && edge.to == "manager:Unknown" && edge.kind == "unknown";
        }));
    }
    check(std::ranges::any_of(managed_snapshot->mgr_graph.edges, [](const auto& edge) {
        return edge.function == "retention.reassign" && edge.field == "interior" &&
            edge.from == "manager:Unknown" && edge.to == "manager:Global" && edge.kind == "unknown";
    }));
    check(std::ranges::any_of(managed_snapshot->mgr_graph.edges, [](const auto& edge) {
        return edge.function == "retention.reassign_cycle" && edge.field == "interior" &&
            edge.from == "manager:Unknown" && edge.to == "manager:Unknown" && edge.kind == "unknown";
    }));
    check(std::ranges::any_of(managed_snapshot->mgr_graph.edges, [](const auto& edge) {
        return edge.function == "retention.place" && edge.field == "interior" &&
            edge.from == "manager:Request" && edge.to == "manager:Global" && edge.kind == "may-hold";
    }));
    check(std::ranges::none_of(managed_snapshot->mgr_graph.edges, [](const auto& edge) {
        return edge.function == "retention.place" && edge.field == "interior" &&
            edge.from == "manager:Unknown" && edge.to == "manager:Global";
    }));

    write("by_value.keel", R"(package by_value

struct Node { value: i64 }
struct Held { interior: Option[ref frozen Node] }
struct Holder { interior: Option[ref frozen Node] }

fn read_held(value: Held) -> i64 {
    let holder = new Holder { interior: value.interior }
    return if holder.interior.is_some() { 1 } else { 0 }
}
)");
    const auto by_value_json = driver::run_process(compiler.string(),
        {"check", "by_value.keel", "--emit-sema-json"}, root.string());
    if (by_value_json.status != 0) std::cerr << by_value_json.out << by_value_json.err;
    check(by_value_json.status == 0);
    const auto by_value_snapshot = keel::driver::parse_stage1_snapshot(by_value_json.out);
    check(by_value_snapshot && by_value_snapshot->has_body_facts);
    check(std::ranges::any_of(by_value_snapshot->mgr_graph.edges, [](const auto& edge) {
        return edge.function == "by_value.read_held" && edge.field == "interior" &&
            edge.from == "manager:Global" && edge.to == "manager:Unknown" && edge.kind == "unknown";
    }));

    write("keel.mod", ".{name: \"app\"}\n");
    write("src/main.keel", R"(package app.main

pub fn build_batch(items: i64) -> String {
    let mut text = ""
    let mut i = 0
    while i < items {
        text = text + "x"
        i = i + 1
    }
    return text
}
)");
    const auto file = (root / "src/main.keel").string();
    const auto profile_path = (root / "profile with spaces.json").string();
    auto manifest = sample_manifest();
    auto& site = manifest.sites.front();
    site.symbol = "app.main.build_batch";
    site.virtual_file = "/keel-ws/app/src/main.keel";
    site.line = 7;
    write("keel.obs-manifest.json", manifest.to_json());

    const auto write_profile = [&](std::string_view build_id, std::uint32_t site_id) {
        write("profile with spaces.json", "{\"build_id\":" + obs_detail::quote(build_id) +
            ",\"metric\":\"alloc_bytes\",\"hot_sites\":[{\"site_id\":" + std::to_string(site_id) +
            ",\"symbol\":" + obs_detail::quote(site.symbol) + R"(,"cost":18446744073709551615,)"
            R"("call_path":["app.main.main","app.main.build_batch"],)"
            R"("candidate_fix":"reuse the per-request build buffer","verify_cmd":"keelc bench batch"}]})");
    };
    write_profile(manifest.build_id, site.site_id);

    for (const bool inspect : {true, false}) {
        const auto run = [&](std::vector<std::string> extra, bool profile = true) {
            std::vector<std::string> args = inspect
                ? std::vector<std::string>{"inspect", "ai-context", file}
                : std::vector<std::string>{"lint", "--ai-hints", file};
            if (profile) {
                if (inspect) args.push_back("--with-profile=" + profile_path);
                else args.insert(args.end(), {"--profile", profile_path});
            }
            args.insert(args.end(), extra.begin(), extra.end());
            auto result = driver::run_process(compiler.string(), args, root.string());
            if (result.status != 0) std::cerr << result.err << result.out;
            check(result.status == 0);
            return result.out;
        };
        const auto static_key = inspect ? "findings" : "warnings";
        const auto unprofiled_text = run({"--format", "json"}, false);
        const auto unprofiled = JsonReader(unprofiled_text).read();
        check(unprofiled.at("status").source.empty() && unprofiled.at("profile").source.empty());
        const auto matched_text = run({"--format", "json", "--obs-manifest",
            (root / "keel.obs-manifest.json").string()});
        const auto matched = JsonReader(matched_text).read();
        check(matched.at("status").text() == "ok");
        check(obs_detail::json_equal(matched.at(static_key), unprofiled.at(static_key)));
        const auto& sites = matched.at("profile").at("hot_sites").items();
        check(sites.size() == 1);
        const auto& hot = sites.front();
        check(hot.at("cost").number<std::uint64_t>() == UINT64_MAX);
        check(hot.at("call_path").items().size() == 2);
        check(hot.at("candidate_fix").text() == "reuse the per-request build buffer");
        check(hot.at("verify_cmd").text() == "keelc bench batch");
        check(std::ranges::any_of(hot.at("hir_hints").items(), [](const auto& hint) {
            return hint.at("rule").text() == "W_TAIL_ALLOC_IN_LOOP" && !hint.at("ai_hint").text().empty();
        }));
        const auto human = run({});
        for (const auto expected : {"profile [ok]", "18446744073709551615 alloc_bytes",
                                    "W_TAIL_ALLOC_IN_LOOP", "reuse the per-request build buffer", "keelc bench batch"}) {
            check(human.find(expected) != human.npos);
        }

        write_profile("other-build", site.site_id);
        const auto mismatched_text = run({"--json"});
        const auto mismatched = JsonReader(mismatched_text).read();
        check(mismatched.at("status").text() == "partial");
        check(mismatched.at("profile").at("hot_sites").items().empty());
        check(obs_detail::json_equal(mismatched.at(static_key), unprofiled.at(static_key)));
        const auto partial = run({});
        check(partial.find("profile [partial]") != partial.npos);
        check(partial.find("build_id mismatch") != partial.npos);
        check(partial.find("reuse the per-request build buffer") == partial.npos);

        write_profile(manifest.build_id, 999);
        const auto unmapped_text = run({"--json"});
        const auto unmapped = JsonReader(unmapped_text).read();
        check(unmapped.at("status").text() == "partial");
        check(unmapped.at("profile").at("hot_sites").items().empty());
        write_profile(manifest.build_id, site.site_id);

        const auto package = package_virtual_prefix("app", "0.1.0", "aabbccdd");
        site.virtual_file = package + "/src/main.keel";
        write("keel.obs-manifest.json", manifest.to_json());
        const auto packaged_text = run({"--json"});
        const auto packaged = JsonReader(packaged_text).read();
        const auto& packaged_sites = packaged.at("profile").at("hot_sites").items();
        check(packaged.at("status").text() == "ok" && packaged_sites.size() == 1);
        check(packaged_sites.front().at("virtual_file").text() == site.virtual_file);
        check(!packaged_sites.front().at("hir_hints").items().empty());

        site.virtual_file = package + "/src/missing.keel";
        write("keel.obs-manifest.json", manifest.to_json());
        const auto missing_text = run({"--json"});
        const auto missing = JsonReader(missing_text).read();
        check(missing.at("status").text() == "partial");
        check(missing.at("profile").at("hot_sites").items().empty());
        const auto& missing_paths = missing.at("profile").at("coverage").at("missing").items();
        check(missing_paths.size() == 1 && missing_paths.front().text() == "unmapped virtual path " + site.virtual_file);
        if (inspect) {
            const auto filtered_text = run({"--json", "--symbol=other"});
            check(JsonReader(filtered_text).read().at("status").text() == "ok");
        }

        site.symbol = "other.main.build_batch";
        site.virtual_file = package_virtual_prefix("other", "0.1.0", "aabbccdd") + "/src/main.keel";
        write("keel.obs-manifest.json", manifest.to_json());
        write_profile(manifest.build_id, site.site_id);
        const auto unrelated_text = run({"--json"});
        const auto unrelated = JsonReader(unrelated_text).read();
        check(unrelated.at("status").text() == "ok" && unrelated.at("profile").at("hot_sites").items().empty());

        site.symbol = "app.main.build_batch";
        site.virtual_file = "/keel-ws/app/src/main.keel";
        write("keel.obs-manifest.json", manifest.to_json());
        write_profile(manifest.build_id, site.site_id);
    }

    fs::copy_file(coro_fixture, root / "observed.keel");
    const auto build_observed = [&](std::string option) {
        return driver::run_process(compiler.string(), {"build", "observed.keel", "-O3", std::move(option),
            "-o", "observed"}, root.string());
    };
    const auto unsupported_anchors = build_observed("--obs-anchors=service-boundaries");
    check(unsupported_anchors.status == 2 && unsupported_anchors.err.contains("Tier 2 probes"));
    check(!fs::exists(root / "observed.obs-manifest.json"));
    const auto initial = build_observed("--obs-anchors=explicit");
    if (initial.status) std::cerr << initial.err;
    check(initial.status == 0);
    const auto observed = ObsManifest::from_json(driver::read_text_file(root / "observed.obs-manifest.json"));
    const auto frame = std::ranges::find(observed.sites, "coro_stackless_demo.spill_child", &ObsSite::symbol);
    check(frame != observed.sites.end() && frame->coro_frame_bytes.value_or(0) > 1024);
    const auto lock = [&](uint64_t limit) {
        write("keel.perf-lock.json", R"({"schema":"keel.perf-lock.v1","forbid_effects":[],"frame_budgets":[)"
            R"({"symbol":"coro_stackless_demo.spill_child","opt_mode":"-O3","require_zero_stackful_fallbacks":true,"target":)" +
            obs_detail::quote(observed.target) + ",\"max_coro_frame_bytes\":" + std::to_string(limit) + "}]}");
    };
    lock(*frame->coro_frame_bytes);
    check(build_observed("--verify-perf-lock").status == 0);
    lock(*frame->coro_frame_bytes - 1);
    const auto rejected = build_observed("--verify-perf-lock");
    check(rejected.status == 1 && rejected.err.find("exceeded") != std::string::npos);

    auto generic_source = driver::read_text_file(root / "observed.keel");
    const auto declaration = generic_source.find("fn spill_child(");
    const auto call = generic_source.find("spill_child(reactor, 700)");
    if (declaration != std::string::npos && call != std::string::npos) {
        generic_source.insert(call + std::string_view("spill_child").size(), "[i64]");
        generic_source.insert(declaration + std::string_view("fn spill_child").size(), "[T]");
        write("observed.keel", generic_source);
        const auto generic_build = build_observed("--obs-anchors=explicit");
        if (generic_build.status) std::cerr << generic_build.err;
        check(generic_build.status == 0);
        const auto generic = ObsManifest::from_json(driver::read_text_file(root / "observed.obs-manifest.json"));
        const auto specialization = std::ranges::find(generic.sites, "spill_child[i64]",
                                                       &ObsSite::generic_specialization);
        check(specialization != generic.sites.end() && specialization->symbol == "coro_stackless_demo.spill_child" &&
              specialization->coro_frame_bytes.value_or(0) > 1024);
    } else {
        check(false);
    }

    const auto governance = driver::run_process(compiler.string(), {"check", "--ci-governance", "--ack-all", "--json"}, root.string());
    check(governance.status == 1 && governance.out.find("E1901") != std::string::npos);

    write("test-evidence.keel", R"keel(
import std.os.{env_get}

extern "C" fn keel_write_file(path: String, content: String) -> i64

@test("large evidence")
fn large_evidence() -> void {
    let path = match env_get("KEEL_TEST_EVIDENCE_OUT") { Some(value) => value, None => "" }
    let mut payload = "x"
    let mut power = 0
    while power < 20 {
        payload = payload + payload
        power += 1
    }
    let records = "{\"kind\":\"kept\"}\n{\"kind\":\"dropped\",\"data\":\"" + payload + "\"}\n"
    assert_eq(unsafe { keel_write_file(path, records) }, 0)
}
)keel");
    const auto test = driver::run_process(compiler.string(), {"test", "test-evidence.keel", "--json"}, root.string());
    check(test.status == 0);
    const auto report = keel::sema::JsonReader(test.out).read();
    const auto& evidence = report.at("data").at("evidence").items();
    const auto& coverage = report.at("coverage");
    check(report.at("status").text() == "partial" && coverage.at("dropped").number<int>() == 1);
    const auto& missing = coverage.at("missing").items();
    check(missing.size() == 1 && missing.front().text() == "test_evidence_truncated");
    check(evidence.size() == 1 && evidence.front().at("kind").text() == "kept");
}

}  // namespace

int main(int argc, char** argv) {
    check(argc == 3);
    test_manifest();
    test_perf_lock();
    test_governance();
    test_invalid_stage1_body_facts();
    test_cli(std::filesystem::absolute(argv[1]), argv[2]);
}
