#include "keel/build/wasm_split.hpp"

#include <chrono>
#include <cstdlib>
#include <future>
#include <iostream>
#include <source_location>

namespace {

using namespace keel;
using namespace keel::build;
namespace fs = std::filesystem;

void check(bool passed, std::string_view message,
           const std::source_location location = std::source_location::current()) {
    if (!passed)
        throw std::runtime_error(std::string(location.file_name()) + ":" + std::to_string(location.line()) +
                                 ": " + std::string(message));
}

template<class Run>
void rejects(Run run) {
    try {
        run();
    } catch (const std::invalid_argument&) {
        return;
    }
    check(false, "expected invalid_argument");
}

constexpr std::string_view source = R"keel(package app

// Keep this comment with the route.
import route // The comment contains import route.
import charts as ch
import pdf.{
    Export, // Keep this item comment.
}
import guarded
lazy import already

@no_suspend
fn view() -> i64 {
    return 0
}
)keel";

WasmTraceSymbols symbols_fixture() {
    WasmTraceSymbols symbols;
    symbols.entry = "app";
    symbols.monolithic_app_bytes = 900;
    symbols.eager_std_bytes = 100;
    symbols.packages = {
        {"app", WasmLayer::L2, 100}, {"keel_rt_core", WasmLayer::L0, 40},
        {"std_core", WasmLayer::L0Std, 60}, {"std.json", WasmLayer::L0Std, 60},
        {"route", WasmLayer::L1, 200}, {"charts", WasmLayer::L1, 150},
        {"pdf", WasmLayer::L1, 250}, {"util", WasmLayer::L1, 100},
        {"guarded", WasmLayer::L1, 100}, {"already", WasmLayer::L2, 50},
    };
    symbols.functions = {
        {0, "main", "app", "main.keel", 20, 15, false, {{1, false, 21}, {2, false, 22}}},
        {1, "open", "route", "route.keel", 1, 20, false, {{6, false, 2}, {7, false, 3}}},
        {2, "draw ✨", "charts", "charts.keel", 1, 20, false, {}},
        {3, "view", "app", "main.keel", 12, 5, true, {{4, false, 13}}},
        {4, "helper", "app", "helper.keel", 5, 5, false, {{5, false, 7}}},
        {5, "read", "guarded", "guard.keel", 1, 5, false, {}},
        {6, "util", "util", "util.keel", 1, 5, false, {}},
        {7, "decode", "std.json", "", 0, 10, false, {}},
        {8, "export", "pdf", "pdf.keel", 1, 15, false, {}},
    };
    symbols.imports = {
        {"main.keel", "app", "route", false}, {"main.keel", "app", "charts", false},
        {"main.keel", "app", "pdf", false}, {"main.keel", "app", "guarded", false},
        {"main.keel", "app", "already", true},
        {"route.keel", "route", "std.json", false}, {"route.keel", "route", "util", false},
    };
    symbols.source_hashes["main.keel"] = blake3_hex(source);
    symbols.build_id = symbols.fingerprint("fixture-artifacts");
    return symbols;
}

WasmRuntimeTrace runtime_fixture(const std::string& id) {
    return {id, {{"boot", 0, 4.5}, {"open_editor", 4.5, 30}, {"export_pdf", 30, 40}},
        {{0, 0, 1.25, "boot", wasm_trace_no_caller, 1},
         {1, 1, 6.5, "open_editor", 0, 1},
         {2, 2, 7, "open_editor", 0, 2}}, 3};
}

template<class T>
void round_trip(const T& value) {
    check(T::parse(value.json()).json() == value.json(), "JSON round trip changed data");
}

void test_json() {
    auto symbols = symbols_fixture();
    check(symbols.build_id == symbols.fingerprint("fixture-artifacts"), "build ID includes its previous value");
    check(symbols.build_id != symbols.fingerprint("new-artifact"), "build ID ignored artifact identity");
    round_trip(symbols);
    round_trip(runtime_fixture(symbols.build_id));
    auto json = symbols.json();
    json.replace(json.find("✨"), std::string_view("✨").size(), R"(\u2728)");
    check(WasmTraceSymbols::parse(json).functions.at(2).name == "draw ✨", "Unicode escape was lost");
    auto plan = WasmSplitPlan{symbols.build_id, "app", {"route"}, {"guarded"},
        {{"tools", {"charts", "pdf"}}}, {{"settings", {"route", "pdf"}}}, {{"main.keel", "route", true}},
        "quotes \" slashes \\ and control\n"};
    round_trip(plan);
    const auto old_validation = WasmSplitValidation::parse(R"({"ok":true,"errors":[],
        "before_first_load_bytes":1000,"after_first_load_bytes":300,"saved_bytes":700,"saved_pct":70})");
    check(old_validation.ok && old_validation.saved_bytes == 700 && !old_validation.net_savings_positive,
          "legacy validation must remain readable without a gzip estimate");
    check(WasmApplyPlanResult::parse(R"({"ok":true,"dry_run":true,"edits":[]})").ok,
          "legacy apply result must remain readable");
    rejects([] { (void)WasmSplitPlan::parse(R"({"schema":"keel.wasm-split-plan.v2"})"); });
    rejects([] { (void)WasmRuntimeTrace::parse(R"({"schema":"keel.wasm-trace.v1","build_id":"id",
        "phases":[],"hits":[],"total_unique_functions":-1})"); });
    rejects([] { (void)WasmRuntimeTrace::parse(R"({"schema":"keel.wasm-trace.v1","schema":"other"})"); });
}

void test_analysis() {
    const auto symbols = symbols_fixture();
    auto trace = runtime_fixture(symbols.build_id);
    const auto report = analyze_wasm_trace(symbols, trace);
    round_trip(report);
    check(report.total_function_bytes == 100, "function byte denominator");
    check(report.boot_hot.raw_bytes == 15 && report.boot_hot.pct == 15, "boot partition");
    check(report.deferred_by_phase.at("open_editor").raw_bytes == 40, "interaction partition");
    check(report.cold_never_called.raw_bytes == 45 && report.cold_never_called.pct == 45, "cold partition");
    check(report.functions.at(1).first_touch.caller_fn_id == 0, "dynamic causal edge");
    check(report.functions.at(8).classification == "cold_never_called" &&
          report.functions.at(8).first_touch.hit_count == 0, "cold function counter");
    check(report.boot_hot_packages.raw_bytes == 100 &&
          report.deferred_packages_by_phase.at("open_editor").raw_bytes == 350 &&
          report.cold_never_called_packages.raw_bytes == 660, "package partitions");

    const auto package = [&](std::string_view name) -> const WasmProfilePackage& {
        const auto match = std::ranges::find_if(report.packages, [&](const auto& p) { return p.symbol.name == name; });
        check(match != report.packages.end(), "profile package missing");
        return *match;
    };
    check(package("keel_rt_core").immutable_static && package("std_core").immutable_static &&
          package("std.json").immutable_static && !package("util").immutable_static, "layer immutability");
    check(package("std.json").deferred_dependency && package("util").deferred_dependency &&
          !package("guarded").deferred_dependency, "dependency-only deferral");
    check(report.no_suspend_constraints.size() == 1, "expected exactly one protected edge");
    const auto& constraint = report.no_suspend_constraints.front();
    check(constraint.caller_fn == "view" && constraint.caller_file == "main.keel" &&
          constraint.caller_line == 12 && constraint.callee_package == "guarded" &&
          constraint.cut_file == "helper.keel" && constraint.cut_line == 7, "wrong E0920 call path");
    check(report.recommended_plan.lazy_packages == std::vector<std::string>{"already", "charts", "pdf", "route"},
          "unexpected recommended routes");
    check(report.validation.ok && report.validation.before_first_load_bytes == 1000 &&
          report.validation.after_first_load_bytes == 300 && report.validation.saved_bytes == 700 &&
          report.validation.saved_pct == 70, "incorrect first-load savings");
    std::ranges::reverse(trace.hits);
    check(analyze_wasm_trace(symbols, trace).json() == report.json(), "analysis is sensitive to hit array order");
    trace.build_id = "stale";
    rejects([&] { (void)analyze_wasm_trace(symbols, trace); });
    trace.build_id = symbols.build_id;
    trace.hits.front().fn_id = 1000;
    rejects([&] { (void)analyze_wasm_trace(symbols, trace); });
}

void test_net_savings() {
    WasmTraceSymbols symbols;
    symbols.build_id = "net-savings";
    symbols.entry = "app";
    symbols.packages = {{"app", WasmLayer::L2, 1000, 500}, {"cold", WasmLayer::L1, 180, 90}};
    symbols.imports = {{"main.keel", "app", "cold", false}};
    symbols.monolithic_app_bytes = 1140;
    symbols.monolithic_wasm_gzip_bytes = 570;
    symbols.layered_loader_gzip_bytes = 2850;
    const WasmRuntimeTrace trace{symbols.build_id, {{"boot", 0, 1}}, {}, 0};

    const auto tiny = analyze_wasm_trace(symbols, trace);
    check(tiny.recommended_plan.lazy_packages == std::vector<std::string>{"cold"} &&
          tiny.validation.ok && tiny.validation.errors.empty(), "tiny cut should pass structural validation");
    check(tiny.estimated_monolith_wasm_gzip_bytes == 570 &&
          tiny.estimated_layered_overhead_gzip_bytes == 3126 && tiny.estimated_cold_deferred_bytes == 90 &&
          tiny.estimated_first_load_delta_bytes == 3036 && !tiny.net_savings_positive &&
          tiny.recommendation == "keep_standalone" && !tiny.warnings.empty(), tiny.json());

    symbols.packages.back().raw_bytes = 8000;
    symbols.packages.back().gzip_bytes = 4000;
    symbols.monolithic_app_bytes = 8960;
    symbols.monolithic_wasm_gzip_bytes = 4480;
    const auto substantial = analyze_wasm_trace(symbols, trace);
    check(substantial.validation.ok && substantial.net_savings_positive &&
          substantial.estimated_first_load_delta_bytes == -874 && substantial.recommendation == "split" &&
          substantial.warnings.empty(), substantial.json());
    check(validate_wasm_split_plan(substantial.recommended_plan, symbols).json() == substantial.validation.json(),
          "validated plan and trace analysis disagree on net savings");
    round_trip(substantial);

    symbols.packages.back().gzip_bytes = 3126;
    symbols.monolithic_wasm_gzip_bytes = 3606;
    const auto even = analyze_wasm_trace(symbols, trace);
    check(even.validation.ok && even.estimated_first_load_delta_bytes == 0 && !even.net_savings_positive,
          "break-even split must not be recommended");

    symbols.packages.push_back({"already", WasmLayer::L2, 1000, 500});
    symbols.imports.push_back({"main.keel", "app", "already", true});
    const auto layered = analyze_wasm_trace(symbols, trace);
    check(layered.validation.ok && layered.estimated_layered_overhead_gzip_bytes == 256 &&
          layered.estimated_cold_deferred_bytes == 3126 && layered.net_savings_positive, layered.json());
    auto prefetched = layered.recommended_plan;
    prefetched.prefetch_hints["app"] = {"cold"};
    const auto startup = validate_wasm_split_plan(prefetched, symbols);
    check(startup.ok && startup.estimated_cold_deferred_bytes == 0 &&
          !startup.net_savings_positive && startup.recommendation == "keep_monolith", startup.json());
}

void test_phase_indices() {
    const auto symbols = symbols_fixture();
    WasmRuntimeTrace trace{symbols.build_id, {{"boot", 0, 1}, {"interaction", 1, 1}, {"boot", 1, 2}},
        {{0, 0, 1, "boot", wasm_trace_no_caller, 1, 0}, {1, 1, 1, "boot", 0, 1, 2}}, 2};
    round_trip(trace);
    const auto report = analyze_wasm_trace(symbols, WasmRuntimeTrace::parse(trace.json()));
    check(report.boot_hot.raw_bytes == 15 && report.deferred_by_phase.at("boot").raw_bytes == 20,
          "first touches in repeated phases must follow their interval index");
    check(report.functions.at(1).first_touch.phase_index == 2 &&
          report.functions.at(1).classification == "deferred_by_phase", report.json());
    check(report.deferred_packages_by_phase.at("boot").raw_bytes == 200, "later boot package placed in startup");

    trace.hits[1].phase_index.reset();
    rejects([&] { (void)analyze_wasm_trace(symbols, trace); });
    trace.hits[1].phase_index = 1;
    rejects([&] { (void)analyze_wasm_trace(symbols, trace); });
    trace.hits[1].phase_index = 3;
    rejects([&] { (void)analyze_wasm_trace(symbols, trace); });
    trace.hits[0].phase_index = 2;
    trace.hits[0].first_call_ms = 0;
    trace.hits[1].phase_index = 2;
    rejects([&] { (void)analyze_wasm_trace(symbols, trace); });
    trace.hits[0].first_call_ms = 1;
    trace.hits[1].phase_index = 0;
    rejects([&] { (void)analyze_wasm_trace(symbols, trace); });
}

const WasmSplitError& diagnostic(const WasmSplitValidation& validation, std::string_view code) {
    const auto match = std::ranges::find_if(validation.errors, [&](const auto& error) { return error.code == code; });
    check(!validation.ok && match != validation.errors.end(), validation.json());
    check(!match->message.empty() && !match->hint.empty(), "diagnostic lacks actionable text");
    return *match;
}

WasmSplitPlan baseline(const WasmTraceSymbols& symbols) {
    return analyze_wasm_trace(symbols, runtime_fixture(symbols.build_id)).recommended_plan;
}

WasmSplitPlan guarded_cut(WasmSplitPlan plan) {
    plan.lazy_packages.push_back("guarded");
    plan.rewrite_imports.push_back({"main.keel", "guarded", true});
    return plan;
}

void test_validation() {
    auto symbols = symbols_fixture();
    auto valid = baseline(symbols);
    auto acceptance = validate_wasm_split_plan(valid, symbols);
    check(acceptance.ok && acceptance.saved_pct == 70, acceptance.json());
    round_trip(acceptance);
    valid.prefetch_hints["entry settings"] = {"route", "charts"};
    check(validate_wasm_split_plan(valid, symbols).after_first_load_bytes == 300, "route prefetch counted at boot");
    valid.prefetch_hints["app"] = {"route", "util"};
    valid.package_groups["graph"] = {"route", "charts"};
    acceptance = validate_wasm_split_plan(valid, symbols);
    check(acceptance.ok && acceptance.after_first_load_bytes == 810 && acceptance.saved_pct == 19,
          "startup co-fetch closure double-counted or missed a chunk");

    const auto cut = guarded_cut(baseline(symbols));
    auto rejected = WasmSplitValidation::parse(validate_wasm_split_plan(cut, symbols).json());
    const auto& no_suspend = diagnostic(rejected, "E0920");
    check(no_suspend.package == "guarded" && no_suspend.file == "helper.keel" && no_suspend.line == 7,
          "wrong transitive diagnostic source");
    auto direct = symbols;
    direct.functions.at(3).calls = {{5, false, 13}};
    rejected = validate_wasm_split_plan(cut, direct);
    check(diagnostic(rejected, "E0920").line == 13, "wrong direct diagnostic source");
    auto separated = symbols;
    separated.functions.at(3).calls.front().suspendable_boundary = true;
    check(validate_wasm_split_plan(cut, separated).ok, "compiler-proven boundary blocks propagation");

    for (const auto& [package, code] : {std::pair{"keel_rt_core", "E_SPLIT_IMMUTABLE"},
            std::pair{"std_core", "E_SPLIT_IMMUTABLE"}, std::pair{"std.json", "E_SPLIT_IMMUTABLE"},
            std::pair{"does_not_exist", "E_SPLIT_UNKNOWN_PKG"}, std::pair{"app", "E_SPLIT_ENTRY"}}) {
        auto invalid = baseline(symbols);
        invalid.lazy_packages.push_back(package);
        const auto report = validate_wasm_split_plan(invalid, symbols);
        check(diagnostic(report, code).package == package, "incorrect diagnostic package");
    }
    auto invalid = baseline(symbols);
    invalid.package_groups["bad"] = {"std.json", "route"};
    (void)diagnostic(validate_wasm_split_plan(invalid, symbols), "E_SPLIT_IMMUTABLE");
    invalid = baseline(symbols);
    invalid.build_id = "stale";
    (void)diagnostic(validate_wasm_split_plan(invalid, symbols), "E_SPLIT_BUILD_ID");
    invalid = baseline(symbols);
    symbols.imports.push_back({"guard.keel", "guarded", "util", false});
    symbols.imports.push_back({"util.keel", "util", "guarded", false});
    (void)diagnostic(validate_wasm_split_plan(invalid, symbols), "E_SPLIT_CYCLE");
}

class Project {
public:
    Project() {
        std::random_device random;
        do { root = fs::temp_directory_path() / ("keel-wasm-split-test-" + std::to_string(random())); }
        while (!fs::create_directory(root));
    }
    ~Project() {
        std::error_code ignored;
        fs::remove_all(root, ignored);
    }

    void write(std::string_view file, std::string_view text) const {
        std::ofstream out(root / file, std::ios::binary);
        out << text;
        out.close();
        check(out.good(), "cannot write test source");
    }

    std::string read(std::string_view file) const {
        std::ifstream in(root / file, std::ios::binary);
        check(in.good(), "cannot read test source");
        std::ostringstream text;
        text << in.rdbuf();
        return std::move(text).str();
    }

    fs::path root;
};

void test_apply() {
    const Project project;
    project.write("main.keel", source);
    const auto symbols = symbols_fixture();
    auto plan = baseline(symbols);
    const auto verified = [](const WasmSplitSources&) { return std::string{}; };
    project.write(".keel-cache", "unavailable lock directory");
    const auto preview = apply_wasm_split_plan(plan, symbols, project.root, true, verified);
    check(!preview.net_savings_positive && preview.recommendation == "keep_monolith" &&
          !preview.warnings.empty(), "dry-run did not report the size warning");
    check(preview.ok && preview.dry_run && preview.edits.size() == 3, preview.json());
    round_trip(preview);
    check(project.read("main.keel") == source, "dry run changed source bytes");
    check(preview.edits[0].line == 4 && preview.edits[0].before == "import route" &&
          preview.edits[0].after == "lazy import route" && !preview.edits[0].applied, "wrong plain import diff");
    check(preview.edits[1].line == 5 && preview.edits[1].after == "lazy import charts as ch", "wrong alias diff");
    check(preview.edits[2].line == 6 && preview.edits[2].after ==
          "lazy import pdf.{\n    Export, // Keep this item comment.\n}", "wrong selective import diff");
    const auto unlocked = apply_wasm_split_plan(plan, symbols, project.root, false, verified);
    check(!unlocked.ok && project.read("main.keel") == source &&
          std::ranges::none_of(unlocked.edits, &WasmPlanEdit::applied), "lock failure allowed a source write");
    fs::remove(project.root / ".keel-cache");

    const auto blocked = apply_wasm_split_plan(guarded_cut(plan), symbols, project.root, false, verified);
    check(!blocked.ok && project.read("main.keel") == source, "invalid plan touched source");
    const auto guarded = std::ranges::find_if(blocked.edits, [](const auto& edit) { return edit.package == "guarded"; });
    check(guarded != blocked.edits.end() && guarded->blocked_reason.starts_with("E0920:") && !guarded->applied,
          "blocked import lacks explanation");

    auto unchecked = symbols;
    unchecked.source_hashes.clear();
    const auto malformed = std::string(source) + "\nfn missing_close() {\n";
    project.write("main.keel", malformed);
    const auto bad_source = apply_wasm_split_plan(plan, unchecked, project.root, false, verified);
    check(!bad_source.ok && project.read("main.keel") == malformed, "unbalanced source allowed a rewrite");

    project.write("main.keel", std::string(source) + "\n// Changed after profiling.\n");
    const auto stale = apply_wasm_split_plan(plan, symbols, project.root, false, verified);
    check(!stale.ok && project.read("main.keel").find("lazy import route") == std::string::npos,
          "stale analysis allowed a source write");
    project.write("main.keel", source);

    const auto applied = apply_wasm_split_plan(plan, symbols, project.root, false, verified);
    check(applied.ok && !applied.dry_run && applied.edits.size() == 3 &&
          std::ranges::all_of(applied.edits, &WasmPlanEdit::applied), applied.json());
    auto expected = std::string(source);
    for (const auto& edit : preview.edits)
        expected.replace(expected.find(edit.before, expected.find('\n', expected.find("// Keep this comment"))),
                         edit.before.size(), edit.after);
    const auto actual = project.read("main.keel");
    check(actual == expected, "reported import diffs did not match file changes");

    const auto second_pass = apply_wasm_split_plan(plan, symbols, project.root, false, verified);
    check(second_pass.ok && second_pass.edits.empty() && project.read("main.keel") == actual, "rewrite is not idempotent");

    auto eager = symbols;
    eager.source_hashes.clear();
    eager.imports.at(0).is_lazy = true;
    plan.lazy_packages.erase(std::ranges::find(plan.lazy_packages, "route"));
    plan.rewrite_imports[2].make_lazy = false;
    const auto undo = apply_wasm_split_plan(plan, eager, project.root, false, verified);
    check(undo.ok && undo.edits.size() == 1 && undo.edits.front().after == "import route", undo.json());
}

void test_concurrent_apply() {
    using namespace std::chrono_literals;
    const Project project;
    project.write("main.keel", source);
    const auto symbols = symbols_fixture();
    auto route = baseline(symbols);
    auto tools = route;
    std::erase(route.lazy_packages, "charts");
    std::erase(route.lazy_packages, "pdf");
    std::erase_if(route.rewrite_imports, [](const auto& rewrite) { return rewrite.target_package != "route"; });
    std::erase(tools.lazy_packages, "route");
    std::erase_if(tools.rewrite_imports, [](const auto& rewrite) { return rewrite.target_package == "route"; });

    const auto set_scratch = [](const char* path) {
#ifdef _WIN32
        check(_putenv_s("KEEL_SCRATCH_DIR", path ? path : "") == 0, "set scratch override");
#else
        check((path ? ::setenv("KEEL_SCRATCH_DIR", path, 1) : ::unsetenv("KEEL_SCRATCH_DIR")) == 0,
              "set scratch override");
#endif
    };
    const char* inherited = std::getenv("KEEL_SCRATCH_DIR");
    const auto original_scratch = inherited ? std::optional<std::string>(inherited) : std::nullopt;
    set_scratch((project.root / "route-scratch").string().c_str());

    std::promise<void> verifying_route, release_route, starting_tools;
    auto entered = verifying_route.get_future();
    auto release = release_route.get_future();
    auto started = starting_tools.get_future();
    auto first = std::async(std::launch::async, [&] {
        return apply_wasm_split_plan(route, symbols, project.root, false, [&](const WasmSplitSources&) {
            // The first writer already holds its lock. Start the next writer
            // with a different scratch root while this writer is paused.
            set_scratch((project.root / "tools-scratch").string().c_str());
            verifying_route.set_value();
            release.wait();
            return std::string{};
        });
    });
    if (entered.wait_for(5s) != std::future_status::ready) {
        release_route.set_value();
        check(false, first.get().json());
    }
    auto second = std::async(std::launch::async, [&] {
        starting_tools.set_value();
        return apply_wasm_split_plan(tools, symbols, project.root / ".", false,
            [](const WasmSplitSources&) { return std::string{}; });
    });
    started.wait();
    const auto waiting = second.wait_for(100ms);
    release_route.set_value();

    const auto winner = first.get();
    const auto loser = second.get();
    set_scratch(original_scratch ? original_scratch->c_str() : nullptr);
    check(waiting == std::future_status::timeout, "second apply did not wait for source verification");
    check(winner.ok && winner.edits.size() == 1 && winner.edits.front().applied, winner.json());
    check(!loser.ok && std::ranges::none_of(loser.edits, &WasmPlanEdit::applied), loser.json());
    auto expected = std::string(source);
    expected.insert(expected.find("\nimport route") + 1, "lazy ");
    check(project.read("main.keel") == expected, "expected only the winning rewrite");
}

}  // namespace

int main() {
    try {
        for (const auto& [name, run] : {std::pair{"JSON codecs", &test_json}, std::pair{"analysis", &test_analysis},
                std::pair{"phase indices", &test_phase_indices}, std::pair{"net savings", &test_net_savings},
                std::pair{"validation", &test_validation}, std::pair{"source application", &test_apply},
                std::pair{"concurrent application", &test_concurrent_apply}}) {
            run();
            std::cout << "PASS " << name << '\n';
        }
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
