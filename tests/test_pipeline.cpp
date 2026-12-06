#include "keel/build/registry.hpp"
#include "keel/build/resolver.hpp"
#include "keel/driver/driver.hpp"
#include "keel/codegen/llvm_backend.hpp"
#include "keel/codegen/kir_backend.h"
#include "keel/codegen/target_abi.hpp"
#include "keel/common/diag.hpp"
#include "keel/build/manifest.hpp"
#include "keel/build/options.hpp"
#include "keel/build/step_dag.hpp"
#include "keel/comptime/eval.hpp"
#include "keel/driver/loader.hpp"
#include "keel/frontend/lexer.hpp"
#include "keel/frontend/formatter.hpp"
#include "keel/frontend/parser.hpp"
#include "keel/ir/analysis.hpp"
#include "keel/ir/lower.hpp"
#include "keel/sema/bmeta.hpp"
#include "keel/sema/checker.hpp"
#include "keel/sema/json.hpp"

#include <atomic>
#include <barrier>
#include <cstdio>
#include <filesystem>
#include <fstream>
#include <future>
#include <iostream>
#include <sstream>
#include <string>
#include <thread>

#if !defined(_WIN32)
#include <sys/wait.h>
#endif

namespace {

int g_failed = 0;

void check(bool cond, const char* msg) {
    if (!cond) {
        std::cerr << "[FAIL] " << msg << "\n";
        ++g_failed;
    }
}

std::string run_and_capture(const std::string& cmd, int& exit_code) {
    std::string out;
#if defined(_WIN32)
    FILE* pipe = _popen(cmd.c_str(), "r");
#else
    FILE* pipe = popen(cmd.c_str(), "r");
#endif
    if (!pipe) {
        exit_code = -1;
        return out;
    }
    char buf[256];
    while (fgets(buf, sizeof(buf), pipe) != nullptr) out += buf;
#if defined(_WIN32)
    exit_code = _pclose(pipe);
#else
    exit_code = pclose(pipe);
#endif
    return out;
}

class TestSources {
public:
    explicit TestSources(std::string name) : directory_(std::filesystem::current_path() / (".keelc_sources_" + name)) {
        std::filesystem::create_directories(directory_);
    }
    ~TestSources() { std::error_code error; std::filesystem::remove_all(directory_, error); }

    std::string put(const std::string& name, std::string_view source) const {
        const auto path = directory_ / name;
        std::ofstream output(path);
        output << source;
        return path.string();
    }

private:
    std::filesystem::path directory_;
};

struct CliResult {
    int status = -1;
    std::string output;
};

CliResult run_phase0_cli(const std::filesystem::path& compiler, const std::vector<std::string>& arguments) {
    const auto quote = [](std::string_view argument) {
#if defined(_WIN32)
        return "\"" + std::string(argument) + "\"";
#else
        std::string result = "'";
        for (const char ch : argument) {
            if (ch == '\'') result += "'\\''";
            else result += ch;
        }
        return result + "'";
#endif
    };
    std::string command = quote(compiler.string());
    for (const auto& argument : arguments) command += " " + quote(argument);
#if defined(_WIN32)
    command = '"' + command + '"';
#endif
    CliResult result;
    result.output = run_and_capture(command, result.status);
#if !defined(_WIN32)
    if (result.status >= 0 && WIFEXITED(result.status)) result.status = WEXITSTATUS(result.status);
#endif
    return result;
}

void check_bench_envelope(const keel::sema::Json& report) {
    const auto& data = report.at("data");
    const auto& coverage = data.at("counter_coverage");
    const auto& counters = data.at("logical_counters");
    const auto& latency = data.at("latency_ns");
    const auto& pmu = coverage.at("pmu");
    check(report.at("schema_version").number<int>() == 1 && !report.at("build_id").text().empty() &&
          (report.at("status").text() == "ok" || report.at("status").text() == "partial") &&
          report.at("coverage").at("dropped").number<int>() == 0,
          "bench emits the RFC-0006 envelope");
    check(data.at("optimization").text() == "-O3" && data.at("warmup").number<int>() == 1 &&
          coverage.at("string_cstr_ptr_boundary").text() == "untracked" &&
          coverage.at("bytes_handle_boundary").text() == "untracked" &&
          coverage.at("samples").number<int>() == 3 && coverage.at("varying_counters").items().empty(),
          "bench declares default optimization, measured iterations and uncovered ABI boundaries");
    check(counters.at("evacuate_calls").number<int>() == 0 &&
          counters.at("chunk_acquires").number<int>() == 2 &&
          counters.at("chunk_slow_path_oversized").number<int>() == 1 &&
          counters.at("island_creates").number<int>() == 1 &&
          counters.at("island_freezes").number<int>() == 1 &&
          counters.at("cold_err_allocs_total").number<int>() == 1 &&
          counters.at("cold_err_live_final").number<int>() == 0 &&
          counters.at("heap_alloc_total").number<int>() == 2 &&
          counters.at("heap_live_handles_final").number<int>() == 0,
          "bench reports exact per-process counts and final live values");
    const auto p50 = latency.at("p50_ns").number<uint64_t>();
    const auto p99 = latency.at("p99_ns").number<uint64_t>();
    const auto p999 = latency.at("p999_ns").number<uint64_t>();
    check(latency.at("samples").number<int>() == 3 && p50 && p99 && p999 &&
          *p50 > 0 && *p50 <= *p99 && *p99 <= *p999,
          "bench reports ordered, positive process latency percentiles");
    const auto pmu_status = pmu.at("status").text();
    check(pmu_status == "unavailable"
          ? !pmu.at("reason").text().empty() && pmu.at("instructions_retired").items().empty()
          : (pmu_status == "ok" || pmu_status == "partial") &&
            pmu.at("scope").text() == "main_thread_user_space" && !pmu.at("instructions_retired").items().empty(),
          "requested PMU coverage contains real thread samples or an unavailable reason");
}

void test_phase0_cli() {
    namespace fs = std::filesystem;
    TestSources files("rfc6_p0_cli");
    const auto bench = files.put("bench.keel", R"KEEL(extern "C" fn keel_island_create_root(budget: i64, size: i64, align: i64) -> *mut void
extern "C" fn keel_island_freeze(island: *mut void) -> *mut void
extern "C" fn keel_island_release_frozen(island: *mut void)
extern "C" fn keel_cold_err_from_report(code: String, message: String, detail: String, site_id: u32) -> i64
extern "C" fn keel_cold_err_free(error: i64)
extern "C" fn keel_bytes_from_str_owned(text: String) -> i64
extern "C" fn keel_bytes_destroy(handle: i64)

fn main() -> i64 {
    let island = unsafe { keel_island_create_root(262144, 70000, 8) }
    let frozen = unsafe { keel_island_freeze(island) }
    unsafe { keel_island_release_frozen(frozen) }
    let error = unsafe { keel_cold_err_from_report("kind", "fixture", "", 0) }
    unsafe { keel_cold_err_free(error) }
    let bytes = unsafe { keel_bytes_from_str_owned("fixture") }
    unsafe { keel_bytes_destroy(bytes) }
    println("benchmark fixture stdout must not pollute JSON")
    return 0
}
)KEEL");
    const auto test = files.put("case_test.keel", R"KEEL(extern "C" fn keel_env_get(name: String) -> String

@test("observability environment")
fn observability_environment() -> void {
    assert_msg(unsafe { keel_env_get("KEEL_SIM_ENABLED") } == "1", "sim")
    assert_msg(unsafe { keel_env_get("KEEL_SIM_SEED") } == "18446744073709551615", "seed")
    assert_msg(unsafe { keel_env_get("KEEL_SIM_SHRINK") } == "1", "shrink")
    assert_msg(unsafe { keel_env_get("KEEL_TRACK_ALLOC") } == "cold_err", "track")
    assert_msg(unsafe { keel_env_get("KEEL_SANITIZE_MEM") } == "1", "sanitize")
    assert_msg(unsafe { keel_env_get("KEEL_SANITIZE_QUARANTINE") } == "1", "quarantine")
}
)KEEL");
    const auto packet = files.put("broken.kcp", "invalid crash packet");
    const auto bad_baseline = files.put("regression.json", R"({"logical_counters":{"chunk_acquires":1}})");
    const auto symbols_dir = fs::path(packet).parent_path().string();
    const fs::path build_dir = keel::codegen::LlvmBackend::executable_directory();
#if defined(_WIN32)
    constexpr auto suffix = ".exe";
#else
    constexpr auto suffix = "";
#endif
    for (const std::string name : {"keelc-bootstrap", "keelc"}) {
        const auto compiler = build_dir / (name + suffix);
        check(fs::exists(compiler), ("available Phase-0 CLI " + name).c_str());
        if (!fs::exists(compiler)) continue;
        try {
            const auto run = [&](const std::vector<std::string>& args) { return run_phase0_cli(compiler, args); };
            const auto executable = fs::path(bench).parent_path() / (name + "-symbols" + suffix);
            check(run({"build", bench, "-O3", "--release-symbols=line-tables", "-o", executable.string()}).status == 0 &&
                  fs::is_regular_file(executable), "build accepts line-tables at release optimization");
            check(run({"build", bench, "--release-symbols=full"}).status == 2, "build rejects unsupported symbol modes");
            check(run({"test", test, "--seed=18446744073709551616"}).status == 2, "test rejects overflowing seeds");
            check(run({"test", test, "--track-alloc="}).status == 2, "test rejects empty allocation categories");
            check(run({"test", test, "--sanitize=quarantine"}).status == 2, "test rejects unknown sanitizer combinations");
            const auto test_result = run({"test", test, "--sim", "--seed=18446744073709551615", "--shrink",
                                          "--track-alloc=cold_err", "--sanitize=mem,quarantine", "--json"});
            const auto test_report = keel::sema::JsonReader(test_result.output).read();
            check(test_result.status == 0 && test_report.at("schema_version").number<int>() == 1 &&
                  test_report.at("data").at("exit_code").number<int>() == 0 &&
                  test_report.at("data").at("output").text().find("[PASS] observability environment") != std::string::npos,
                  "test forwards all observability flags to the executable and returns JSON");
            check(run({"debug", "decode", packet, "--json"}).status == 2, "debug decode requires a symbols directory");
            const auto debug = run({"debug", "decode", packet, "--symbols", symbols_dir, "--json"});
            const auto crash_report = keel::sema::JsonReader(debug.output).read();
            check((debug.status == 0 || debug.status == 1) && crash_report.at("schema_version").number<int>() == 1 &&
                  crash_report.at("status").text() != "ok", "debug decode accepts its inputs and reports a JSON failure");
            check(run({"bench", bench, "--iterations=0", "--json"}).status == 2, "bench rejects zero measured iterations");
            check(run({"bench", bench, "--warmup=-1", "--json"}).status == 2, "bench rejects negative warmup");

            CliResult first, second;
            {
                std::atomic<uint64_t> load_cycles{0};
                std::jthread load([&](std::stop_token stop) {
                    while (!stop.stop_requested()) load_cycles.fetch_add(1, std::memory_order_relaxed);
                });
                std::barrier start(2);
                const auto benchmark = [&] {
                    start.arrive_and_wait();
                    return run({"bench", bench, "--iterations=3", "--warmup=1", "--pmu", "--json"});
                };
                auto concurrent = std::async(std::launch::async, benchmark);
                second = benchmark();
                first = concurrent.get();
                check(load_cycles.load(std::memory_order_relaxed) > 0, "bench runs under concurrent CPU load");
            }
            check(first.status == 0 && second.status == 0, "concurrent benchmark processes exit successfully");
            const auto report = keel::sema::JsonReader(first.output).read();
            const auto paired = keel::sema::JsonReader(second.output).read();
            check_bench_envelope(report);
            check_bench_envelope(paired);
            check(report.at("data").at("logical_counters").source == paired.at("data").at("logical_counters").source,
                  "all Tier-1 logical counters are byte-identical across concurrent benchmarks");

            const auto baseline = files.put(name + "-baseline.json", first.output);
            const auto saved = run({"bench", bench, "--iterations=1", "--warmup=0", "--baseline", baseline, "--json"});
            check(saved.status == 0 &&
                  keel::sema::JsonReader(saved.output).read().at("data").at("baseline_diff").at("status").text() == "passed",
                  "bench accepts a saved result with matching Tier-1 metrics");
            const auto regressed = run({"bench", bench, "-O0", "--iterations=1", "--warmup=0",
                                         "--baseline=" + bad_baseline, "--json"});
            const auto regression = keel::sema::JsonReader(regressed.output).read();
            check(regressed.status == 1 && regression.at("data").at("optimization").text() == "-O0" &&
                  regression.at("data").at("baseline_diff").at("status").text() == "regressed" &&
                  regression.at("data").at("baseline_diff").at("differences").at("chunk_acquires").at("regression").flag(),
                  "bench reports and fails a logical counter regression at the requested optimization");
        } catch (const std::exception& error) {
            check(false, (name + " Phase-0 CLI JSON: " + error.what()).c_str());
        }
    }

    const auto archive_path = build_dir / "libkeel_rt_micro_wasm32_pic.a";
    if (fs::exists(archive_path)) {
        std::ifstream archive(archive_path, std::ios::binary);
        const std::string bytes{std::istreambuf_iterator<char>(archive), {}};
        check(bytes.starts_with("!<arch>\n") && bytes.find("keel_perf_") == std::string::npos &&
              bytes.find("KEEL_BENCH_COUNTERS_OUT") == std::string::npos,
              "minimal WASM micro archive excludes the benchmark counters and exit hook");
    }
}

void test_formatter_cli_exit_codes() {
    TestSources files("fmt_cli");
    const std::string original = "fn sample()->i64{1}";
    const auto path = files.put("source.keel", original);
    const auto fmt = [](std::vector<std::string> arguments) {
        std::vector<char*> argv;
        for (auto& arg : arguments) argv.push_back(arg.data());
        return keel::driver::run_cli(static_cast<int>(argv.size()), argv.data());
    };
    const auto contents = [](const std::string& path) {
        std::ifstream input(path, std::ios::binary);
        return std::string(std::istreambuf_iterator<char>(input), {});
    };
    check(fmt({"keelc", "fmt", "--check", path}) == 1 && contents(path) == original,
          "fmt --check reports changes without writing");
    check(fmt({"keelc", "fmt", path}) == 0 && fmt({"keelc", "fmt", "--check", path}) == 0,
          "fmt writes canonical source and --check returns zero");
    const auto broken = files.put("broken.keel", "fn broken(");
    check(fmt({"keelc", "fmt", broken}) == 2 && contents(broken) == "fn broken(",
          "fmt reports syntax errors without writing");
    check(fmt({"keelc", "fmt", "--check", path + ".missing"}) == 2,
          "fmt reports a source I/O error");
}

std::string compile_and_run_keel(const std::string& path, const std::string& name, int& rc_out,
                                 std::optional<bool> logging = {}) {
    keel::DiagEngine diag;
    keel::driver::LoadedProgram prog;
    keel::driver::ModuleLoader loader(diag);
    (void)loader.load(path, prog);
    if (diag.has_errors() && !prog.sources.empty()) diag.emit_human(*prog.sources.front(), std::cerr);
    check(!diag.has_errors(), ("load+parse should succeed: " + name).c_str());
    if (diag.has_errors()) return {};

    keel::comptime::ComptimeEngine(prog.ast, diag).run_annotation_pipeline(prog.merged_file);
    keel::sema::Checker checker(prog.ast, diag);
    for (const auto& head : prog.imported_impls) checker.register_external_impl(head);
    auto sema_res = checker.check(prog.merged_file);
    if (diag.has_errors() && !prog.sources.empty()) diag.emit_human(*prog.sources.front(), std::cerr);
    check(!diag.has_errors(), ("sema should succeed: " + name).c_str());
    if (diag.has_errors()) return {};

    keel::ir::Lowerer lowerer(prog.ast, sema_res);
    auto ir_mod = lowerer.lower(prog.merged_file);

    keel::codegen::LlvmBackend backend;
    std::string llvm_ir, err;
    check(backend.emit_llvm_ir(ir_mod, llvm_ir, err), ("LLVM IR verification failed: " + name + " " + err).c_str());
    check(llvm_ir.find("define ") != std::string::npos, ("LLVM IR should contain functions: " + name).c_str());

    namespace fs = std::filesystem;
    const std::string obj = (fs::current_path() / (".keelc_test_" + name + ".o")).string();
#if defined(_WIN32)
    const std::string bin = (fs::current_path() / (".keelc_test_" + name + ".exe")).string();
#else
    const std::string bin = (fs::current_path() / (".keelc_test_" + name)).string();
#endif

    const bool ok_obj = backend.compile_object(ir_mod, obj, err);
    if (!ok_obj) std::cerr << "LLVM compile_object error: " << err << "\n";
    check(ok_obj, ("LLVM compile_object should succeed: " + name).c_str());

    const bool ok_link = ok_obj && keel::codegen::LlvmBackend::link_executable(obj, bin, err);
    if (!ok_link) std::cerr << "embedded lld error: " << err << "\n";
    check(ok_link, ("embedded lld link_executable should succeed: " + name).c_str());

    std::error_code ec;
    fs::remove(obj, ec);

    std::string stdout_text;
    if (ok_link) {
        std::string command = "\"" + bin + "\"";
        if (logging) {
#if defined(_WIN32)
            command = std::string(*logging ? "set \"KEEL_LOG=1\" && " : "set \"KEEL_LOG=0\" && ") + command;
#else
            command = std::string(*logging ? "KEEL_LOG=1 " : "KEEL_LOG=0 ") + command;
#endif
        }
        stdout_text = run_and_capture(command, rc_out);
        fs::remove(bin, ec);
    } else {
        rc_out = -1;
    }
    return stdout_text;
}

void test_sema_rejects_unhandled_result_and_immutable_assign() {
    const std::string path = std::string(KEELC_FIXTURE_DIR) + "/fail/unhandled_result.keel";
    keel::DiagEngine diag;
    keel::driver::LoadedProgram prog;
    keel::driver::ModuleLoader loader(diag);
    check(loader.load(path, prog), "unhandled_result.keel should load cleanly");

    keel::sema::Checker checker(prog.ast, diag);
    (void)checker.check(prog.merged_file);

    bool has_e0203 = false, has_e0711 = false;
    for (const auto& d : diag.diagnostics()) {
        if (d.code == "E0203") has_e0203 = true;
        if (d.code == "E0711") has_e0711 = true;
    }
    check(has_e0203, "expected E0203 (immutable assignment)");
    check(has_e0711, "expected E0711 (unhandled Result)");
}

void test_sema_rejects_move_pure_and_trait_bounds() {
    const std::string path = std::string(KEELC_FIXTURE_DIR) + "/fail/move_and_pure.keel";
    keel::DiagEngine diag;
    keel::driver::LoadedProgram prog;
    keel::driver::ModuleLoader loader(diag);
    check(loader.load(path, prog), "move_and_pure.keel should load cleanly");

    keel::sema::Checker checker(prog.ast, diag);
    (void)checker.check(prog.merged_file);

    bool has_e0208 = false, has_e0209 = false, has_e0210 = false;
    for (const auto& d : diag.diagnostics()) {
        if (d.code == "E0208") has_e0208 = true;
        if (d.code == "E0209") has_e0209 = true;
        if (d.code == "E0210") has_e0210 = true;
    }
    check(has_e0208, "expected E0208 (use of moved value)");
    check(has_e0209, "expected E0209 (@pure violation)");
    check(has_e0210, "expected E0210 (missing trait bound)");
}

void test_sema_enum_alias_match_exhaustiveness() {
    keel::SourceFile src("enum_alias_match.keel", R"(
enum Choice { A, B }
type Alias = Choice
fn choose(c: Choice) -> i64 {
    return match c { Alias.A => 1, Alias.B => 2 }
}
)");
    keel::DiagEngine diag;
    keel::Lexer lex(src, diag);
    auto tokens = lex.tokenize();
    keel::AstContext ast;
    keel::Parser parser(src, tokens, ast, diag);
    auto file = parser.parse_file();
    keel::sema::Checker checker(ast, diag);
    (void)checker.check(file);
    if (diag.has_errors()) diag.emit_human(src, std::cerr);
    check(!diag.has_errors(), "qualified enum alias patterns cover the underlying enum");
}

void test_stage0_ptr_intrinsics_require_unsafe() {
    const auto check_source = [](std::string_view code) {
        keel::SourceFile src("ptr_intrinsic.keel", std::string(code));
        keel::DiagEngine diag;
        keel::Lexer lex(src, diag);
        auto tokens = lex.tokenize();
        keel::AstContext ast;
        keel::Parser parser(src, tokens, ast, diag);
        auto file = parser.parse_file();
        keel::sema::Checker checker(ast, diag);
        (void)checker.check(file);
        return diag;
    };
    {
        const auto diag = check_source(R"(
fn load(address: i64) -> i64 {
    return ptr_load[i64](address, 0)
}
fn store(address: i64, value: i64) {
    ptr_store[i64](address, 0, value)
}
)");
        const auto errors = std::ranges::count_if(diag.diagnostics(), [](const auto& diagnostic) {
            return diagnostic.severity == keel::Severity::Error && diagnostic.code == "E0223";
        });
        check(errors == 2, "Stage-0 ptr_load/ptr_store outside unsafe must report E0223");
    }
    {
        const auto diag = check_source(R"(
fn load(address: i64) -> i64 {
    return unsafe { ptr_load[i64](address, 0) }
}
)");
        check(!diag.has_errors(), "Stage-0 ptr_load inside unsafe should type check");
    }
}

void test_hello_world_llvm() {
    int rc = -1;
    const std::string out = compile_and_run_keel(std::string(KEELC_EXAMPLE_DIR) + "/hello.keel", "hello", rc);
    check(rc == 0, "hello.keel should exit 0");
    check(out.find("Hello, World!") != std::string::npos, "hello.keel should output Hello, World!");
}

void test_order_demo_llvm() {
    int rc = -1;
    const std::string path = std::string(KEELC_EXAMPLE_DIR) + "/order_demo.keel";
    const std::string out = compile_and_run_keel(path, "order_demo", rc);
    check(rc == 0, "order_demo.keel should exit 0");
    check(out.find("VIP total: 130") != std::string::npos, "expected VIP total: 130");
    const auto p1 = out.find("[defer] 1. flush audit log");
    const auto p2 = out.find("[defer] 2. release request arena");
    check(p1 != std::string::npos && p2 != std::string::npos && p1 < p2, "defer must execute LIFO");
}

void test_full_features_demo_llvm() {
    int rc = -1;
    const auto path = std::string(KEELC_EXAMPLE_DIR) + "/full_features_demo.keel";
    const std::string out = compile_and_run_keel(path, "full_features", rc);
    check(rc == 0, "full_features_demo.keel should exit 0");
    check(out.find("order total with context: 112") != std::string::npos, "expected context total 112");
    check(out.find("matched OrderErr.NotFound payload: 404") != std::string::npos, "expected match payload 404");
}

void test_multifile_arena_app_llvm() {
    int rc = -1;
    const std::string path = std::string(KEELC_EXAMPLE_DIR) + "/multifile_app/main.keel";
    const std::string out = compile_and_run_keel(path, "multifile_app", rc);
    check(rc == 0, "multifile_app should exit 0");
    check(out.find("tenant: acme") != std::string::npos, "expected tenant: acme from if let context.get");
    check(out.find("heap order + tenant: 227") != std::string::npos, "expected heap order + tenant: 227");
    check(out.find("=== Multi-File Demo Passed ===") != std::string::npos, "expected Multi-File Demo Passed");
}

}  // namespace

void test_issue22_build_options_and_links_native() {
    keel::build::BuildOptions opts;
    opts.declare_bool("io_uring", "Use Linux io_uring backend", false);
    opts.declare_i64("max_conns", "Max connections per core", 65536);

    std::string err;
    check(opts.apply_flag("io_uring", "true", err), "valid bool flag should apply");
    check(!opts.apply_flag("max_conns", "not_a_number", err), "invalid i64 flag must fail");
    check(opts.render_help().find("-Dio_uring=<bool>") != std::string::npos, "help menu should list options");

    std::string cfg_src = keel::Formatter::insert_return_arrows(
        keel::SourceFile("build_cfg.keel", opts.emit_build_cfg_keel()));
    check(cfg_src.find("pub fn io_uring() -> bool { return true }") != std::string::npos,
          "emitted build_cfg.keel should contain typed getter");

    // Verify emitted build_cfg.keel parses & type-checks cleanly through keelc!
    keel::SourceFile sf("build_cfg.keel", cfg_src);
    keel::DiagEngine diag;
    keel::Lexer lex(sf, diag);
    auto toks = lex.tokenize();
    keel::AstContext ast;
    keel::Parser parser(sf, toks, ast, diag);
    auto file = parser.parse_file();
    keel::sema::Checker checker(ast, diag);
    (void)checker.check(file);
    check(!diag.has_errors(), "emitted build_cfg.keel must parse and pass sema cleanly");

    // Verify TargetTriple parsing
    keel::build::TargetTriple tt;
    check(keel::build::TargetTriple::parse("aarch64-linux-musl", tt) &&
              tt.arch == "aarch64" && tt.os == "linux" && tt.abi == "musl",
          "TargetTriple should parse aarch64-linux-musl");
    check(keel::build::TargetTriple::parse("wasm32-unknown-wasip2", tt) &&
          tt.arch == "wasm32" && tt.os == "wasip2",
          "TargetTriple should parse wasm32-unknown-wasip2");


    // Verify links_native global uniqueness guard
    keel::build::Manifest m1; m1.name = "pkg_a"; m1.links_native = "z";
    keel::build::Manifest m2; m2.name = "pkg_b"; m2.links_native = "z";
    check(!keel::build::validate_links_native_unique({m1, m2}, err) &&
              err.find("duplicate links_native") != std::string::npos,
          "duplicate links_native across packages must be rejected");
}

void test_issue21_step_dag_and_lazypath() {
    keel::build::StepDag dag;
    auto gen = dag.add_step({0, "proto-gen", keel::build::StepKind::Run, false, "", {}, {}});
    auto lp = dag.make_generated_output(gen, "order.pb.keel");
    auto srv = dag.add_step({0, "order-gw", keel::build::StepKind::CompileExe, false, "", {}, {}});
    dag.consume_lazy_path(srv, lp);
    auto inst = dag.add_step({0, "install", keel::build::StepKind::Install, false, "bin/order-gw", {}, {}});
    dag.depend_on(inst, srv);
    // Unmounted step must be pruned out!
    (void)dag.add_step({0, "unused-tool", keel::build::StepKind::CompileExe, false, "", {}, {}});

    std::string err;
    check(dag.validate(err), "valid StepDag should pass validation");
    auto order = dag.prune_and_schedule(inst);
    check(order.size() == 3 && order[0] == gen && order[1] == srv && order[2] == inst,
          "reverse-reachable pruning must exclude unused-tool and preserve topological order");

    // Verify source-readonly guard: Install depending on UpdateSourceFiles must fail
    keel::build::StepDag bad_dag;
    auto upd = bad_dag.add_step({0, "gen-src", keel::build::StepKind::UpdateSourceFiles, true, "", {}, {}});
    auto ins2 = bad_dag.add_step({0, "install", keel::build::StepKind::Install, false, "bin/x", {}, {}});
    bad_dag.depend_on(ins2, upd);
    check(!bad_dag.validate(err) && err.find("UpdateSourceFiles") != std::string::npos,
          "Install depending on UpdateSourceFiles must be rejected");

    // Verify cycle detection
    keel::build::StepDag cyc;
    auto a = cyc.add_step({0, "a", keel::build::StepKind::Run, false, "", {}, {}});
    auto b = cyc.add_step({0, "b", keel::build::StepKind::Run, false, "", {}, {}});
    cyc.depend_on(a, b);
    cyc.depend_on(b, a);
    check(!cyc.validate(err) && err.find("cycle") != std::string::npos,
          "StepDag cycle must be rejected");
}

void test_issue9_dual_track_and_type_metadata() {
    const auto path = std::string(KEELC_EXAMPLE_DIR) + "/full_features_demo.keel";
    keel::DiagEngine diag;
    keel::driver::LoadedProgram prog;
    keel::driver::ModuleLoader loader(diag);
    const bool loaded = loader.load(path, prog);
    check(loaded, "load full_features_demo for dual-track");
    if (!loaded) return;
    keel::sema::Checker checker(prog.ast, diag);
    auto sema = checker.check(prog.merged_file);
    if (diag.has_errors()) {
        diag.emit_human(*prog.sources.front(), std::cerr);
        check(false, "dual-track fixture must pass semantic checks");
        return;
    }
    keel::ir::Lowerer lowerer(prog.ast, sema);
    auto ir_mod = lowerer.lower(prog.merged_file);

    keel::codegen::LlvmBackend backend;
    std::string dbg_ir, rel_ir, err;
    check(backend.emit_llvm_ir(ir_mod, dbg_ir, err, {false}), "Debug LLVM IR should emit");
    check(backend.emit_llvm_ir(ir_mod, rel_ir, err, {true}), "Release O2 LLVM IR should emit");
    check(dbg_ir.find("keel_type_meta_Counter") != std::string::npos, "TypeMetadata global should be emitted");

    namespace fs = std::filesystem;
    const std::string obj = (fs::current_path() / ".keelc_test_rel.o").string();
    const std::string bin = (fs::current_path() / ".keelc_test_rel").string();
    check(backend.compile_object(ir_mod, obj, err, {true}), "Release O2 compile_object should succeed");
    check(keel::codegen::LlvmBackend::link_executable(obj, bin, err), "Release O2 link should succeed");
    std::error_code ec;
    fs::remove(obj, ec);
    int rc = -1;
    std::string out = run_and_capture("\"" + bin + "\"", rc);
    fs::remove(bin, ec);
    check(rc == 0 && out.find("=== All LLVM 23 Features Passed ===") != std::string::npos,
          "Release O2 native binary must match Debug behavior");
}

void test_tir_last_use_storage_reuse() {
    constexpr auto code = R"(
struct Data { n: i64, keep: i64 }
fn take(d: Data) -> i64 { return d.n + d.keep }
fn main() -> i64 {
    let source = Data { n: 10, keep: 2 }
    assert_eq(source.n, 10)
    let transfer = source
    assert_eq(take(Data { n: 40, ..transfer }), 42)
    let retained = Data { n: 10, keep: 2 }
    let copy = retained
    assert_eq(take(Data { n: 40, ..copy }), 42)
    assert_eq(retained.n, 10)
    for i in 0..2 { assert_eq(take(Data { n: i, ..retained }), i + 2) }
    assert_eq(retained.n, 10)
    let captured = Data { n: 1, keep: 2 }
    defer { assert_eq(captured.n, 1) }
    assert_eq(take(Data { n: 40, ..captured }), 42)
    return 0
}
)";
    const keel::SourceFile source("last_use.keel", code);
    keel::DiagEngine diag;
    keel::AstContext ast;
    const auto tokens = keel::Lexer(source, diag).tokenize();
    const auto file = keel::Parser(source, tokens, ast, diag).parse_file();
    const auto sema = keel::sema::Checker(ast, diag).check(file);
    check(!diag.has_errors(), "last-use fixture type checks");
    if (diag.has_errors()) return;
    const auto module = keel::ir::Lowerer(ast, sema).lower(file);
    const auto analysis = keel::ir::TirAnalyzer(diag).analyze(module);
    check(analysis.last_use_vars.contains("main::source") && analysis.last_use_vars.contains("main::transfer"),
          "TIR identifies final uses after earlier reads");
    check(!analysis.last_use_vars.contains("main::captured"), "a pending defer keeps its captured storage live");
    keel::codegen::LlvmBackend backend;
    std::string llvm_ir, error;
    check(backend.emit_llvm_ir(module, llvm_ir, error), error.c_str());
    check(llvm_ir.find("%transfer = alloca") == std::string::npos &&
          llvm_ir.find("%copy = alloca") != std::string::npos &&
          llvm_ir.find("ptr %source, i32 0, i32 0") != std::string::npos,
          "O0 reuses storage for a final-use transfer and spread while retaining a necessary copy");
    const TestSources sources("last_use");
    int rc = -1;
    (void)compile_and_run_keel(sources.put("last_use.keel", code), "last_use", rc);
    check(rc == 0, "last-use storage reuse preserves values observed by copies, loops, and defers");
}

void test_issue8_tir_mgr_graph_and_policy() {
    const TestSources sources("manager_graph");
    const auto path = sources.put("policy.keel", R"(
@mgr_policy(lifetime: Global > ConnPool > Request)
package policy
import std.mem
struct Item { x: i64 }
struct Cache { slot: Option[ref mut Item] }
fn identity(item: ref mut Item) -> ref mut Item { return item }
fn copy_from(target: ArenaMgr, item: ref Item) -> ref mut Item {
    return new(target) Item { x: item.x }
}
fn cross_mgr() {
    let mut global_cache = Cache { slot: None }
    let req = ArenaMgr.create(1024)
    defer req.destroy()
    let mgr_alias = req
    let tmp: ref mut Item = new(mgr_alias) Item { x: 7 }
    let alias = identity(tmp)
    global_cache.slot = Some(alias)
}
fn allowed_copy(global: ArenaMgr) {
    let mut cache = Cache { slot: None }
    let req = ArenaMgr.create(1024)
    defer req.destroy()
    let tmp = new(req) Item { x: 7 }
    cache.slot = Some(copy_from(global, tmp))
}
)");
    keel::DiagEngine diag;
    keel::driver::LoadedProgram program;
    keel::driver::ModuleLoader loader(diag);
    check(loader.load(path, program), "manager graph fixture parses");
    keel::sema::Checker checker(program.ast, diag);
    auto sema = checker.check(program.merged_file);
    check(!diag.has_errors(), "manager graph fixture passes semantic checks");
    if (diag.has_errors()) {
        for (const auto& issue : diag.diagnostics()) std::cerr << issue.code << ' ' << issue.message << '\n';
        return;
    }
    keel::ir::Lowerer lowerer(program.ast, sema);
    auto ir_mod = lowerer.lower(program.merged_file);

    keel::ir::TirAnalyzer analyzer(diag);
    auto res = analyzer.analyze(ir_mod);

    check(!res.mgr_graph.edges.empty(), "mgr-graph should record Global -> Request hold edge");
    check(res.mgr_graph.to_mermaid().find("cross_mgr.slot| Request") != std::string::npos,
          "mgr-graph Mermaid export should include cross-manager edge");
    check(res.mgr_graph.to_json().find("\"may-hold\"") != std::string::npos,
          "mgr-graph JSON export should include may-hold edge");

    size_t violations = 0;
    for (const auto& d : diag.diagnostics()) {
        if (d.code != "E0241") continue;
        ++violations;
        check(d.message.find("new(req) -> tmp -> item -> ") != std::string::npos &&
              d.message.find("identity() -> alias -> global_cache.slot") != std::string::npos &&
              d.hint.find("copy the value explicitly") != std::string::npos,
              "policy diagnostic includes the allocation, alias chain, destination and copy guidance");
    }
    check(violations == 1, "Global holding Request through a call is rejected and a fresh copy is accepted");
}

void test_issue7_comptime_and_annotations() {
    const std::string code =
        "@cfg(target_os: \"windows\")\n"
        "fn win_only() -> void {}\n"
        "@preview(\"simd_v1\")\n"
        "fn prev_fn() -> void {}\n"
        "@unknown_magic\n"
        "fn bad_anno() -> void {}\n"
        "struct UserRow { id: i64, name: String }\n"
        "comptime fn sum_to(n: i64) -> i64 {\n"
        "    let mut acc = 0\n"
        "    let mut i = 1\n"
        "    while i <= n { acc += i; i += 1 }\n"
        "    return acc\n"
        "}\n"
        "comptime fn div_zero() -> i64 { return 10 / 0 }\n"
        "comptime fn inf_loop() -> i64 { while true {} return 0 }\n";
    keel::SourceFile src("issue7.keel", code);
    keel::DiagEngine diag;
    keel::Lexer lex(src, diag);
    auto toks = lex.tokenize();
    keel::AstContext ast;
    keel::Parser parser(src, toks, ast, diag);
    auto file = parser.parse_file();

    keel::comptime::ComptimeConfig cfg;
    cfg.target_os = "linux";
    cfg.max_steps = 200;
    keel::comptime::ComptimeEngine ct(ast, diag, cfg);
    ct.run_annotation_pipeline(file);

    bool e230 = false, e231 = false;
    for (const auto& d : diag.diagnostics()) {
        if (d.code == "E0809") e230 = true;
        if (d.code == "E0800") e231 = true;
    }
    check(e230, "expected E0809 for unenabled @preview feature");
    check(e231, "expected E0800 for unknown annotation");

    check(file.decls.size() == 6, "@cfg prunes inactive declarations before registration");

    for (const auto& [source, expected] : std::vector<std::pair<std::string, std::string>>{
             {"@inline struct S {}", "E0801"},
             {"@view fn f() {}", "E0801"},
             {"@cold @hot fn f() {}", "E0802"},
             {"@annotation(targets: [.fn]) struct Tag { count: i64 } @Tag(count: false) fn f() {}", "E0803"},
             {"@annotation(targets: [.fn]) @unique struct Tag {}", "E0804"},
             {"@allow(must_use, reason: \" \") fn f() {}", "E0805"},
             {"@forbid(must_use) fn f() { @allow(must_use, reason: \"why\") return }", "E0806"},
             {"@deny(E0711) fn f() {}", "E0807"},
             {"@forbid(unknown) fn f() {}", "E0808"},
             {"@repr(.u8) struct S {}", "E0815"},
             {"@align(3) struct S {}", "E0816"},
             {"@export(abi: .cpp) fn f() {}", "E0817"},
             {"@derive(Unregistered) struct S {}", "E0827"},
         }) {
        keel::SourceFile fixture("annotation.keel", source);
        keel::DiagEngine issues;
        keel::AstContext context;
        auto tokens = keel::Lexer(fixture, issues).tokenize();
        auto module = keel::Parser(fixture, tokens, context, issues).parse_file();
        keel::comptime::ComptimeEngine(context, issues, cfg).run_annotation_pipeline(module);
        check(std::ranges::any_of(issues.diagnostics(), [&](const auto& d) { return d.code == expected; }),
              ("expected " + expected + " for " + source).c_str());
    }

    for (const auto& [source, expected] : std::vector<std::pair<std::string, std::string>>{
             {"const A = comptime B; const B = comptime A;", "E0810"},
             {"fn f() { let value = comptime println(1) }", "E0811"},
             {"comptime fn parse(s: String) -> Result[i64, String] { return Err(s) } "
              "const BAD = comptime parse(\"invalid input\");", "E0814"},
             {"fn f() { let bad = comptime 1 / 0 }", "E0813"},
             {"const OVERFLOW = comptime (-9223372036854775808 / -1);", "E0813"},
         }) {
        keel::SourceFile fixture("comptime.keel", source);
        keel::DiagEngine issues;
        keel::AstContext context;
        auto tokens = keel::Lexer(fixture, issues).tokenize();
        auto module = keel::Parser(fixture, tokens, context, issues).parse_file();
        keel::comptime::ComptimeEngine(context, issues).run_annotation_pipeline(module);
        const auto diagnostic = std::ranges::find(issues.diagnostics(), expected, &keel::Diagnostic::code);
        check(diagnostic != issues.diagnostics().end(), ("expected " + expected + " for " + source).c_str());
        if (expected == "E0814" && diagnostic != issues.diagnostics().end())
            check(diagnostic->message.find("invalid input") != std::string::npos, "Err detail is in diagnostic");
    }

    auto fields = ct.meta_fields(file, "UserRow");
    check(fields.size() == 2 && fields[0] == "id" && fields[1] == "name", "meta.fields reflection should return field names");

    auto res = ct.eval_fn(file, "sum_to", {int64_t(10)});
    check(std::holds_alternative<int64_t>(res) && std::get<int64_t>(res) == 55, "comptime sum_to(10) should be 55");

    (void)ct.eval_fn(file, "div_zero");
    (void)ct.eval_fn(file, "inf_loop");
    bool e232 = false, e234 = false;
    for (const auto& d : diag.diagnostics()) {
        if (d.code == "E0813") e232 = true;
        if (d.code == "E0812") e234 = true;
    }
    check(e232, "expected E0813 on comptime div by zero");
    check(e234, "expected E0812 on comptime infinite loop step budget");
}

void test_annotation_codegen() {
    const keel::SourceFile source("attributes.keel", R"(
@repr(.packed)
struct Packed { byte: u8, number: i64 }
@align(32)
struct Aligned { number: i64 }
@repr(.u8)
enum Tiny { First, Second }
@repr(.c)
struct CPoint { x: i64, y: i64 }
@repr(.c)
struct CFloat { x: f64, y: f64 }
@export(symbol: "point_roundtrip")
fn point(p: CPoint) -> CPoint { return p }
@export(symbol: "float_roundtrip")
fn float_point(p: CFloat) -> CFloat { return p }
@export("positional_export")
fn positional(value: i64) -> i64 { return value }
@export(name: "named_export")
fn named(value: i64) -> i64 { return value }
@export(abi: "c", symbol: "string_abi_export")
fn string_abi(value: i64) -> i64 { return value }
@inline
fn hint() {}
@inline(.never)
@cold
fn slow(flag: bool) -> i64 {
    if @unlikely(flag) { return 1 }
    return 2
}
@inline(.always)
@hot
@export(abi: .c, symbol: "fast_flag")
fn fast(flag: bool) -> i64 { @must_tail return slow(flag) }
fn main() -> i64 {
    let t = Tiny.First
    if t == Tiny.Second { return 1 }
    let p = Packed { byte: 0, number: 7 }
    let a = Aligned { number: p.number }
    assert_eq(a.number, 7)
    return 0
}
)");
    keel::DiagEngine diag;
    keel::AstContext ast;
    auto tokens = keel::Lexer(source, diag).tokenize();
    auto file = keel::Parser(source, tokens, ast, diag).parse_file();
    keel::comptime::ComptimeEngine(ast, diag).run_annotation_pipeline(file);
    auto sema = keel::sema::Checker(ast, diag).check(file);
    if (diag.has_errors()) diag.emit_human(source, std::cerr);
    check(!diag.has_errors(), "annotation codegen fixture checks");
    if (diag.has_errors()) return;
    auto module = keel::ir::Lowerer(ast, sema).lower(file);
    std::string llvm_ir, error;
    check(keel::codegen::LlvmBackend().emit_llvm_ir(module, llvm_ir, error), error.c_str());
    for (auto directive : {"inlinehint", "alwaysinline", "noinline", "cold", "hot", "@fast_flag",
                           "musttail call", "branch_weights", "align 32", "type <{ i8, i64 }>",
                           "@point_roundtrip", "@float_roundtrip",
                           "@positional_export", "@named_export", "@string_abi_export",
                           "%enum.Tiny = type { i8, [0 x i8] }"}) {
        check(llvm_ir.find(directive) != std::string::npos, directive);
    }

    for (const auto& [program, expected] : std::vector<std::pair<std::string, std::string>>{
             {"@repr(.transparent) struct Pair { a: i64, b: i64 }", "E0815"},
             {"@export fn f(x: Option[i64]) {}", "E0817"},
             {R"(@export(symbol: "same") fn f() {} @export(symbol: "same") fn g() {})", "E0818"},
             {R"(@export(name: "a", symbol: "b") fn f() {})", "E0817"},
             {R"(@export("") fn f() {})", "E0817"},
             {R"(@export("not-valid") fn f() {})", "E0817"},
             {R"(@export("dup") fn f() {} @export("dup") fn g() {})", "E0818"},
             {"fn f() -> i64 { @must_tail return 1 }", "E0819"},
             {"fn f() -> i64 { return 1 } fn g() -> i64 { defer f(); @must_tail return f() }", "E0819"},
         }) {
        const keel::SourceFile fixture("invalid_attributes.keel", program);
        keel::DiagEngine errors;
        keel::AstContext context;
        auto lexed = keel::Lexer(fixture, errors).tokenize();
        auto parsed = keel::Parser(fixture, lexed, context, errors).parse_file();
        keel::comptime::ComptimeEngine(context, errors).run_annotation_pipeline(parsed);
        (void)keel::sema::Checker(context, errors).check(parsed);
        check(std::ranges::any_of(errors.diagnostics(), [&](const auto& d) { return d.code == expected; }),
              expected.c_str());
    }
}

void test_tail_call_after_expression_cleanup() {
    const TestSources files("tail_call_cleanup");
    const auto path = files.put("tail.keel", R"(
fn finish(n: i64) -> i64 { println("tail"); return n }
fn relay(n: i64) -> i64 {
    let value = if @likely(n == 0) { defer println("cleanup"); n + 1 } else { n }
    @must_tail return finish(value)
}
fn main() -> i64 {
    assert_eq(relay(0), 1)
    assert_eq(relay(2), 2)
    return 0
}
)");
    int rc = -1;
    const auto output = compile_and_run_keel(path, "tail_call_cleanup", rc);
    check(rc == 0 && output == "cleanup\ntail\ntail\n", "musttail follows completed expression-local defers");
}

void test_explicit_aggregate_layout() {
    const TestSources files("explicit_layout");
    const auto path = files.put("layout.keel", R"(
@align(32)
@repr(.packed)
struct Packed { left: u8, right: i64 }
struct Envelope { flag: u8, body: Packed }
struct Fields { first: u8, @align(16) second: u8, third: u8 }
@repr(.transparent)
struct Wrap { marker: void, value: i64 }
fn main() -> i64 {
    assert_eq(sizeof[Packed](), 32)
    assert_eq(sizeof[Envelope](), 64)
    assert_eq(sizeof[Fields](), 32)
    assert_eq(sizeof[Wrap](), 8)
    let x = Packed { left: 4, right: 123 }
    let y = new Packed { ..x }
    assert_eq(y.right, 123)
    let Fields { first, second, third } = Fields { first: 1, second: 2, third: 3 }
    assert_eq((first as i64) + (second as i64) + (third as i64), 6)
    return 0
}
)");
    int rc = -1;
    (void)compile_and_run_keel(path, "explicit_layout", rc);
    check(rc == 0, "packed alignment, field offsets and transparent layout affect native storage");
}

void test_stage0_template_execution() {
    const TestSources sources("stage0_templates");
    const auto path = sources.put("templates.keel", R"keel(
fn once(x: i64, counter: []mut i64) -> i64 {
    counter[0] += 1
    print_i64(x)
    return x
}
fn main() -> i64 {
    let counter: []mut i64 = [0]
    let values = f"{{{once(1, counter)}{once(2, counter):X}}} {1.25:.1f} {-0.0} {"a\"b":?} {'界'}"
    println(values)
    println(f"{0.0 / 0.0} {1.0 / 0.0}")
    assert_eq(counter[0], 2)
    let input = "a'; b"
    let query = sql"SELECT x FROM t WHERE name = {input} AND id = {42}"
    println(query.sql)
    assert_eq(query.params.len, 2)
    match query.params[0] {
        SqlParam.Text(value) => { println(value) },
        _ => { return 1 },
    };
    let cmdline = cmd"git -C {input} status"
    println(cmdline.program)
    assert_eq(cmdline.argv.len, 3)
    println(cmdline.argv[1])
    log"event={once(9, counter)} {once(8, counter)}"
    println(f"calls={counter[0]}")
    return 0
}
)keel");
    int rc = -1;
    const auto output = compile_and_run_keel(path, "stage0_templates", rc, false);
    check(rc == 0, "tagged template program exits successfully");
    check(output.find("{12} 1.2 -0.0 \"a\\\"b\" 界") != std::string::npos,
          "format specifiers, debug quotes, and escaped braces");
    check(output.find("SELECT x FROM t WHERE name = $1 AND id = $2") != std::string::npos, "SQL uses placeholders");
    check(output.find("a'; b\ngit\na'; b") != std::string::npos, "SQL parameter and command argv keep literal data");
    check(output.find("nan inf") != std::string::npos, "floating-point templates preserve NaN and infinity");
    check(output.ends_with("calls=2\n") && output.find("event=") == std::string::npos,
        "disabled log evaluates zero holes");
    const auto enabled = compile_and_run_keel(path, "stage0_templates_enabled", rc, true);
    check(rc == 0 && enabled.ends_with("9\n8\nevent=9 8\ncalls=4\n"),
        "enabled log evaluates every hole once and in order");

    for (const auto& [program, expected] : std::vector<std::pair<std::string, std::string>>{
             {R"(struct Value {} fn f(v: Value) { let s = f"{v}" })", "E0833"},
             {R"(@no_alloc fn f() { let s = f"text" })", "E0834"},
             {R"(fn f() { let x = sql"SELECT 1 -- {42}" })", "E0835"},
             {R"(fn f() { let x = sql" " })", "E0835"},
             {R"(fn f() { let x = cmd"{42}" })", "E0836"},
         }) {
        const keel::SourceFile fixture("invalid_template.keel", program);
        keel::DiagEngine errors;
        keel::AstContext context;
        auto lexed = keel::Lexer(fixture, errors).tokenize();
        auto parsed = keel::Parser(fixture, lexed, context, errors).parse_file();
        (void)keel::sema::Checker(context, errors).check(parsed);
        check(std::ranges::any_of(errors.diagnostics(), [&](const auto& d) { return d.code == expected; }),
              expected.c_str());
    }
}

void test_structural_patterns() {
    const TestSources sources("structural_patterns");
    const auto path = sources.put("patterns.keel", R"(
struct Point { x: i64, y: i64 }
enum Shape { Left(i64), Right(i64) }
@unique
struct Ticket { value: i64 }
impl Ticket { fn destroy(self) {} }
struct Holder { ticket: Ticket }
@no_suspend
fn no() -> bool { return false }
fn packet(data: []u8) -> i64 {
    return match data {
        [magic: 4, ver, len: 2, ..rest] =>
            (magic[0] as i64) + (ver as i64) + (len[1] as i64) + rest.len,
        [] => 0,
        [head, .., last] => (head as i64) + (last as i64),
        [_] => 1,
    }
}
fn main() -> i64 {
    let p = Point { x: 5, y: 6 }
    let Point { x: a, y } = p
    assert_eq(a + y, 11)
    let value = match Shape.Right(7) {
        Shape.Left(n) | Shape.Right(n) => n,
    };
    assert_eq(value, 7)
    let candidate = Holder { ticket: Ticket { value: 43 } }
    let guarded = match candidate {
        Holder { ticket: move first } if no() => { first.destroy(); 0 },
        Holder { ticket: move next } => { let n = next.value; next.destroy(); n },
    };
    assert_eq(guarded, 43)
    let data: []u8 = [1, 2, 3, 4, 5, 6, 7, 8]
    assert_eq(packet(data), 14)
    if let [first, .., last] = "AZ" {
        assert_eq((first as i64) + (last as i64), 155)
    } else { return 1 }
    let suffix = match "abcdef" {
        [left: 2, ..middle, end: 2] => left + middle + end,
        _ => "missing",
    };
    println(suffix)
    return 0
}
)");
    int rc = -1;
    const auto output = compile_and_run_keel(path, "structural_patterns", rc);
    check(rc == 0 && output == "abcdef\n", "struct, byte/slice, OR and deferred move patterns execute");

    for (const auto& [program, expected] : std::vector<std::pair<std::string, std::string>>{
             {"enum E { A(i64), B(i64) } fn f(x: E) { match x { .A(a) | .B(b) => {}, _ => {} } }", "E0840"},
             {"enum E { A(i64), B(bool) } fn f(x: E) { match x { .A(a) | .B(a) => {} } }", "E0840"},
             {"enum E { A(i64), B(i64) } fn f(x: E) { match x { .A(move a) | .B(a) => {} } }", "E0840"},
             {"struct S { n: i64 } fn f(x: S) { match x { S { unknown, .. } => {} } }", "E0841"},
             {"struct S { n: i64, b: i64 } fn f(x: S) { match x { S { n } => {} } }", "E0841"},
             {"fn f(x: String) { match x { [..a, ..b] => {}, _ => {} } }", "E0842"},
             {"fn f(x: String) { match x { [head: 0, ..] => {}, _ => {} } }", "E0843"},
             {"fn f(x: []i64) { match x { [head: 2, ..] => {}, _ => {} } }", "E0843"},
             {"fn f(x: bool) { match x { 0 => {}, _ => {} } }", "E0844"},
             {"fn f(x: bool) { match x { b if move b => {}, _ => {} } }", "E0845"},
             {"fn f(x: bool) { match x { mut b if { b = false; b } => {}, _ => {} } }", "E0845"},
             {"fn slow() -> bool { return true } fn f(x: bool) { match x { _ if slow() => {}, _ => {} } }", "E0845"},
             {"fn f(x: bool) { match x { true => {}, false if true => {} } }", "E0846"},
             {"fn f(x: String) { match x { [_, ..] => {} } }", "E0846"},
             {"fn f(x: bool) { match x { _ => {}, true if true => {} } }", "E0847"},
             {"fn f(x: bool) { match x { false | true => {}, _ => {} } }", "E0847"},
             {"enum A { First } enum B { Second } "
              "fn f(x: A | B) { match x { A.First => {}, B.Second => {}, _ => {} } }", "E0847"},
         }) {
        const keel::SourceFile fixture("invalid_pattern.keel", program);
        keel::DiagEngine errors;
        keel::AstContext ast;
        auto tokens = keel::Lexer(fixture, errors).tokenize();
        auto file = keel::Parser(fixture, tokens, ast, errors).parse_file();
        if (!errors.has_errors()) (void)keel::sema::Checker(ast, errors).check(file);
        const auto diagnostic = std::ranges::find(errors.diagnostics(), expected, &keel::Diagnostic::code);
        check(diagnostic != errors.diagnostics().end(), expected.c_str());
        if (expected == "E0846" && diagnostic != errors.diagnostics().end()) {
            const auto witness = program.find("String") != std::string::npos ? "[]" : "false";
            check(diagnostic->message.find(std::string("missing witness: ") + witness) != std::string::npos,
                "pattern exhaustiveness emits a concrete witness");
        }
    }
}

void test_annotation_recipes() {
    const TestSources sources("annotation_recipes");
    const auto path = sources.put("generated.keel", R"(
@annotation(targets: [.fn], repeatable: true)
struct Audited { count: i64 = 1, description: String }
@Audited(description: "recipe fixture")
@Audited(1 + 1, "second")
fn audited() {}
@derive(Eq, Debug)
@invariant(self.minimum < 0)
struct Config {
    @validate(min: 2, max: 10)
    minimum: i64,
    @validate(non_empty, min_len: 3)
    label: String,
}
enum Fault {
    @error("invalid value {0:X}")
    Invalid(i64),
    @error("path {path:?}")
    Missing { path: String },
    Other,
}
fn main() -> i64 {
    let invalid = Config { minimum: 1, label: "" }
    match invalid.validate() {
        Ok => { return 1 },
        Err(message) => { print_str(message) },
    };
    let other = Config { minimum: 1, label: "" }
    if !invalid.eq(other) { return 2 }
    println(invalid.debug())
    println(Fault.Invalid(42).error_message())
    println(Fault.Other.error_message())
    return 0
}
)");
    int rc = -1;
    const auto output = compile_and_run_keel(path, "annotation_recipes", rc);
    check(rc == 0, "generated annotation methods execute");
    check(output.starts_with("minimum violates min\nlabel violates non_empty\nlabel violates min_len\nstruct invariant failed\n"),
          "validation aggregates every failure in declaration order");
    check(output.find("invalid value 2A\nFault.Other\n") != std::string::npos, "generated enum messages dispatch exhaustively");

    for (const auto& [program, expected] : std::vector<std::pair<std::string, std::string>>{
             {"struct S { @validate(non_empty) x: i64 }", "E0820"},
             {"struct S { @validate(min_len: 8, max_len: 2) x: String }", "E0820"},
             {"@invariant(self.x) struct S { x: i64 }", "E0821"},
             {R"(enum E { @error("bad {0:X}") A(String) })", "E0822"},
             {R"(enum E { @error("missing {name}") A(i64) })", "E0822"},
             {"@cli struct C {}", "E0800"},
             {"@config struct C {}", "E0800"},
             {"struct C { @arg field: i64 }", "E0800"},
             {"@derive(Cli) struct C {}", "E0827"},
             {"@derive(copy_from) struct S {}", "E0827"},
             {"@derive(Debug) struct S { next: ref S }", "E0826"},
             {"@derive(Unsupported) struct S {}", "E0827"},
         }) {
        const keel::SourceFile fixture("invalid_recipe.keel", program);
        keel::DiagEngine errors;
        keel::AstContext context;
        auto tokens = keel::Lexer(fixture, errors).tokenize();
        auto file = keel::Parser(fixture, tokens, context, errors).parse_file();
        keel::comptime::ComptimeEngine(context, errors).run_annotation_pipeline(file);
        if (!errors.has_errors()) (void)keel::sema::Checker(context, errors).check(file);
        check(std::ranges::any_of(errors.diagnostics(), [&](const auto& d) { return d.code == expected; }),
              (expected + " " + program).c_str());
    }
}

void test_annotation_governance() {
    const keel::SourceFile source("policy.keel", R"(
@deny(must_use)
package policy
@deprecated(since: "1.0", note: "use the new API", replace_with: "next")
fn old() {}
@must_use("read the computed value")
fn required() -> i64 { return 2 }
@must_use("handle this aggregate")
struct Important { n: i64 }
fn result() -> Important { return Important { n: 4 } }
fn warnings() { old(); }
@allow(deprecated, reason: "migration")
fn exempt() { old(); }
fn statement_exempt() { @allow(deprecated, reason: "migration") old(); }
fn ignored() { required(); }
fn ignored_type() { result(); }
@allow(must_use, reason: "legacy caller")
fn suppressed() { required(); }
@forbid(deprecated)
fn forbidden() { old(); }
)");
    keel::AstContext ast;
    keel::DiagEngine diag;
    auto tokens = keel::Lexer(source, diag).tokenize();
    auto file = keel::Parser(source, tokens, ast, diag).parse_file();
    keel::comptime::ComptimeEngine(ast, diag).run_annotation_pipeline(file);
    (void)keel::sema::Checker(ast, diag).check(file);
    const auto& diagnostics = diag.diagnostics();
    check(std::ranges::count(diagnostics, std::string("E0809"), &keel::Diagnostic::code) == 3,
          "package deny and function forbid escalate governed diagnostics");
    const auto warning = std::ranges::find(diagnostics, std::string("deprecated"), &keel::Diagnostic::code);
    check(std::ranges::count(diagnostics, std::string("deprecated"), &keel::Diagnostic::code) == 1 &&
          warning->severity == keel::Severity::Warning && warning->message.find("since 1.0") != std::string::npos,
          "deprecated calls warn by default and can be allowed in scoped contexts");
}

void test_annotation_bmeta() {
    const keel::SourceFile source("producer.keel", R"(
package producer
@align(32)
@repr(.packed)
pub struct Aligned { hidden: u8, pub value: i64 }
@annotation(targets: [.fn], repeatable: true)
pub struct Marker { name: String, retries: i64 = 3 }
@deprecated(note: "old API", since: "1.0")
@must_use("preserve answer")
pub comptime fn answer(n: i64) -> i64 { return n + 2 }
)");
    keel::AstContext ast;
    keel::DiagEngine diag;
    auto tokens = keel::Lexer(source, diag).tokenize();
    auto file = keel::Parser(source, tokens, ast, diag).parse_file();
    keel::comptime::ComptimeEngine(ast, diag).run_annotation_pipeline(file);
    const auto sema = keel::sema::Checker(ast, diag).check(file);
    check(!diag.has_errors(), "metadata producer compiles");
    const auto metadata = keel::sema::BmetaEmitter::emit(file, ast, sema);
    check(metadata.canonical_json == keel::sema::BmetaEmitter::emit(file, ast, sema).canonical_json,
          "annotation metadata is deterministic");
    check(metadata.required_features == std::vector<std::string>{"target_layout"}, "metadata declares target-layout feature");
    keel::sema::BmetaSummary imported;
    std::string error;
    check(keel::sema::BmetaReader::parse(metadata.canonical_json, imported, error), error.c_str());
    if (imported.pub_fns.empty()) return;
    check(imported.pub_fns[0].is_comptime && imported.pub_fns[0].lifecycle.must_use == "preserve answer" &&
          imported.pub_fns[0].lifecycle.deprecated && imported.pub_fns[0].lifecycle.deprecated->note == "old API",
          "function contracts survive metadata serialization");
    check(imported.pub_fns[0].comptime_body.empty(), "metadata header omits the executable comptime body");

    const TestSources files("annotation_bmeta");
    (void)files.put("producer.bmeta", metadata.canonical_json);
    const auto path = files.put("consumer.keel", R"(
package consumer
import producer
@Marker(name: "imported")
@producer.Marker(name: "qualified", retries: 2)
fn main() -> i64 { return 0 }
)");
    int rc = -1;
    (void)compile_and_run_keel(path, "annotation_bmeta", rc);
    check(rc == 0, "annotation defaults import from header-only metadata");

    for (const auto& [extension, code] : std::vector<std::pair<std::string, std::string>>{
             {R"(,"required_features":["unknown_layout"])", "E0890"},
             {R"(,"required_features":[128])", "E0890"},
             {R"(,"required_extensions":["missing"])", "E0890"},
             {R"(,"fns":[{"name":"bad","params":[],"effect_mask":16}])", "E0891"},
             {R"(,"target_layout":{"pointer_width":1})", "E0891"},
             {R"(,"target_layout":{"target_arch":"unknown"})", "E0891"},
         }) {
        const std::string json = "{\"fingerprint\":\"0\",\"summary\":{\"package\":\"producer\"" + extension + "}}";
        keel::sema::BmetaSummary example;
        check(keel::sema::BmetaReader::parse(json, example, error), "metadata extension is parsed before validation");
        keel::DiagEngine errors;
        keel::AstContext imported_ast;
        keel::FileAst imported_file;
        check(!keel::sema::BmetaReader::import(example, imported_ast, imported_file, errors) && imported_file.decls.empty() &&
            std::ranges::any_of(errors.diagnostics(), [&](const auto& d) { return d.code == code; }), code.c_str());
    }
}

void test_wave1_trait_orphan_rule() {
    keel::AstContext ast;
    keel::DiagEngine diag;
    keel::FileAst merged;
    const auto parse_into = [&](std::string text) {
        keel::SourceFile src("package.keel", std::move(text));
        auto tokens = keel::Lexer(src, diag).tokenize();
        auto file = keel::Parser(src, tokens, ast, diag).parse_file();
        merged.decls.insert(merged.decls.end(), file.decls.begin(), file.decls.end());
    };
    parse_into("package pkg.tr; pub trait Show { fn show(self) }");
    parse_into("package pkg.ty; pub enum Boxed { Present }");
    parse_into(R"(
package pkg.third
type Alias = Boxed
type Another = Alias
impl Show for Another { fn show(self) {} }
)");
    (void)keel::sema::Checker(ast, diag).check(merged);
    check(std::ranges::any_of(diag.diagnostics(), [](const auto& error) { return error.code == "E0720"; }),
          "a local alias does not own the imported nominal receiver");
}

void test_issue20_manifest_and_default_dag() {
    uint64_t fp = keel::build::generate_fingerprint("order_gw");
    check(keel::build::verify_fingerprint("order_gw", fp), "generated 64-bit fingerprint must verify");
    check(!keel::build::verify_fingerprint("hijacked_pkg", fp), "fingerprint must reject mismatched package name");

    namespace fs = std::filesystem;
    fs::path tmp = fs::current_path() / ".keelc_test_pkg_20";
    std::error_code ec;
    fs::remove_all(tmp, ec);

    std::string err;
    fs::create_directories(tmp);
    const auto project = tmp / "hello_pkg";
    keel::driver::Options init;
    init.command = keel::driver::Options::Command::Init;
    init.input_path = project.string();
    init.init_mode = "bin";
    const auto initialized = keel::driver::execute(init);
    check(initialized == 0, "keelc init creates a valid package");

    std::ifstream mf(project / "keel.mod");
    std::ostringstream mb;
    mb << mf.rdbuf();
    keel::build::Manifest mod;
    check(keel::build::parse_keel_mod(mb.str(), mod, err), "parse_keel_mod should succeed");
    check(mod.name == "hello_pkg" && keel::build::verify_fingerprint(mod.name, mod.fingerprint),
          "parsed manifest name and fingerprint should match");

    auto dag = keel::build::synthesize_default_dag(project.string(), mod);
    check(!dag.entry_bin.empty(), "default DAG should detect src/main.keel");
    std::string ejected = keel::build::eject_build_keel(mod, dag);
    check(ejected.find("b.add_exe") != std::string::npos, "--eject-build should emit valid build.keel");

    int rc = -1;
    std::string out = compile_and_run_keel(dag.entry_bin, "init_pkg_20", rc);
    check(rc == 0 && out.find("Hello from hello_pkg!") != std::string::npos,
          "default DAG src/main.keel should compile & run cleanly");

    fs::remove_all(tmp, ec);
}

void expect_compile_error(const char* code, std::string source);

void test_try_in_defer() {
    expect_compile_error("E0216", R"(
enum E { Fail }
fn fallible() -> Result[i64, E] { return Ok(1) }
fn test_bad() -> Result[void, E] {
    defer { let _x = try fallible() }
    return Ok(void)
}
)");
}

void test_issue4_visibility_and_bmeta() {
    // 1. Cross-package private fn call (E0211) & pub struct with private field construction (E0212)
    keel::AstContext ast;
    keel::DiagEngine diag;
    auto parse_into = [&](const std::string& pkg, const std::string& code, keel::FileAst& merged) {
        keel::SourceFile src(pkg + ".keel", code);
        keel::Lexer lex(src, diag);
        auto toks = lex.tokenize();
        keel::Parser parser(src, toks, ast, diag);
        auto f = parser.parse_file();
        for (auto d : f.decls) {
            ast.decls.get(d.index).package_name = pkg;
            merged.decls.push_back(d);
        }
    };
    keel::FileAst merged;
    parse_into("pkg.a",
        "pub struct Secret { key: i64 }\n"
        "fn hidden() -> i64 { return 1 }\n", merged);
    parse_into("pkg.b",
        "pub fn caller() -> i64 {\n"
        "    let s = Secret { key: 42 }\n"
        "    return hidden() + s.key\n"
        "}\n", merged);
    keel::sema::Checker checker(ast, diag);
    (void)checker.check(merged);

    bool has_e0211 = false, has_e0212 = false;
    for (const auto& d : diag.diagnostics()) {
        if (d.code == "E0211") has_e0211 = true;
        if (d.code == "E0212") has_e0212 = true;
    }
    check(has_e0211, "expected E0211 on cross-package private fn call");
    check(has_e0212, "expected E0212 on cross-package construction of pub struct with private field");

    // 2. .bmeta fingerprint must remain identical when only private fn body or comments change
    auto bmeta_fp = [&](const std::string& code) -> uint64_t {
        keel::SourceFile src("m.keel", code);
        keel::DiagEngine d2;
        keel::Lexer l2(src, d2);
        auto t2 = l2.tokenize();
        keel::AstContext a2;
        keel::Parser p2(src, t2, a2, d2);
        auto f2 = p2.parse_file();
        keel::sema::Checker c2(a2, d2);
        auto s2 = c2.check(f2);
        return keel::sema::BmetaEmitter::emit(f2, a2, s2).semantic_fingerprint;
    };
    uint64_t fp1 = bmeta_fp("package p\npub fn api(x: i64) -> i64 { return helper(x) }\nfn helper(x: i64) i64 { return x + 1 }\n");
    uint64_t fp2 = bmeta_fp("package p\n// comment changed\npub fn api(x: i64) -> i64 { return helper(x) }\nfn helper(x: i64) i64 { return x * 99 }\n");
    uint64_t fp3 = bmeta_fp("package p\npub fn api(x: i32) -> i32 { return x }\n");
    check(fp1 == fp2, ".bmeta fingerprint must stay identical when only comments/private impl change");
    check(fp1 != fp3, ".bmeta fingerprint must change when public signature changes");
}

void test_issue3_scalars_and_canonical_error_unions() {
    keel::sema::TypePool tp;
    check(tp.is_signed_int(tp.i8_type()) && tp.int_bit_width(tp.i8_type()) == 8, "i8 is a signed 8-bit integer");
    check(tp.is_unsigned_int(tp.u64_type()) && tp.int_bit_width(tp.u64_type()) == 64, "u64 is an unsigned 64-bit integer");
    check(tp.is_int_type(tp.isize_type()) && tp.int_bit_width(tp.isize_type(), 32) == 32 &&
          tp.int_bit_width(tp.usize_type()) == sizeof(void*) * 8, "pointer-sized integers can use the target width");
    check(tp.is_float_type(tp.f32_type()) && tp.is_char_type(tp.char_type()) && !tp.is_int_type(tp.char_type()) &&
          !tp.is_int_type(keel::sema::kInvalidType), "scalar classifiers distinguish integers, floats, and char");
    auto ea = tp.add(keel::sema::SemType{keel::sema::EnumTypeSem{.name = "ErrA"}});
    auto eb = tp.add(keel::sema::SemType{keel::sema::EnumTypeSem{.name = "ErrB"}});
    auto u_ab = tp.make_error_union({ea, eb});
    auto u_ba = tp.make_error_union({eb, ea});
    auto u_aba = tp.make_error_union({ea, eb, ea});
    check(u_ab == u_ba && u_ab == u_aba, "Error union A|B, B|A, A|B|A must canonicalize to identical SemTypeId");
    check(!tp.compatible(tp.i64_type(), tp.i32_type()), "i32 must not implicitly widen to i64");
    check(!tp.compatible(tp.u64_type(), tp.i64_type()), "i64 must not implicitly convert to u64");

    // Verify `let _ = fallible()` is rejected with E0711 and i32->i64 mismatch with E0202
    const std::string code =
        "enum E1 { A }\n"
        "fn f() -> Result[i64, E1] { return Ok(1) }\n"
        "fn g() -> void {\n"
        "    let x: i32 = 10\n"
        "    let y: i64 = x\n"
        "    let _ = f()\n"
        "}\n";
    keel::SourceFile src("issue3.keel", code);
    keel::DiagEngine diag;
    keel::Lexer lex(src, diag);
    auto toks = lex.tokenize();
    keel::AstContext ast;
    keel::Parser parser(src, toks, ast, diag);
    auto file = parser.parse_file();
    keel::sema::Checker checker(ast, diag);
    (void)checker.check(file);

    bool has_e0202 = false, has_e0711 = false;
    for (const auto& d : diag.diagnostics()) {
        if (d.code == "E0202") has_e0202 = true;
        if (d.code == "E0711") has_e0711 = true;
    }
    check(has_e0202, "expected E0202 on implicit i32 -> i64 conversion");
    check(has_e0711, "expected E0711 on `let _ = fallible()`");
}


void test_m1_m2_closure_e2e() {
    // 1. BmetaReader round-trip + 256-bit SHA-256 digest (#4)
    {
        const std::string code =
            "package demo.api\n"
            "@pure\n"
            "pub fn add(a: i64, b: i64) -> i64 { return a + b }\n";
        keel::SourceFile src("bmeta_e2e.keel", code);
        keel::DiagEngine diag;
        keel::Lexer lex(src, diag);
        auto toks = lex.tokenize();
        keel::AstContext ast;
        keel::Parser parser(src, toks, ast, diag);
        auto file = parser.parse_file();
        keel::sema::Checker chk(ast, diag);
        auto sr = chk.check(file);
        auto bm = keel::sema::BmetaEmitter::emit(file, ast, sr);
        check(bm.semantic_hash_hex.size() == 64, "bmeta 256-bit hex hash length == 64");
        keel::sema::BmetaSummary parsed;
        std::string err;
        check(keel::sema::BmetaReader::parse(bm.canonical_json, parsed, err), "BmetaReader parses emitted JSON");
        check(parsed.semantic_fingerprint == bm.semantic_fingerprint && parsed.pub_fns.size() == 1 && parsed.pub_fns[0].is_pure,
              "BmetaReader preserves fingerprint and pure contract");
    }

    // 2. Comptime meta.builder and static SQL validator (#7)
    {
        const std::string code =
            "struct User {\n"
            "    id: i64,\n"
            "    name: String,\n"
            "}\n";
        keel::SourceFile src("ct_e2e.keel", code);
        keel::DiagEngine diag;
        keel::Lexer lex(src, diag);
        auto toks = lex.tokenize();
        keel::AstContext ast;
        keel::Parser parser(src, toks, ast, diag);
        auto file = parser.parse_file();
        keel::comptime::ComptimeEngine ct(ast, diag);
        auto mb = ct.make_builder(file, "User");
        std::string err;
        check(mb.set_field("id", err), "meta.builder set id");
        check(!mb.set_field("id", err), "meta.builder rejects duplicate field");
        check(!mb.finish(err), "meta.builder rejects missing field");
        check(mb.set_field("name", err) && mb.finish(err), "meta.builder finishes when all fields set");
        std::string sql = ct.build_static_sql_select(file, "User", "users", err);
        check(sql == "SELECT id, name FROM users", "static SQL select generated");
        check(ct.build_static_sql_select(file, "User", "users; DROP TABLE x", err).empty(),
              "static SQL rejects injection identifier");
    }

    // 3. BuildEvalDomain sealed build.keel evaluation + GraphKey (#21, #22)
    {
        keel::build::Manifest mod;
        mod.name = "svc";
        mod.version = "0.1.0";
        keel::build::StepDag dag;
        keel::build::BuildOptions opts;
        keel::build::BuildEvalResult res;
        std::string err;
        const std::string good_build = "pub fn build(mut b: i64) -> void { let enable_tls = false }\n";
        check(keel::build::evaluate_build_keel(good_build, mod, "x86_64-linux-gnu", dag, opts, res, err),
              "BuildEvalDomain accepts valid build.keel");
        check(res.graph_key.to_hex().size() == 16, "GraphKey hex generated");
        check(opts.render_help().find("-Denable_tls") != std::string::npos, "build.keel option exposed in --help");

        keel::build::StepDag bad_dag;
        keel::build::BuildOptions bad_opts;
        keel::build::BuildEvalResult bad_res;
        check(!keel::build::evaluate_build_keel("import std.net\n", mod, "x86_64-linux-gnu", bad_dag, bad_opts, bad_res, err),
              "BuildEvalDomain blocks std.net host escape");
    }
}


void test_dyn_trait_vtable_dispatch() {
    keel::driver::Options opts;
    opts.command = keel::driver::Options::Command::Run;
    opts.input_path = std::string(KEELC_EXAMPLE_DIR) + "/dyn_trait_demo.keel";
    opts.release_opt = false;
    check(keel::driver::execute(opts) == 0, "dyn_trait_demo.keel runs cleanly in Debug mode");
    opts.release_opt = true;
    check(keel::driver::execute(opts) == 0, "dyn_trait_demo.keel runs cleanly in Release mode");
}


void test_ffi_extern_c_and_unsafe() {
    keel::driver::Options opts;
    opts.command = keel::driver::Options::Command::Run;
    opts.input_path = std::string(KEELC_EXAMPLE_DIR) + "/ffi_demo.keel";
    check(keel::driver::execute(opts) == 0, "ffi_demo.keel compiles, links libc, and runs cleanly");

    // Retain lowercase C ABI: the Stage-0 checker keys E0224 on the legacy spelling.
    {
        const std::string bad_code =
            "extern \"c\" fn labs(x: i64) -> i64\n"
            "fn main() -> i64 { return labs(-5) }\n";
        keel::SourceFile src("ffi_bad.keel", bad_code);
        keel::DiagEngine diag;
        keel::Lexer lex(src, diag);
        auto toks = lex.tokenize();
        keel::AstContext ast;
        keel::Parser parser(src, toks, ast, diag);
        auto file = parser.parse_file();
        keel::sema::Checker chk(ast, diag);
        auto sr = chk.check(file);
        check(sr.requires_ffi_cap, "extern c sets requires_ffi_cap");
        bool has_e0224 = false;
        for (const auto& d : diag.diagnostics()) if (d.code == "E0224") has_e0224 = true;
        check(has_e0224, "calling extern c outside unsafe triggers E0224");
    }

    // Verify @repr(c) rejects Option[i64] with E0225
    {
        const std::string bad_repr =
            "@repr(c)\n"
            "struct BadC { x: Option[i64] }\n";
        keel::SourceFile src("repr_bad.keel", bad_repr);
        keel::DiagEngine diag;
        keel::Lexer lex(src, diag);
        auto toks = lex.tokenize();
        keel::AstContext ast;
        keel::Parser parser(src, toks, ast, diag);
        auto file = parser.parse_file();
        keel::sema::Checker chk(ast, diag);
        (void)chk.check(file);
        bool has_e0225 = false;
        for (const auto& d : diag.diagnostics()) if (d.code == "E0225") has_e0225 = true;
        check(has_e0225, "@repr(c) rejects non-C-ABI field with E0225");
    }
}


void test_keelc_test_runner() {
    keel::driver::Options opts;
    opts.command = keel::driver::Options::Command::Test;
    opts.input_path = std::string(KEELC_EXAMPLE_DIR) + "/test_suite_demo.keel";
    check(keel::driver::execute(opts) == 0, "keelc test discovers, compiles, and runs test blocks");
}

void test_virtual_thread_ffi() {
    const std::string path = std::string(KEELC_FIXTURE_DIR) + "/fixtures/runtime_vthread/vthread_demo.keel";
    int status = -1;
    const auto output = compile_and_run_keel(path, "vthread_demo", status);
    check(status == 0, "pure Keel virtual-thread demo exits successfully");
    check(output == "isolated: count=200 checksum=20100 spawned=3 completed=3 active=0 migrated=1\n"
                    "local: count=200 checksum=20100 spawned=2 completed=2 active=0\n",
          "pure Keel virtual-thread demo reports both transfers and migration");

    const auto arena_path = std::string(KEELC_FIXTURE_DIR) + "/fixtures/runtime_vthread/legacy_spawn_arena.keel";
    const auto arena_output = compile_and_run_keel(arena_path, "legacy_spawn_arena", status);
    check(status == 0 && arena_output == "142\n242\n",
          "legacy manager and scope children concatenate after the parent arena is destroyed");
}


void test_minver_resolver_and_v1_v2_coexistence() {
    keel::build::MinVerResolver r;
    keel::build::SemVer v120, v142, v201;
    check(keel::build::SemVer::parse("1.2.0", v120) &&
          keel::build::SemVer::parse("1.4.2", v142) &&
          keel::build::SemVer::parse("2.0.1", v201), "SemVer parse");

    // Two dependents require pg_wire 1.2.0 and 1.4.2 -> MinVer picks 1.4.2
    // Another dependent requires pg_wire 2.0.1 -> coexists side-by-side as pg_wire_v2!
    const auto fingerprint = keel::build::generate_fingerprint("pg_wire");
    r.add_requirement({"app", "pg_v1", "pg_wire", fingerprint, v120, {{"tls", "false", true}, {"pool", "8", false}}});
    r.add_requirement({"auth", "pg_wire", "pg_wire", fingerprint, v142, {{"tls", "true", true}, {"pool", "8", false}}});
    r.add_requirement({"app", "pg_v2", "pg_wire", fingerprint, v201, {{"pool", "32", false}}});

    keel::build::ResolutionGraph g;
    std::string err;
    const bool resolved = r.resolve(g, err);
    check(resolved, ("MinVer resolves v1 + v2 coexistence: " + err).c_str());
    check(g.packages.size() == 2, "v1 and v2 coexist as 2 distinct nodes");
    if (!resolved || g.packages.size() != 2) return;
    check(g.packages[0].selected_version == v142, "MinVer selects max lower bound 1.4.2 in v1 family");
    check(g.packages[0].resolved_options["tls"] == "true", "@additive bool option merges to true");
    check(g.alias_map["app::pg_v1"] == g.packages[0].mangled_id &&
          g.alias_map["app::pg_v2"] == g.packages[1].mangled_id &&
          g.packages[0].mangled_id != g.packages[1].mangled_id,
          "cross-major aliases map cleanly without source import rewrites");

    // Non-additive option conflict must fail with diagnostic
    keel::build::MinVerResolver bad;
    bad.add_requirement({"a", "pg", "pg_wire", fingerprint, v120, {{"backend", "epoll", false}}});
    bad.add_requirement({"b", "pg", "pg_wire", fingerprint, v142, {{"backend", "io_uring", false}}});
    check(!bad.resolve(g, err) && err.find("option conflict") != std::string::npos,
          "non-additive diamond option conflict rejected");
}


void test_sparse_registry_lockfile_and_cap_audit() {
    check(keel::build::sparse_index_rel_path("pg_wire") == "pg/_w/pg_wire", "sparse index path for 4+ chars");
    check(keel::build::sparse_index_rel_path("io") == "2/io", "sparse index path for 2 chars");

    std::vector<keel::build::SparseIndexRecord> recs;
    std::string err;
    const std::string ndjson = "{\"name\":\"pg_wire\",\"vers\":\"1.4.2\",\"hash\":\"blake3-" +
        keel::build::blake3_hex("sparse registry fixture") +
        "\",\"url\":\"https://pkg.keel.dev/pg.tar.zst\",\"capabilities\":[\"net\"]}\n";
    check(keel::build::parse_sparse_index_ndjson(ndjson, recs, err) && recs.size() == 1 &&
          recs[0].capabilities == std::vector<std::string>{"net"},
          "parse sparse HTTP index NDJSON");

    // Canonical directory tree hash & --locked tamper detection
    namespace fs = std::filesystem;
    fs::path tmp = fs::current_path() / ".keel_reg_test_pkg";
    fs::remove_all(tmp);
    fs::create_directories(tmp / "src");
    { std::ofstream f(tmp / "src/lib.keel"); f << "pub fn hi() -> i64 { return 1 }\n"; }
    { std::ofstream f(tmp / "README.md"); f << "ignored by whitelist\n"; }
    std::string h1 = keel::build::compute_package_tree_hash(tmp.string(), {"src"});
    check(h1.starts_with("blake3-") && h1.size() == 71, "canonical tree hash is BLAKE3-256");

    keel::build::Lockfile old_lock;
    old_lock.entries.push_back({"pg_wire", "1.4.2", h1, "https://example/pg.tar.zst", false, {"net"}});
    old_lock.entries.push_back({"win_only", "0.1.0", h1, "https://example/win.tar.zst", true, {}});
    std::string serialized = keel::build::serialize_keel_lock(old_lock);
    keel::build::Lockfile parsed;
    const auto round_trip = keel::build::parse_keel_lock(serialized, parsed, err) && parsed.entries.size() == 2;
    check(round_trip, ("keel.lock round-trip: " + err).c_str());
    if (!round_trip) {
        fs::remove_all(tmp);
        return;
    }
    check(keel::build::verify_locked_entry(parsed.entries[0], true, tmp.string(), {"src"}, err),
          "--locked passes on intact package");
    check(keel::build::verify_locked_entry(parsed.entries[1], false, "/nonexistent", {"src"}, err),
          "inactive lazy: true dependency skips disk/network I/O");

    // Tamper with a byte -> --locked must reject
    { std::ofstream f(tmp / "src/lib.keel"); f << "pub fn hi() -> i64 { return 2 }\n"; }
    check(!keel::build::verify_locked_entry(parsed.entries[0], true, tmp.string(), {"src"}, err),
          "--locked detects tampered byte");
    fs::remove_all(tmp);

    // Capability Escalation Gate: new version silently adds .ffi + .unsafe -> blocked!
    keel::build::Lockfile new_lock = old_lock;
    new_lock.entries[0].version = "1.4.3";
    new_lock.entries[0].capabilities = {"net", "ffi", "unsafe"};
    auto esc = keel::build::audit_capability_escalation(old_lock, new_lock);
    check(esc.size() == 1 && esc[0].package_name == "pg_wire" && esc[0].added_capabilities.size() == 2,
          "Capability Escalation Gate catches added .ffi/.unsafe capabilities");
}


void test_context_slot_monomorphic_devirt_release_aot() {
    // Closed-world program with only 1 concrete implementation (OsClock) of `dyn Clock`
    const std::string code =
        "trait Clock { fn now(self, offset: i64) -> i64 }\n"
        "struct OsClock { base: i64 }\n"
        "impl Clock for OsClock {\n"
        "    fn now(self, offset: i64) -> i64 { return self.base + offset }\n"
        "}\n"
        "fn read_time(c: dyn Clock) -> i64 { return c.now(42) }\n"
        "fn main() -> i64 {\n"
        "    let clk = OsClock { base: 100 }\n"
        "    assert_eq(read_time(clk), 142)\n"
        "    return 0\n"
        "}\n";
    keel::SourceFile src("devirt.keel", code);
    keel::DiagEngine diag;
    keel::Lexer lex(src, diag);
    auto toks = lex.tokenize();
    keel::AstContext ast;
    keel::Parser parser(src, toks, ast, diag);
    auto file = parser.parse_file();
    keel::sema::Checker chk(ast, diag);
    auto sr = chk.check(file);
    keel::ir::Lowerer low(ast, sr);
    auto ir_mod = low.lower(file);

    auto summary = keel::ir::analyze_context_devirt(ir_mod);
    check(summary.monomorphic_targets.contains("Clock") && summary.monomorphic_targets["Clock"] == "OsClock",
          "ContextSlotDevirtPass identifies monomorphic Clock -> OsClock");
    check(!summary.has_local_mem_override, "Zero-override folding detects no local mem override");

    keel::codegen::LlvmBackend backend;
    std::string dbg_ir, rel_ir, err;
    check(backend.emit_llvm_ir(ir_mod, dbg_ir, err, {false}), "emit Debug LLVM IR");
    check(backend.emit_llvm_ir(ir_mod, rel_ir, err, {true}), "emit Release AOT LLVM IR");
    check(dbg_ir.find("vfn_ptr") != std::string::npos, "Debug mode preserves generic vtable dispatch");
    check(rel_ir.find("vfn_ptr") == std::string::npos, "Release AOT devirtualizes & eliminates indirect vtable call");
}


void test_context_slot_types_and_override_folding() {
    constexpr auto fixture = R"keel(
trait Clock { fn now(self, offset: i64) -> i64 }

struct OsClock { base: i64 }
struct SimClock { base: i64 }

impl Clock for OsClock {
    fn now(self, offset: i64) -> i64 { return self.base + offset }
}
impl Clock for SimClock {
    fn now(self, offset: i64) -> i64 { return self.base - offset }
}

const CLOCK: Key[dyn Clock] = Key[dyn Clock] {}
const OTHER: Key[dyn Clock] = Key[dyn Clock] {}
const ABSENT: Key[i64] = Key[i64] {}
const LOCAL: Key[i64] = Key[i64] {}

@inline(never)
fn read_time() -> i64 {
    let fallback: dyn Clock = OsClock { base: 0 }
    let c = context.get(CLOCK) ?? fallback
    return c.now(42)
}
@inline(never)
fn read_absent() -> i64 { return context.get(ABSENT) ?? 9 }
@inline(never)
fn read_local(n: i64) -> i64 {
    return with (LOCAL: n) { context.get(LOCAL) ?? -1 }
}
fn exercise_slots() {
    let os: dyn Clock = OsClock { base: 100 }
    let sim: dyn Clock = SimClock { base: 100 }
    with (OTHER: sim) { with (CLOCK: os) { assert_eq(read_time(), 142) } }
    // POLYMORPHIC_BINDING
    assert_eq(read_time(), 42)
}
fn main() -> i64 {
    exercise_slots()
    assert_eq(read_absent(), 9)
    assert_eq(read_local(17), 17)
    return 0
}
)keel";
    const TestSources outputs("context_devirt");
    for (const bool polymorphic : {false, true}) {
        std::string code = fixture;
        if (polymorphic) {
            const std::string marker = "// POLYMORPHIC_BINDING";
            code.replace(code.find(marker), marker.size(),
                         "with (CLOCK: sim) { assert_eq(read_time(), 58) }");
        }
        keel::SourceFile source("context_slots.keel", std::move(code));
        keel::DiagEngine diag;
        keel::AstContext ast;
        const auto tokens = keel::Lexer(source, diag).tokenize();
        const auto file = keel::Parser(source, tokens, ast, diag).parse_file();
        const auto sema = keel::sema::Checker(ast, diag).check(file);
        check(!diag.has_errors(), "context slot fixture type checks");
        if (diag.has_errors()) {
            diag.emit_human(source, std::cerr);
            continue;
        }
        auto module = keel::ir::Lowerer(ast, sema).lower(file);
        const auto summary = keel::ir::analyze_context_devirt(module);
        check(summary.closed_world, "standalone main is eligible for closed-world context optimization");
        check(!summary.monomorphic_targets.contains("Clock"), "the trait has two concrete implementations");
        const auto clock = std::ranges::find_if(summary.slot_bound_types, [](const auto& binding) {
            return binding.second.contains("OsClock");
        });
        check(clock != summary.slot_bound_types.end() &&
              clock->second.size() == (polymorphic ? 2U : 1U) && summary.read_slots.contains(clock->first) &&
              summary.override_masks.at("main").contains(clock->first),
              "per-slot types and reachable override masks follow the context bindings");

        keel::codegen::LlvmBackend backend;
        for (const int level : {0, 3}) {
            const keel::codegen::CodegenOptions options{.opt_level = level};
            std::string llvm_ir, error;
            check(backend.emit_llvm_ir(module, llvm_ir, error, options), error.c_str());
            const auto body = [&](std::string_view name) {
                const auto start = llvm_ir.find(std::string(name) + "(");
                if (start == std::string::npos) return std::string_view{};
                return std::string_view(llvm_ir).substr(start, llvm_ir.find("\n}", start) - start);
            };
            const auto time = body("@keel_fn_read_time");
            const auto absent = body("@keel_fn_read_absent");
            const auto local = body("@keel_fn_read_local");
            check(!time.empty() && !absent.empty() && !local.empty(), "context fixture functions were emitted");
            check((time.find("vfn_ptr") != std::string_view::npos) == (level == 0 || polymorphic),
                  "only the monomorphic release slot loses its indirect vtable call");
            check((absent.find("@keel_ctx_get") == std::string_view::npos) == (level == 3) &&
                  (local.find("@keel_ctx_get") == std::string_view::npos) == (level == 3),
                  "only release folds unbound reads and directly loads lexical bindings");
            check(time.find("@keel_ctx_get") != std::string_view::npos,
                  "shared functions still observe caller bindings and absent context");

            const auto obj = outputs.put("slots.o", "");
            const auto exe = outputs.put("slots.exe", "");
            const bool compiled = backend.compile_object(module, obj, error, options);
            check(compiled, error.c_str());
            if (!compiled) continue;
            const bool linked = keel::codegen::LlvmBackend::link_executable(obj, exe, error);
            check(linked, error.c_str());
            if (!linked) continue;
            int status = -1;
            (void)run_and_capture("\"" + exe + "\"", status);
            check(status == 0, "native context dispatch and nested bindings agree across tracks");
        }

        module.functions.front().from_metadata = true;
        const auto open = keel::ir::analyze_context_devirt(module);
        check(!open.closed_world && open.direct_call_targets.empty() && open.absent_reads.empty(),
              "metadata boundaries preserve general context dispatch and lookups");
    }
}

void test_llvm_optimization_levels() {
    const keel::SourceFile source("optimization.keel", R"(
fn square(n: i64) -> i64 { return n * n }
fn main() -> i64 { return square(6) + 6 }

extern "C" fn keel_str_byte_len(text: String) -> i64

fn sum_bytes(text: String) -> i64 {
    let length = unsafe { keel_str_byte_len(text) }
    let mut sum = 0
    for i in 0..length { sum += text[i] as i64 }
    return sum
}
)");
    keel::DiagEngine diag;
    keel::AstContext ast;
    const auto tokens = keel::Lexer(source, diag).tokenize();
    const auto file = keel::Parser(source, tokens, ast, diag).parse_file();
    const auto sema = keel::sema::Checker(ast, diag).check(file);
    check(!diag.has_errors(), "optimization fixture type checks");
    if (diag.has_errors()) return;
    const auto module = keel::ir::Lowerer(ast, sema).lower(file);

    keel::codegen::LlvmBackend backend;
    for (const int level : {0, 2, 3}) {
        std::string llvm_ir, error;
        check(backend.emit_llvm_ir(module, llvm_ir, error, {.opt_level = level}), error.c_str());
        check(llvm_ir.find("keel.abi.fingerprint") != std::string::npos, "LLVM IR carries target ABI fingerprint");
        check(llvm_ir.find("call i64 @keel_str_byte_len(") == std::string::npos &&
              llvm_ir.find("extractvalue") != std::string::npos,
              "String byte length is read from the inline or external metadata");
        check((llvm_ir.find("call i64 @keel.foreign.abi.keel_str_byte_len(") != std::string::npos) == (level == 0),
              "optimized builds inline the String byte length adapter");
        if (level == 0) {
            check(llvm_ir.find("call i64 @keel_fn_square") != std::string::npos &&
                  llvm_ir.find("llvm.smul.with.overflow") != std::string::npos,
                  "O0 preserves the call and checked multiplication");
        } else {
            check(llvm_ir.find("call i64 @keel_fn_square") == std::string::npos &&
                  llvm_ir.find("ret i64 42") != std::string::npos,
                  "optimized LLVM IR inlines and folds the expression");
        }
    }
}

std::string_view llvm_function_body(std::string_view llvm_ir, std::string_view name) {
    const auto symbol = "@" + std::string(name) + "(";
    for (auto pos = llvm_ir.find(symbol); pos != std::string_view::npos;
         pos = llvm_ir.find(symbol, pos + symbol.size())) {
        const auto previous = llvm_ir.rfind('\n', pos);
        const auto start = previous == std::string_view::npos ? 0 : previous + 1;
        if (llvm_ir.substr(start).starts_with("define "))
            return llvm_ir.substr(start, llvm_ir.find("\n}", pos) - start);
    }
    return {};
}

std::string emit_and_link_optimization_fixture(const keel::ir::IrModule& module, const TestSources& outputs,
                                               int level, std::string& llvm_ir) {
    keel::codegen::LlvmBackend backend;
    const keel::codegen::CodegenOptions options{.opt_level = level};
    const auto stem = "opt" + std::to_string(level);
    std::string error;
    if (!backend.emit_llvm_ir(module, llvm_ir, error, options)) {
        check(false, error.c_str());
        return {};
    }
    const auto object = outputs.put(stem + ".o", "");
    const auto exe = outputs.put(stem + ".exe", "");
    if (!backend.compile_object(module, object, error, options) ||
        !keel::codegen::LlvmBackend::link_executable(object, exe, error)) {
        check(false, error.c_str());
        return {};
    }
    return exe;
}

void test_llvm_constant_arrays() {
    const keel::SourceFile source("constant_arrays.keel", R"(
@inline(never)
fn read_at(i: i64) -> i64 {
    let table: [4]i64 = [13, 22, 17, 91]
    return table[i]
}
@inline(never)
fn write_at(i: i64, value: i64) -> i64 {
    let mut table: [4]i64 = [13, 22, 17, 91]
    table[i] = value
    return table[0] * 100 + table[1]
}
fn main() -> i64 {
    assert_eq(read_at(1), 22)
    assert_eq(write_at(1, 11), 1311)
    assert_eq(write_at(0, 77), 7722)
    assert_eq(read_at(1), 22)
    return 0
}
)");
    keel::DiagEngine diag;
    keel::AstContext ast;
    const auto tokens = keel::Lexer(source, diag).tokenize();
    const auto file = keel::Parser(source, tokens, ast, diag).parse_file();
    const auto sema = keel::sema::Checker(ast, diag).check(file);
    if (diag.has_errors()) diag.emit_human(source, std::cerr);
    check(!diag.has_errors(), "constant array fixture type checks");
    if (diag.has_errors()) return;
    const auto module = keel::ir::Lowerer(ast, sema).lower(file);
    const TestSources outputs("constant_arrays");
    for (int level : {0, 3}) {
        std::string llvm_ir;
        const auto exe = emit_and_link_optimization_fixture(module, outputs, level, llvm_ir);
        if (exe.empty()) continue;
        const auto read = llvm_function_body(llvm_ir, "keel_fn_read_at");
        check(!read.empty(), "array lookup function is present");
        if (level == 3) {
            check(llvm_ir.find("private unnamed_addr constant [4 x i64] [i64 13, i64 22, i64 17, i64 91]") !=
                      std::string::npos &&
                  read.find("getelementptr") != std::string_view::npos &&
                  read.find("@.keel.array") != std::string_view::npos &&
                  read.find("alloca") == std::string_view::npos &&
                  read.find("memcpy") == std::string_view::npos &&
                  read.find("load [4 x i64]") == std::string_view::npos,
                  "O3 indexes pooled immutable array storage directly");
        } else {
            check(read.find("alloca [4 x i64]") != std::string_view::npos,
                  "O0 retains the local array storage");
        }
        int status = -1;
        (void)run_and_capture("\"" + exe + "\"", status);
        check(status == 0, "mutable array initializers produce independent local copies");
    }
}

void test_llvm_integer_range_proofs() {
    const keel::SourceFile source("range_proofs.keel", R"(
extern "C" fn getchar() -> i32

@inline(never)
fn bounded(input: u32, limit: i64) -> i64 {
    let table: [16]i64 = [13, 72, 31, 91, 7, 45, 82, 11, 53, 23, 12, 9, 6, 3, 11, 5]
    let end = (limit & 3) + 5
    let mut acc = input as i64
    for i in 0..end {
        let slot = (4 * i + 3) % 16
        let salt = table[(slot + 1) % 16] & 3
        acc = ((acc ^ (acc >> 7)) * 33 + i + salt) & 0x7fffffff
    }
    return acc
}
@inline(never)
fn rotate(x: u32, n: u32) -> u32 {
    if n == 0 || n >= 32 { return x }
    return (x >> n) | (x << ((32 as u32) - n))
}
@inline(never)
fn add(a: i64, b: i64) -> i64 { return a + b }
@inline(never)
fn sub(a: i64, b: i64) -> i64 { return a - b }
@inline(never)
fn mul(a: i64, b: i64) -> i64 { return a * b }
@inline(never)
fn umul(a: u64, b: u64) -> u64 { return a * b }
@inline(never)
fn index(i: i64) -> i64 {
    let a: [4]i64 = [13, 22, 17, 91]
    return a[i]
}
@inline(never)
fn remainder(x: i64) -> i64 { return x % 16 }
@inline(never)
fn last_next(limit: i64) -> i64 {
    let mut last = -1
    for i in 0..limit { last = i + 1 }
    return last
}
@inline(never)
fn count_inclusive(lo: i64, hi: i64) -> i64 {
    let mut count = 0
    for i in lo..=hi { count = count.wrapping_add(1) }
    return count
}
fn main() -> i64 {
    let mode = unsafe { getchar() }
    if mode == 49 { return add(9223372036854775807, 1) }
    if mode == 50 { return sub(-9223372036854775808, 1) }
    if mode == 51 { return mul(9223372036854775807, 2) }
    if mode == 52 { return index(-1) }
    if mode == 53 { return index(4) }
    if mode == 54 { return index(remainder(-1)) }
    if mode == 55 { return umul(18446744073709551615, 2) as i64 }
    assert_eq(remainder(-1), -1)
    assert_eq(last_next(0), -1)
    assert_eq(last_next(5), 5)
    assert_eq(count_inclusive(9223372036854775806, 9223372036854775807), 2)
    assert_eq(count_inclusive(1, 0), 0)
    assert_eq(rotate(2, 1) as i64, 1)
    assert_eq(rotate(2, 32) as i64, 2)
    print_i64(bounded(mode as u32, mode as i64))
    return 0
}
)");
    keel::DiagEngine diag;
    keel::AstContext ast;
    const auto tokens = keel::Lexer(source, diag).tokenize();
    const auto file = keel::Parser(source, tokens, ast, diag).parse_file();
    const auto sema = keel::sema::Checker(ast, diag).check(file);
    if (diag.has_errors()) diag.emit_human(source, std::cerr);
    check(!diag.has_errors(), "integer range fixture type checks");
    if (diag.has_errors()) return;
    const auto module = keel::ir::Lowerer(ast, sema).lower(file);
    const TestSources outputs("range_proofs");
    std::string debug_ir, release_ir;
    const auto debug = emit_and_link_optimization_fixture(module, outputs, 0, debug_ir);
    const auto release = emit_and_link_optimization_fixture(module, outputs, 3, release_ir);
    if (debug.empty() || release.empty()) return;

    const auto bounded = llvm_function_body(release_ir, "keel_fn_bounded");
    const auto rotate = llvm_function_body(release_ir, "keel_fn_rotate");
    const auto last_next = llvm_function_body(release_ir, "keel_fn_last_next");
    check(!bounded.empty() && bounded.find("with.overflow") == std::string_view::npos &&
          bounded.find("keel_trap") == std::string_view::npos,
          "O3 proves every check in bounded indexing and masked arithmetic");
    check(!last_next.empty() && last_next.find("keel_trap") == std::string_view::npos,
          "a half-open induction increment fits even with a dynamic limit");
    check(rotate.find("@llvm.fshr.i32") != std::string_view::npos &&
          rotate.find("keel_trap") == std::string_view::npos,
          "bounded rotate uses a funnel shift without shift traps");
    for (const auto* name : {"keel_fn_add", "keel_fn_sub", "keel_fn_mul", "keel_fn_umul", "keel_fn_index"})
        check(llvm_function_body(release_ir, name).find("keel_trap") != std::string_view::npos,
              "unchecked input still has a reachable trap in O3");

    const std::string_view expected[] = {
        "", "integer overflow", "integer overflow", "integer overflow", "array index out of bounds",
        "array index out of bounds", "array index out of bounds", "integer overflow",
    };
    for (unsigned i = 0; i < std::size(expected); ++i) {
        const auto mode = std::to_string(i);
        const auto input = outputs.put("mode", mode);
        const auto run = [&](const std::string& exe, int& status) {
            return run_and_capture("\"" + exe + "\" < \"" + input + "\" 2>&1", status);
        };
        int debug_status = -1, release_status = -1;
        const auto debug_output = run(debug, debug_status);
        const auto release_output = run(release, release_status);
        check(debug_status == release_status && (debug_status == 0) == expected[i].empty(),
              ("O0 and O3 exit identically for input " + mode).c_str());
        if (expected[i].empty()) {
            check(!debug_output.empty() && debug_output == release_output,
                  "both levels produce the same checksum and correctly handle zero trips");
        } else {
            check(debug_output.find(expected[i]) != std::string::npos &&
                  release_output.find(expected[i]) != std::string::npos,
                  ("both levels report the expected trap for input " + mode).c_str());
        }
    }
}

void test_llvm_selected_aggregate_call() {
    const keel::SourceFile source("aggregate_call.keel", R"(
extern "C" fn getchar() -> i32
struct Shifts {
    counts: [6]i64,
    extra: [6]i64,
    mixes: [6]i64,
    salt: i64,
}
@cold
fn apply(table: Shifts, choose: bool, seed: i64) -> i64 {
    let a = seed << table.counts[0]
    let b = a ^ table.salt
    if choose { return b << table.counts[1] }
    return b << table.counts[2]
}
fn shifts(flag: bool) -> Shifts {
    if flag {
        return Shifts { counts: [1, 1, 3, 2, 3, 4], extra: [1, 2, 3, 4, 5, 6], mixes: [2, 3, 4, 5, 6, 7], salt: 0 }
    }
    return Shifts { counts: [2, 7, 64, 1, 2, 1], extra: [7, 6, 5, 4, 3, 2], mixes: [7, 2, 7, 4, 7, 6], salt: 1 }
}
@inline(never)
fn run_loop(seed: i64, limit: i64) -> i64 {
    let mut acc = seed
    let yes = shifts(true)
    let no = shifts(false)
    for i in 0..limit {
        let flag = (i & 1) == 0
        let table = if flag { yes } else { no }
        acc = apply(table, flag, acc)
    }
    return acc
}
fn main() -> i64 {
    let mode = unsafe { getchar() } as i64
    assert_eq(run_loop(2, mode - 47), 8)
    return 0
}
)");
    keel::DiagEngine diag;
    keel::AstContext ast;
    const auto tokens = keel::Lexer(source, diag).tokenize();
    const auto file = keel::Parser(source, tokens, ast, diag).parse_file();
    const auto sema = keel::sema::Checker(ast, diag).check(file);
    if (diag.has_errors()) diag.emit_human(source, std::cerr);
    check(!diag.has_errors(), "selected aggregate fixture type checks");
    if (diag.has_errors()) return;
    const auto module = keel::ir::Lowerer(ast, sema).lower(file);
    const TestSources outputs("aggregate_call");
    const auto safe = outputs.put("safe", "0");
    const auto unsafe = outputs.put("unsafe", "1");
    for (int level : {0, 3}) {
        std::string llvm_ir;
        const auto exe = emit_and_link_optimization_fixture(module, outputs, level, llvm_ir);
        if (exe.empty()) continue;
        if (level == 3) {
            const auto generic = llvm_function_body(llvm_ir, "keel_fn_apply");
            const auto caller = llvm_function_body(llvm_ir, "keel_fn_run_loop");
            check(generic.find("%struct.Shifts") != std::string_view::npos &&
                  generic.find("@keel_trap") != std::string_view::npos &&
                  caller.find("@keel_fn_apply.") != std::string_view::npos &&
                  caller.find("%struct.Shifts") == std::string_view::npos,
                  "the hot call uses scalar arguments and the generic ABI retains checks");
        }
        int status = -1;
        (void)run_and_capture("\"" + exe + "\" < \"" + safe + "\"", status);
        check(status == 0, "the selected aggregate produces the expected result");
        const auto output = run_and_capture("\"" + exe + "\" < \"" + unsafe + "\" 2>&1", status);
        check(status != 0 && output.find("shift count out of bounds") != std::string::npos,
              "a reachable bad field in the selected aggregate still traps");
    }
}

void test_llvm_context_loop_hoisting() {
    const TestSources outputs("context_loops");
    const auto path = outputs.put("context_loops.keel", R"(
import std.task.{TaskMgr}
const KEY: Key[i64] = Key[i64] {}
extern "C" fn getchar() -> i32

@no_suspend
fn step(acc: i64, value: i64, i: i64) -> i64 {
    return acc.wrapping_add(value) ^ i
}
@inline(never)
@no_suspend
fn contextual(limit: i64, seed: i64) -> i64 {
    let mut acc = seed
    for i in 0..limit {
        let Some(value) = context.get(KEY) else { return -1 }
        acc = step(acc, value, i)
    }
    return acc
}
@inline(never)
@no_suspend
fn read_key() -> i64 {
    return context.get(KEY) ?? -1
}
@inline(never)
@no_suspend
fn override_for(value: i64) -> i64 {
    with (KEY: value) { return read_key() }
}
@inline(never)
@no_suspend
fn effectful(limit: i64) -> i64 {
    let mut acc = 0
    for i in 0..limit {
        let Some(outer) = context.get(KEY) else { return -1 }
        let inner = override_for(i)
        acc = acc.wrapping_add(outer ^ inner)
    }
    return acc
}
@inline(never)
@no_suspend
fn trap_first(limit: i64, shift: i64) -> i64 {
    let mut acc = 1
    for i in 0..limit {
        let next = acc << shift
        let Some(value) = context.get(KEY) else { return -1 }
        acc = next ^ value
    }
    return acc
}
fn main() -> i64 {
    if unsafe { getchar() } == 49 { return trap_first(1, 64) }
    assert_eq(contextual(0, 17), 17)
    assert_eq(contextual(-1, 17), 17)
    assert_eq(contextual(4, 17), -1)
    assert_eq(trap_first(0, 64), 1)
    with (KEY: 5) {
        assert_eq(contextual(4, 7), 31)
        assert_eq(effectful(4), 22)
        assert_eq(read_key(), 5)
    }
    let tasks = TaskMgr.local(1)
    match tasks.spawn(|| {
        assert_eq(contextual(0, 17), 17)
        assert_eq(contextual(4, 17), -1)
        with (KEY: 5) {
            assert_eq(contextual(4, 7), 31)
            assert_eq(effectful(4), 22)
        }
    }) { .Ok(_) => void, .Err(_) => assert_eq(0, 1) }
    assert_eq(if tasks.join(0) { 1 } else { 0 }, 1)
    tasks.destroy()
    return 0
}
)");
    keel::DiagEngine diag;
    keel::driver::LoadedProgram program;
    (void)keel::driver::ModuleLoader(diag).load(path, program);
    const auto sema = keel::sema::Checker(program.ast, diag).check(program.merged_file);
    if (diag.has_errors() && !program.sources.empty()) diag.emit_human(*program.sources.front(), std::cerr);
    check(!diag.has_errors(), "context loop fixture type checks");
    if (diag.has_errors()) return;
    const auto module = keel::ir::Lowerer(program.ast, sema).lower(program.merged_file);
    for (int level : {0, 3}) {
        std::string llvm_ir;
        const auto exe = emit_and_link_optimization_fixture(module, outputs, level, llvm_ir);
        if (exe.empty()) continue;
        const auto pure = llvm_function_body(llvm_ir, "keel_fn_contextual");
        const auto effectful = llvm_function_body(llvm_ir, "keel_fn_effectful");
        if (level == 3) {
            const auto cached = pure.find("%ctx.cached =");
            const auto get = pure.find("@keel_ctx_get(", cached);
            check(pure.find("@keel_current_carrier(") < cached && cached < pure.find(" = phi i64") &&
                  get != std::string_view::npos && pure.find("@keel_ctx_get(", get + 1) != std::string_view::npos,
                  "O3 caches one lookup before the thread loop and keeps a coroutine fallback");
            check(effectful.find("@keel_ctx_get(") != std::string_view::npos &&
                  effectful.find("@keel_fn_override_for(") != std::string_view::npos &&
                  effectful.find("@keel_current_carrier(") == std::string_view::npos,
                  "transitive context overrides are a hoisting barrier");
        } else {
            check(pure.find("@keel_ctx_get(") != std::string_view::npos &&
                  pure.find("@keel_current_carrier(") == std::string_view::npos,
                  "O0 uses the original lookup");
        }
        const auto no_trap = outputs.put("no_trap", "0");
        const auto trap = outputs.put("trap", "1");
        int status = -1;
        (void)run_and_capture("\"" + exe + "\" < \"" + no_trap + "\"", status);
        check(status == 0, "zero-trip, missing, and nested context bindings behave identically");
        const auto output = run_and_capture("\"" + exe + "\" < \"" + trap + "\" 2>&1", status);
        check(status != 0 && output.find("shift count out of bounds") != std::string::npos,
              "a shift trap preceding a missing context lookup still executes first");
    }
}

void test_target_abi_descriptor() {
    using namespace keel::codegen;
    const TargetDescriptor mac{"arm64-apple-macosx14.0", "macos", "aarch64", "darwin-aapcs64", 64};
    const TargetDescriptor linux_arm{"aarch64-unknown-linux-gnu", "linux", "aarch64", "aapcs64-gnu", 64};
    const TargetDescriptor linux_x86{"x86_64-unknown-linux-gnu", "linux", "x86_64", "sysv-gnu", 64};
    check(mac.abi_version == 1 && mac.kir_version == 2, "Keel ABI and KIR versions default to 1 and 2");
    check(target_abi_fingerprint(mac) == 0xf56dad21ec447a3aULL, "target ABI fingerprint has stable byte encoding");
    check(is_abi_compatible(mac, TargetDescriptor(mac)), "equivalent targets are ABI compatible");
    const auto different = [&](const TargetDescriptor& other) {
        check(!is_abi_compatible(mac, other) && !is_abi_compatible(other, mac) &&
              target_abi_fingerprint(mac) != target_abi_fingerprint(other),
              "target ABI comparison and fingerprint distinguish changed fields");
    };
    different(linux_arm);
    different(linux_x86);
    auto altered = mac;
    altered.triple += "1";
    different(altered);
    altered = mac;
    altered.os = "linux";
    different(altered);
    altered = mac;
    altered.arch = "x86_64";
    different(altered);
    altered = mac;
    altered.abi = "aapcs64";
    different(altered);
    altered = mac;
    altered.pointer_width = 32;
    different(altered);
    altered = mac;
    altered.endian = Endian::Big;
    different(altered);
    altered = mac;
    ++altered.abi_version;
    different(altered);
    altered = mac;
    ++altered.kir_version;
    different(altered);
}

void test_kir_backend_c_abi() {
    const char* kir = R"(KIR 1
FN add i64 a:i64 b:i64
LET s i64 (bin + (var a) (var b))
RET (var s)
ENDFN
FN main i64
LET r i64 (call add (int 19) (int 23))
EXPR (call print_str (str "KIR="))
EXPR (call print_i64 (var r))
RET (int 0)
ENDFN
)";
    std::string exe = (std::filesystem::current_path() / ".kir_c_abi_test").string();
    std::string obj = (std::filesystem::current_path() / ".kir_c_abi_test.o").string();
    int64_t rc = keel_backend_compile_kir(kir, exe.c_str(), obj.c_str(), 0, 0);
    check(rc == 0, "keel_backend_compile_kir compiles .kir v1 to native ELF");
    check(std::filesystem::exists(obj), "keel_backend_compile_kir preserves requested object file");
    int ec_run = 0; std::string out = run_and_capture(exe, ec_run);
    check(out == "KIR=42\n", "compiled .kir binary executes and outputs KIR=42");
    std::error_code ec;
    std::filesystem::remove(exe, ec);
    std::filesystem::remove(obj, ec);
}

void run_kir_v2(const char* name, const char* kir, const std::string& expected, bool release = false,
               const char* expected_trap = nullptr) {
    namespace fs = std::filesystem;
    const auto stem = fs::current_path() / (std::string(".kir_v2_") + name);
    const auto exe = stem.string() + ".exe";
    const auto obj = stem.string() + ".o";
    const auto label = std::string("KIR 2 ") + name;
    const auto rc = keel_backend_compile_kir(kir, exe.c_str(), obj.c_str(), release, 0);
    check(rc == 0, (label + " compiles and links").c_str());
    if (rc == 0) {
        int exit_code = -1;
        const auto command = "\"" + exe + "\"";
        if (expected_trap) {
            const auto output = run_and_capture(command + " 2>&1", exit_code);
            check(exit_code != 0 && output.find("keel runtime trap") != std::string::npos &&
                  output.find(expected_trap) != std::string::npos, (label + " traps: " + expected_trap).c_str());
        } else {
            const auto output = run_and_capture(command, exit_code);
            check(exit_code == 0, (label + " exits successfully").c_str());
            check(output == expected, (label + " produces the expected output").c_str());
        }
    }
    fs::remove(exe);
    fs::remove(obj);
}

void expect_compile_error(const char* code, std::string source) {
    keel::SourceFile file("wave1_error.keel", std::move(source));
    keel::DiagEngine diag;
    auto tokens = keel::Lexer(file, diag).tokenize();
    keel::AstContext ast;
    auto program = keel::Parser(file, tokens, ast, diag).parse_file();
    if (!diag.has_errors()) (void)keel::sema::Checker(ast, diag).check(program);
    const auto found = std::ranges::any_of(diag.diagnostics(), [&](const auto& d) { return d.code == code; });
    if (!found) diag.emit_human(file, std::cerr);
    check(found, (std::string("expected diagnostic ") + code).c_str());
}

void expect_hardening_error(const std::string& fixture, std::string_view code,
                            std::initializer_list<std::string_view> sites = {}) {
    keel::DiagEngine diagnostics;
    keel::driver::LoadedProgram program;
    const auto source = std::filesystem::path(KEELC_FIXTURE_DIR) / "stage1_conformance" /
        ("v1_hardening_s0_" + fixture + ".keel");
    check(keel::driver::ModuleLoader(diagnostics).load(source.string(), program),
          (fixture + " parses and loads").c_str());
    if (!diagnostics.has_errors())
        (void)keel::sema::Checker(program.ast, diagnostics).check(program.merged_file);
    check(std::ranges::any_of(diagnostics.diagnostics(), [&](const auto& item) { return item.code == code; }),
          (fixture + " diagnoses " + std::string(code)).c_str());
    for (const auto site : sites) {
        const bool diagnosed = std::ranges::any_of(diagnostics.diagnostics(), [&](const auto& item) {
            if (item.code != code) return false;
            const auto location = program.locate(item.span);
            return location.source && std::filesystem::path(location.source->path()).filename() == source.filename() &&
                location.source->line_text(location.source->line_col(location.span.offset).line).contains(site);
        });
        check(diagnosed, (fixture + " diagnoses " + std::string(code) + " at " + std::string(site)).c_str());
    }
}

void test_native_select() {
    expect_compile_error("E0850", "fn f() { select {} }");
    expect_compile_error("E0851", "fn f() { select { recv(true) => void } }");
    expect_compile_error("E0852", "fn f() { select { send(false, true) => void } }");
    expect_compile_error("E0853", "fn f() { select { tick(false) => void } }");
    expect_compile_error("E0854", "fn f() { select { tick(0) => 0, canceled => false } }");

    TestSources sources("native_select");
    const auto path = sources.put("select.keel", R"(
import std.sync

fn pick(ch: Channel) -> i64 {
    return select {
        value = recv(ch) => { value catch error {
            match error { SyncErr.Closed => 17, _ => 23 }
        } },
        tick(0) => 31,
        canceled => 37,
    }
}

fn main() {
    let ch = Channel.create(1)
    assert_eq(select { send(ch, 42) => 1, tick(0) => 2 }, 1)
    assert_eq(pick(ch), 42)
    ch.close()
    assert_eq(pick(ch), 17)
    ch.destroy()
    assert_eq(select { tick(0) => 1, tick(0) => 2 }, 1)
}
)");
    keel::DiagEngine diag;
    keel::driver::LoadedProgram program;
    keel::driver::ModuleLoader loader(diag);
    (void)loader.load(path, program);
    auto checked = keel::sema::Checker(program.ast, diag).check(program.merged_file);
    if (diag.has_errors() && !program.sources.empty()) diag.emit_human(*program.sources.front(), std::cerr);
    check(!diag.has_errors(), "native select parses and checks with std.sync.Channel");
    if (diag.has_errors()) return;

    const auto ir = keel::ir::Lowerer(program.ast, checked).lower(program.merged_file);
    keel::codegen::LlvmBackend backend;
    std::string llvm, error;
    const auto emitted = backend.emit_llvm_ir(ir, llvm, error);
    if (!emitted) std::cerr << error << "\n";
    check(emitted, "native select emits verified LLVM IR");
    for (const auto* name : {"create", "set_recv", "set_send", "set_tick", "set_canceled",
                             "wait", "status", "value", "destroy"}) {
        check(llvm.find(std::string("@keel_abi_select_") + name + "(") != std::string::npos,
              "native select uses the locked scalar ABI");
    }
}

void test_capturing_spawn() {
    TestSources sources("capturing_spawn");
    const auto source = sources.put("spawn.keel", R"(
import std.task
import std.sync
import std.mem

struct Report { base: i64, extra: i64 }
extern "C" fn keel_mem_has_scoped_arena() -> bool

fn report(ch: Channel, value: i64) {
    match ch.send(value) { .Ok(_) => void, .Err(_) => assert_eq(0, 1) }
}

fn collect(ch: Channel) -> i64 {
    return ch.recv() catch { -1 }
}

fn no_arguments() { println("function reference") }

fn keel_vthread_entry(entry: i64, arg: i64) {
    assert_eq(entry, 7)
    assert_eq(arg, 8)
}

fn main() {
    let mgr = TaskMgr.local(1)
    let ch = Channel.create(2)
    let mut value = 39
    let record = Report { base: 10, extra: 32 }
    match mgr.spawn(move || {
        value += 3
        defer { report(ch, value) }
        assert_eq(record.base + record.extra, 42)
        return
    }) { .Ok(_) => void, .Err(_) => assert_eq(0, 1) }
    value = 90
    match mgr.spawn(move || { report(ch, value) }) {
        .Ok(_) => assert_eq(0, 1),
        .Err(SpawnErr.Overloaded) => void,
        .Err(_) => assert_eq(0, 2),
    }
    assert_eq(if mgr.join(0) { 1 } else { 0 }, 1)
    assert_eq(collect(ch), 42)
    assert_eq(value, 90)

    let scope = TaskScope.create(mgr, 0)
    let offset = 12
    match scope.spawn(move || {
        let local = 30
        report(ch, local + offset)
    }) { .Ok(_) => void, .Err(_) => assert_eq(0, 1) }
    assert_eq(if mgr.join(0) { 1 } else { 0 }, 1)
    assert_eq(scope.join(), 0)
    assert_eq(collect(ch), 42)
    match scope.spawn(move || { report(ch, offset) }) {
        .Ok(_) => assert_eq(0, 1),
        .Err(SpawnErr.ShuttingDown) => void,
        .Err(_) => assert_eq(0, 2),
    }
    scope.destroy()
    let legacy = TaskScope.create(mgr, 0)
    match legacy.spawn(7, 8) { .Ok(_) => void, .Err(_) => assert_eq(0, 1) }
    assert_eq(if mgr.join(0) { 1 } else { 0 }, 1)
    assert_eq(legacy.join(), 0)
    legacy.destroy()
    match mgr.spawn(|| { println("no captures") }) { .Ok(_) => void, .Err(_) => assert_eq(0, 1) }
    assert_eq(if mgr.join(0) { 1 } else { 0 }, 1)
    match mgr.spawn(no_arguments) { .Ok(_) => void, .Err(_) => assert_eq(0, 1) }
    assert_eq(if mgr.join(0) { 1 } else { 0 }, 1)
    match mgr.spawn(7, 8) { .Ok(_) => void, .Err(_) => assert_eq(0, 1) }
    assert_eq(if mgr.join(0) { 1 } else { 0 }, 1)
    let temporary = ArenaMgr.create(65536)
    with (mem: temporary) {
        match mgr.spawn(|| {
            assert_eq(if unsafe { keel_mem_has_scoped_arena() } { 1 } else { 0 }, 0)
            let heap = new Report { base: 29, extra: 13 }
            assert_eq(heap.base + heap.extra, 42)
        }) { .Ok(_) => void, .Err(_) => assert_eq(0, 1) }
        assert_eq(if unsafe { keel_mem_has_scoped_arena() } { 1 } else { 0 }, 1)
    }
    temporary.destroy()
    assert_eq(if mgr.join(0) { 1 } else { 0 }, 1)
    ch.destroy()
    mgr.destroy()
}
)");
    int status = -1;
    const auto output = compile_and_run_keel(source, "capturing_spawn", status);
    check(status == 0 && output == "no captures\nfunction reference\n",
          "native closure captures by value and both spawn forms preserve admission and legacy calls");

    const auto invalid = sources.put("invalid.keel", R"(
import std.task
import std.mem
@view
struct View { n: i64 }
struct Data { n: i64 }
struct ManagerHolder { arena: ArenaMgr }
fn allocate() -> ref Data { new Data { n: 1 } }
fn bad(mgr: TaskMgr, view: View) {
    let arena = ArenaMgr.create(65536)
    let data = new (arena) Data { n: 1 }
    let holder = new ManagerHolder { arena: arena }
    match mgr.spawn(move || { print_i64(view.n) }) { .Ok(_) => void, .Err(_) => void }
    match mgr.spawn(move || { print_i64(data.n) }) { .Ok(_) => void, .Err(_) => void }
    match mgr.spawn(move || { arena.destroy() }) { .Ok(_) => void, .Err(_) => void }
    match mgr.spawn(move || { holder.arena.destroy() }) { .Ok(_) => void, .Err(_) => void }
    with (mem: arena) {
        let message = "request" + " arena"
        let indirect = allocate()
        match mgr.spawn(move || { println(message) }) { .Ok(_) => void, .Err(_) => void }
        match mgr.spawn(move || { print_i64(indirect.n) }) { .Ok(_) => void, .Err(_) => void }
    }
    let n = 42
    match mgr.spawn(|| { print_i64(n) }) { .Ok(_) => void, .Err(_) => void }
    arena.destroy()
}
)");
    keel::DiagEngine diagnostics;
    keel::driver::LoadedProgram program;
    keel::driver::ModuleLoader loader(diagnostics);
    const auto loaded = loader.load(invalid, program);
    check(loaded, "invalid spawn program parses");
    (void)keel::sema::Checker(program.ast, diagnostics).check(program.merged_file);
    const auto count = [&](std::string_view code) {
        return std::ranges::count(diagnostics.diagnostics(), code, &keel::Diagnostic::code);
    };
    check(count("E0712") == 1 && count("E0707") == 5 && count("E0202") == 1,
          "spawn rejects borrowed views, arenas and their allocations, and capturing without move");
}

void test_kir_spawn_closure() {
    run_kir_v2("spawn_closure", R"(KIR 2
EXT keel_vthread_local_create i64 i64
EXT keel_vthread_join i64 i64 i64
EXT keel_vthread_scope_create i64 i64 i64
EXT keel_vthread_scope_join i64 i64
EXT keel_vthread_scope_destroy void i64
EXT keel_vthread_destroy void i64
FN task void arg:i64
EXPR (call print_i64 (BOX_LOAD i64 (var arg)))
EXPR (BOX_FREE (var arg))
ENDFN
FN scoped i32 cancel:i64 arg:i64 out:i64
EXPR (call task (var arg))
RET (scalar i32 0)
ENDFN
FN main i64
LET mgr i64 (call keel_vthread_local_create (int 2))
LET scope i64 (call keel_vthread_scope_create (var mgr) (int 0))
LET first i64 (BOX_ALLOC (int 42))
LET second i64 (BOX_ALLOC (int 43))
EXPR (call assert_eq (SPAWN_CLOSURE (var mgr) task (var first)) (int 0))
EXPR (call assert_eq (call keel_vthread_join (var mgr) (int 0)) (int 1))
EXPR (call assert_eq (SCOPE_SPAWN_CLOSURE (var scope) scoped (var second)) (int 0))
EXPR (call assert_eq (call keel_vthread_join (var mgr) (int 0)) (int 1))
EXPR (call assert_eq (call keel_vthread_scope_join (var scope)) (int 0))
EXPR (call keel_vthread_scope_destroy (var scope))
EXPR (call keel_vthread_destroy (var mgr))
RET (int 0)
ENDFN
)", "42\n43\n");
}

void test_generic_channels() {
    TestSources sources("generic_channels");
    const auto direct = sources.put("direct.keel", R"(
import std.sync

struct Small { first: i32, second: u16 }
struct Data { value: i64 }

fn main() {
    let legacy: Channel = Channel[i64].create(2)
    defer legacy.destroy()
    legacy.send(-42) catch { assert_eq(0, 1) }
    assert_eq(legacy.try_recv() ?? 0, -42)

    let bits = Channel[bool].create(1)
    defer bits.destroy()
    bits.send(true) catch { assert_eq(0, 1) }
    assert_eq(if bits.try_recv() ?? false { 1 } else { 0 }, 1)

    let numbers = Channel[f64].create(1)
    defer numbers.destroy()
    numbers.send(-1.5) catch { assert_eq(0, 1) }
    assert_eq(if (numbers.try_recv() ?? 0.0) == -1.5 { 1 } else { 0 }, 1)

    let small = Channel[Small].create(1)
    defer small.destroy()
    small.send(Small { first: -7, second: 49 }) catch { assert_eq(0, 1) }
    let item = small.try_recv() ?? Small { first: 0, second: 0 }
    assert_eq((item.first as i64) + (item.second as i64), 42)

    let references = Channel[ref Data].create(1)
    defer references.destroy()
    let data = new Data { value: 42 }
    references.send(data) catch { assert_eq(0, 1) }
    let received = references.try_recv() ?? data
    assert_eq(received.value, 42)
}
)");
    int status = -1;
    (void)compile_and_run_keel(direct, "channel_direct", status);
    check(status == 0, "direct channels round-trip scalar, pointer and small aggregate payloads");
    keel::DiagEngine diagnostics;
    keel::driver::LoadedProgram program;
    keel::driver::ModuleLoader loader(diagnostics);
    check(loader.load(direct, program), "direct channel program loads");
    const auto checked = keel::sema::Checker(program.ast, diagnostics).check(program.merged_file);
    if (!diagnostics.has_errors()) {
        const auto ir = keel::ir::Lowerer(program.ast, checked).lower(program.merged_file);
        keel::codegen::LlvmBackend backend;
        std::string llvm, error;
        const auto emitted = backend.emit_llvm_ir(ir, llvm, error);
        check(emitted && llvm.find("call ptr @malloc(") == std::string::npos,
              "direct channel payloads must not allocate a box");
    }

    const auto boxed = sources.put("boxed.keel", R"(
import std.sync
import std.task

struct Large { first: i64, second: i64, name: String }

fn value(item: Large) -> i64 { return item.first + item.second }

fn receive[T](channel: Channel[T]) -> Result[T, SyncErr] {
    return channel.recv()
}

fn main() {
    let fallback = Large { first: 0, second: 0, name: "" }
    let queue = Channel[Large].create(2)
    let spare = Channel[Large].create(1)
    let text = Channel[String].create(1)
    let manager = TaskMgr.isolated(1, 1)
    defer queue.destroy()
    defer spare.destroy()
    defer text.destroy()
    defer manager.destroy()

    let record = Large { first: 20, second: 22, name: "boxed" }
    manager.spawn(move || {
        queue.send(record) catch { assert_eq(0, 1) }
    }) catch { assert_eq(0, 1) }
    let first = receive[Large](queue) catch { fallback }
    assert_eq(value(first), 42)
    assert_eq(if first.name == "boxed" { 1 } else { 0 }, 1)
    assert_eq(if manager.join(0) { 1 } else { 0 }, 1)

    assert_eq(sizeof[String](), 24)
    text.send("hello") catch { assert_eq(0, 1) }
    assert_eq(if (text.recv() catch { "" }) == "hello" { 1 } else { 0 }, 1)
    assert_eq(if (text.try_recv() ?? "") == "" { 1 } else { 0 }, 1)
    text.send("select") catch { assert_eq(0, 1) }
    assert_eq(select {
        received = recv(queue) => { value(received catch { fallback }) },
        received = recv(text) => { if (received catch { "" }) == "select" { 7 } else { -1 } },
        send(spare, record) => -2,
    }, 7)
    assert_eq(match spare.try_recv() { .None => 1, _ => 0 }, 1)
    assert_eq(select { send(queue, record) => 9 }, 9)
    assert_eq(value(queue.try_recv() ?? fallback), 42)
    queue.send(record) catch { assert_eq(0, 1) }
    select { recv(queue) => {} }

    queue.send(record) catch { assert_eq(0, 1) }
    queue.close()
    assert_eq(match queue.send(record) { .Err(SyncErr.Closed) => 1, _ => 0 }, 1)
    assert_eq(value(queue.recv() catch { fallback }), 42)
    assert_eq(select { out = recv(queue) => {
        match out { .Err(SyncErr.Closed) => 1, _ => 0 }
    } }, 1)
    spare.send(record) catch { assert_eq(0, 1) }
}
)");
    status = -1;
    (void)compile_and_run_keel(boxed, "channel_boxed", status);
    check(status == 0, "boxed channels transfer across tasks and clean up failed and unselected sends");
}

void test_kir_channel_slots() {
    run_kir_v2("channel_slots", R"(KIR 2
STRUCT Small first:i32 second:i32
STRUCT Large first:i64 second:i64
FN main i64
LET small Small (struct Small first=(scalar i32 -7) second=(scalar i32 49))
LET direct i64 (CHANNEL_PACK Small (var small))
LET decoded Small (CHANNEL_UNPACK Small (var direct))
EXPR (call assert_eq (cast i64 (field (var decoded) first 0)) (int -7))
EXPR (call assert_eq (cast i64 (field (var decoded) second 1)) (int 49))
LET large Large (struct Large first=(int 20) second=(int 22))
LET boxed i64 (CHANNEL_PACK Large (var large))
LET unboxed Large (CHANNEL_UNPACK Large (var boxed))
EXPR (call assert_eq (bin + (field (var unboxed) first 0) (field (var unboxed) second 1)) (int 42))
EXPR (CHANNEL_DISCARD Large (CHANNEL_PACK Large (var large)))
EXPR (CHANNEL_DISCARD Small (var direct))
LET text i64 (CHANNEL_PACK String (str "boxed string"))
EXPR (call println (CHANNEL_UNPACK String (var text)))
RET (int 0)
ENDFN
)", "boxed string\n", true);
}

void test_restricted_const_generics() {
    expect_compile_error("E0870", "struct A[const N: f64] { n: i64 }");
    expect_compile_error("E0871", "fn f(x: [2 + 1]i64) {}");
    expect_compile_error("E0871", "struct Bad[const N: usize] { data: [N + 1]i64 }");
    expect_compile_error("E0871", "fn f[const N: usize]() {}; fn g() { f[1 + 2]() }");
    expect_compile_error("E0872", "fn f[const N: usize]() {}; fn g(n: usize) { f[n]() }");
    expect_compile_error("E0872", "const N: bool = true; fn f(x: [N]i64) {}");
    expect_compile_error("E0873", "fn f(x: [-1]i64) {}");
    expect_compile_error("E0873", "fn f(x: [18446744073709551616]i64) {}");
    expect_compile_error("E0874", R"(
fn same[const N: usize](a: [N]i64, b: [N]i64) {}
fn f(a: [4]i64, b: [5]i64) { same(a, b) }
)");
    expect_compile_error("E0875", R"(
fn pick[const N: usize](x: i64) -> i64 { x }
fn id(x: i64) -> i64 { x }
fn f() { let pick: [1]fn(i64) -> i64 = [id]; let x = pick[0](1) }
)");
    TestSources sources("const_generics");
    const auto path = sources.put("const.keel", R"(
const FOUR: usize = 4
struct FixedBuf[T, const N: usize] {
    data: [N]T,
}
fn head[T, const N: usize](values: [N]T) -> T {
    return values[0]
}
fn size[const N: usize](x: i64) -> i64 {
    return (N as i64) + x
}
fn array_size[const N: usize]() -> i64 {
    return sizeof[[N]i64]()
}
fn increment(x: i64) -> i64 {
    return x + 1
}
fn main() {
    let mut a: [4]i64 = [7, 8, 9, 10]
    a[0] = 42
    let fixed: FixedBuf[i64, FOUR] = FixedBuf[i64, 4] { data: a }
    assert_eq(head(fixed.data), 42)
    assert_eq(head[i64, FOUR]([1, 2, 3, 4]), 1)
    let table: [1]fn(i64) -> i64 = [increment]
    let i = 0
    assert_eq(table[i](41), 42)
    assert_eq(size[FOUR](38), size[4](38))
    assert_eq(size[5](37), 42)
    assert_eq(array_size[4](), 32)
    assert_eq(array_size[5](), 40)
    assert_eq(sizeof[FixedBuf[i64, FOUR]](), 32)
    assert_eq(a.len, 4)
}
)");
    int status = -1;
    (void)compile_and_run_keel(path, "const_generics", status);
    check(status == 0, "fixed arrays and deduced and explicit const specializations run");

    const auto metadata = [](const std::string& arg) {
        keel::SourceFile source("const-api.keel", R"(
package const_api
const FOUR: usize = 4
pub struct FixedBuf[T, const N: usize] { pub data: [N]T }
pub type Four = FixedBuf[i64, )" + arg + "]\n");
        keel::DiagEngine diagnostics;
        const auto tokens = keel::Lexer(source, diagnostics).tokenize();
        keel::AstContext ast;
        auto program = keel::Parser(source, tokens, ast, diagnostics).parse_file();
        auto checked = keel::sema::Checker(ast, diagnostics).check(program);
        if (diagnostics.has_errors()) diagnostics.emit_human(source, std::cerr);
        check(!diagnostics.has_errors(), "const generic metadata producer compiles");
        return keel::sema::BmetaEmitter::emit(program, ast, checked).canonical_json;
    };
    const auto named = metadata("FOUR");
    check(named == metadata("4"), "equivalent const scalars produce identical .bmeta");
    keel::sema::BmetaSummary summary;
    std::string error;
    check(keel::sema::BmetaReader::parse(named, summary, error), "const metadata parses");
    keel::AstContext imported;
    keel::FileAst file;
    keel::DiagEngine diagnostics;
    check(keel::sema::BmetaReader::import(summary, imported, file, diagnostics), "const metadata imports");
    auto checked = keel::sema::Checker(imported, diagnostics).check(file);
    const auto alias = checked.symbols.lookup_type("const_api.Four");
    check(!diagnostics.has_errors() && alias && checked.types.mangle(*alias) == "FixedBuf__i64__Const_usize_4",
          "import recovers the canonical scalar-keyed specialization");
}

void test_dynamic_trait_contract() {
    expect_compile_error("E0880", R"(
trait Draw { fn draw(self) -> i64 }
struct Widget { n: i64 }
fn f(w: Widget) { let d: dyn Draw = w }
)");
    expect_compile_error("E0880", R"(
trait Draw { fn draw(self) -> i64 }
struct Widget { n: i64 }
impl Draw for Widget { fn draw(self) -> i64 { 1 } }
impl Draw for Widget { fn draw(self) -> i64 { 2 } }
fn f(w: Widget) { let d: dyn Draw = w }
)");
    expect_compile_error("E0881", R"(
trait Base { fn base(self) -> i64 }
trait Draw: Base { fn draw(self) -> i64 }
struct Widget { n: i64 }
impl Draw for Widget { fn draw(self) -> i64 { 1 } }
fn f(w: Widget) { let d: dyn Draw = w }
)");
    expect_compile_error("E0882", "trait Iter { type Item; fn next(self) -> Option[Self.Item] }; fn f(x: dyn Iter) {}");
    expect_compile_error("E0883", "trait Iter { type Item; fn next(self) -> Self.Wrong }; fn f(x: dyn Iter[Item = i64]) {}");
    expect_compile_error("E0883", R"(
trait Iter { type Item; fn next(self) -> Self.Item }
struct X { n: i64 }
impl Iter for X { type Item = i64; fn next(self) -> i64 { self.n } }
fn f(x: X) { let d: dyn Iter[Item = String] = x }
)");
    for (const auto* method : {"fn static_method() -> i64", "fn moved(move self) -> i64",
                               "fn generic[T](self, arg: T) -> i64", "fn copied(self) -> Option[Self]",
                               "fn argument(self, other: ref Self) -> i64"}) {
        expect_compile_error("E0884", std::string("trait Unsafe { ") + method + " }; fn f(x: dyn Unsafe) {}");
    }
    expect_compile_error("E0885", "trait Marker {}; fn f(x: dyn Marker) {}");
    expect_compile_error("E0886", "trait Mutable { fn mutate(mut self) }; fn f(x: dyn Mutable) { x.mutate() }");
    for (const auto* effect : {"no_suspend", "no_alloc", "pure"}) {
        expect_compile_error("E0886", std::string("trait Work { fn work(self) }; @") + effect +
            " fn f(x: dyn Work) { x.work() }");
    }
    TestSources sources("dyn_traits");
    const auto path = sources.put("dynamic.keel", R"(
trait Stable {
    fn marker(self) -> i64
}

trait Counter: Stable {
    type Item
    @no_suspend
    @no_alloc
    fn current(self) -> Self.Item
    fn step(mut self, by: Item) -> Self.Item
}

struct IntCounter { n: i64 }

impl Stable for IntCounter {
    fn marker(self) -> i64 { 7 }
}

impl Counter for IntCounter {
    type Item = i64
    @no_suspend
    @no_alloc
    fn current(self) -> i64 { self.n }
    fn step(mut self, by: i64) -> i64 {
        self.n += by
        self.n
    }
}

@no_suspend
@no_alloc
fn read(d: dyn Counter[Item = i64]) -> i64 {
    d.current()
}

fn boxed() -> dyn Counter[Item = i64] {
    return IntCounter { n: 37 }
}

fn main() {
    assert_eq(sizeof[dyn Counter[Item = i64]](), 16)
    assert_eq(sizeof[Option[dyn Counter[Item = i64]]](), 16)
    let mut d = boxed()
    assert_eq(d.step(5), 42)
    assert_eq(read(d), 42)
    let present: Option[dyn Counter[Item = i64]] = Some(IntCounter { n: 42 })
    assert_eq(match present {
        Some(value) => read(value),
        None => 0,
    }, 42)
    let missing: Option[dyn Counter[Item = i64]] = None
    assert_eq(match missing {
        Some(value) => read(value),
        None => 12,
    }, 12)
    let choose = missing ?? d
    assert_eq(read(choose), 42)
}
)");
    int status = -1;
    (void)compile_and_run_keel(path, "dynamic_traits", status);
    check(status == 0, "dyn traits dispatch through concrete erased signatures and Option uses the vtable niche");
}

void test_dynamic_trait_metadata() {
    const keel::SourceFile source("dyn-api.keel", R"(
package dyn_api
pub trait Parent { fn parent(self) -> bool }
pub trait Reader: Parent {
    @no_alloc
    fn size(self) -> i64
    type Item
    @no_suspend
    @no_alloc
    fn read(mut self, n: i64) -> Option[Self.Item]
}
pub type View = dyn Reader[Item = i64]
pub fn get(mut source: View) -> Option[i64] { source.read(1) }
)");
    keel::DiagEngine diagnostics;
    auto tokens = keel::Lexer(source, diagnostics).tokenize();
    keel::AstContext ast;
    const auto file = keel::Parser(source, tokens, ast, diagnostics).parse_file();
    const auto checked = keel::sema::Checker(ast, diagnostics).check(file);
    if (diagnostics.has_errors()) diagnostics.emit_human(source, std::cerr);
    check(!diagnostics.has_errors(), "dynamic API produces valid semantics");
    const auto metadata = keel::sema::BmetaEmitter::emit(file, ast, checked);
    check(metadata.canonical_json == keel::sema::BmetaEmitter::emit(file, ast, checked).canonical_json,
          "dynamic metadata exports deterministically");
    keel::sema::BmetaSummary parsed;
    std::string error;
    check(keel::sema::BmetaReader::parse(metadata.canonical_json, parsed, error), "dynamic metadata parses");
    if (parsed.dynamic_contracts.size() != 1 || parsed.dynamic_contracts.front().slots.size() != 2) {
        check(false, "metadata exports the two normalized dynamic slots");
        return;
    }
    const auto& contract = parsed.dynamic_contracts.front();
    const auto& slot = contract.slots[1];
    check(contract.type == "dyn dyn_api.Reader[Item=i64]" && slot.name == "read" &&
              slot.ret_type == "Option[i64]" && slot.param_mut.front() &&
              slot.effect_mask == (keel::NoSuspend | keel::NoAlloc),
          "metadata preserves binding, receiver, slot ordering, and effects");

    const auto verify = [](const keel::sema::BmetaSummary& summary, bool compatible) {
        keel::DiagEngine diagnostics;
        keel::AstContext ast;
        keel::FileAst file;
        check(keel::sema::BmetaReader::import(summary, ast, file, diagnostics),
              "well-formed dynamic slot records import");
        (void)keel::sema::Checker(ast, diagnostics).check(file);
        const auto mismatch = std::ranges::any_of(diagnostics.diagnostics(), [](const auto& diagnostic) {
            return diagnostic.code == "E0891";
        });
        check(compatible ? !diagnostics.has_errors() : mismatch,
              "import checks normalized slot signatures and effects against the trait");
    };
    verify(parsed, true);
    parsed.dynamic_contracts.front().slots[1].effect_mask = 0;
    verify(parsed, false);
}

void test_wave1_metadata() {
    const auto extract = [](const std::string& source) {
        const keel::SourceFile file("api.keel", source);
        keel::DiagEngine diag;
        auto tokens = keel::Lexer(file, diag).tokenize();
        keel::AstContext ast;
        auto program = keel::Parser(file, tokens, ast, diag).parse_file();
        const auto checked = keel::sema::Checker(ast, diag).check(program);
        if (diag.has_errors()) diag.emit_human(file, std::cerr);
        check(!diag.has_errors(), "metadata API compiles");
        return keel::sema::BmetaEmitter::emit(program, ast, checked);
    };
    const std::string source = R"(
package api
@unique
pub struct Ticket { pub id: i64 }
pub struct Box { pub ticket: Ticket }
@view
pub struct Window { pub id: i64 }
pub trait Source {
    type Item
    @no_suspend
    fn read(self) -> Self.Item
}
impl Source for Box {
    type Item = i64
    @no_suspend
    fn read(self) -> i64 { return self.ticket.id }
}
pub const Z: Key[i64] = Key[i64] {}
pub const A: Key[i64] = Key[i64] {}
@pure
@no_suspend
pub fn strong(callback: @no_alloc fn(i64) -> i64) -> i64 { return 1 }
pub fn weak() -> i64 { return 2 }
)";
    const auto original = extract(source);
    check(original.canonical_json == extract("// comment\n" + source).canonical_json,
          "comments and source locations do not affect canonical package metadata");
    keel::sema::BmetaSummary read;
    std::string error;
    check(keel::sema::BmetaReader::parse(original.canonical_json, read, error), "extended .bmeta round-trips");
    check(read.pub_fns.size() == 2 && read.pub_fns[0].effect_mask == (keel::NoSuspend | keel::Pure) &&
          read.pub_fns[0].param_types == std::vector<std::string>{"@no_alloc fn(i64)->i64"},
          "metadata preserves effect masks and nested function parameters");
    check(read.traits.size() == 1 && read.traits[0].methods[0].effect_mask == keel::NoSuspend &&
          read.traits[0].methods[0].param_types == std::vector<std::string>{"Self"} &&
          read.impls.size() == 1 && read.impls[0].trait == "api.Source" && read.impls[0].receiver == "api.Box",
          "metadata preserves trait method effects and qualified implementation heads");
    check(read.nominals.size() == 3 && read.nominals[0].owner == "api" && read.nominals[0].is_unique &&
          read.nominals[2].is_view, "metadata preserves nominal owners and derived properties");
    check(read.keys.size() == 2 && read.keys[0].name == "A" && read.keys[0].payload == "i64" &&
          read.keys[0].nominal_id != read.keys[1].nominal_id, "metadata keys sort by name and retain distinct IDs");

    keel::sema::BmetaSummary legacy;
    check(keel::sema::BmetaReader::parse(R"({
        "fingerprint": "abcdef", "summary": {"package": "old", "fns": [
            {"name": "sum", "pure": true, "params": ["i64", "i64"], "ret": "i64"}
        ]}}
    )", legacy, error), "legacy .bmeta accepts whitespace and original function contracts");
    check(legacy.pub_fns.size() == 1 && legacy.pub_fns[0].effect_mask == keel::Pure &&
          legacy.pub_fns[0].param_types.size() == 2, "legacy effects and parameter arrays are decoded");
    check(!keel::sema::BmetaReader::parse("{", legacy, error), "truncated metadata is rejected");

    namespace fs = std::filesystem;
    const auto folder = fs::current_path() / ".keelc_test_packages";
    fs::create_directories(folder);
    std::ofstream(folder / "api.bmeta") << original.canonical_json;
    std::ofstream(folder / "duplicate.bmeta") << R"({
        "fingerprint":"1","summary":{"package":"duplicate","impls":[
            {"trait":"api.Source","type":"api.Box"}
        ]}}
    )";
    const auto diagnose = [&](std::string source, const std::string& expected) {
        const auto path = folder / "consumer.keel";
        std::ofstream(path) << source;
        keel::DiagEngine diag;
        keel::driver::LoadedProgram loaded;
        keel::driver::ModuleLoader loader(diag);
        (void)loader.load(path.string(), loaded);
        keel::sema::Checker checker(loaded.ast, diag);
        for (const auto& head : loaded.imported_impls) checker.register_external_impl(head);
        const auto checked = checker.check(loaded.merged_file);
        if (expected.empty()) {
            check(!diag.has_errors(), ".bmeta-only imports provide effects, types and key bindings");
            check(checked.global_keys.contains("api.A") &&
                  checked.types.key(checked.global_keys.at("api.A"))->nominal_id == read.keys[0].nominal_id,
                  "import uses the serialized key ID");
        } else {
            const auto found = std::ranges::any_of(diag.diagnostics(), [&](const auto& d) { return d.code == expected; });
            check(found, ("metadata import must diagnose " + expected).c_str());
        }
    };
    diagnose(R"(
package client
import api
@no_alloc
fn pass(i: i64) -> i64 { return i }
@no_suspend
fn call() -> i64 { return strong(pass) }
fn inject() -> i64 { return with (A: 1) { context.get(A) ?? 0 } }
)", "");
    diagnose("package client; import api; @no_suspend fn call() -> i64 { return weak() }", "E0220");
    diagnose("package client; import api; type Alias = Box; impl Source for Alias {}", "E0720");
    diagnose("package api; import api; impl Source for Box {}", "E0721");
    diagnose("package client; import api; import duplicate; fn main() {}", "E0721");
    std::ofstream(folder / "generic.bmeta") << R"({
        "fingerprint":"2","summary":{"package":"generic","impls":[
            {"trait":"api.Source","type":"api.Box[$0]"}
        ]}}
    )";
    std::ofstream(folder / "concrete.bmeta") << R"({
        "fingerprint":"3","summary":{"package":"concrete","impls":[
            {"trait":"api.Source","type":"api.Box[i64]"}
        ]}}
    )";
    diagnose("package client; import generic; import concrete; fn main() {}", "E0721");
    fs::remove_all(folder);
}

void test_wave1_trait_completeness() {
    expect_compile_error("E0721", R"(
package p
struct T {}
type Alias = T
trait Show { fn show(self) }
impl Show for T { fn show(self) {} }
impl Show for Alias { fn show(self) {} }
)");
    expect_compile_error("E0722", "struct T {}; trait Iter { type Item }; impl Iter for T {}");
    expect_compile_error("E0723", "struct T {}; trait Show { fn show(self) }; impl Show for T {}");
    expect_compile_error("E0724", "struct T {}; trait Iter { type Item }; impl Iter for T { type Item = void }");
    expect_compile_error("E0724", R"(
struct T {}
trait Mark {}
trait Iter { type Item: Mark }
impl Iter for T { type Item = i64 }
)");
    expect_compile_error("E0724", R"(
struct T {}
trait Show {
    @no_suspend
    @pure
    fn show(self, value: i64) -> i64
}
impl Show for T {
    @pure
    fn show(self, value: i64) -> i64 { return value }
}
)");
    expect_compile_error("E0724", R"(
struct T {}
trait Show { fn show(self, value: bool) -> i64 }
impl Show for T { fn show(self, value: i64) -> i64 { return value } }
)");

    namespace fs = std::filesystem;
    const auto path = fs::current_path() / ".keelc_test_traits.keel";
    {
        std::ofstream source(path);
        source << R"(
package wave.traits
struct Entry { n: i64 }
trait Iterate {
    type Item
    @no_suspend
    fn next(self) -> Self.Item
    @pure
    fn offset(self, by: i64) -> i64
}
impl Iterate for Entry {
    type Item = i64
    @no_suspend
    @no_alloc
    fn next(self) -> Self.Item { return self.n }
    @pure
    @no_suspend
    fn offset(self, by: i64) -> i64 { return self.n + by }
}
@pure
fn abstract(entry: dyn Iterate[Item = i64]) -> i64 { return entry.offset(2) }
fn main() -> i64 {
    let entry = Entry { n: 40 }
    assert_eq(entry.next(), 40)
    assert_eq(abstract(entry), 42)
    println("coherent traits")
    return 0
}
)";
    }
    int status = -1;
    const auto output = compile_and_run_keel(path.string(), "wave1_traits", status);
    fs::remove(path);
    check(status == 0 && output == "coherent traits\n", "trait associated types and strengthened effects run natively");
}

void test_wave1_generic_trait_heads() {
    expect_compile_error("E0721", R"(
package coherence
struct Pair[A, B] {}
trait Check {}
impl[T] Check for Pair[T, T] {}
impl Check for Pair[i64, i64] {}
)");
    expect_compile_error("E0721", R"(
package coherence
struct Box[T] {}
trait Check {}
impl[T] Check for Box[Option[T]] {}
impl Check for Box[Option[i64]] {}
)");
    expect_compile_error("E0723", R"(
struct Box[T] {}
trait Check { fn check(self) }
impl[T] Check for Box[T] {}
)");

    const TestSources sources("generic_traits");
    const auto path = sources.put("generic_traits.keel", R"(
package coherence
pub struct Box[T] { pub item: T }
pub struct Pair[A, B] {}
pub trait Read {
    type Value
    @no_suspend
    fn read(self) -> Self.Value
}
pub trait Mark {}
impl[T] Read for Box[T] {
    type Value = T
    @no_suspend
    @pure
    fn read(self) -> T { return self.item }
}
impl[T] Mark for Pair[T, T] {}
impl Mark for Pair[i64, bool] {}
fn read_box[T: Read](box: T) -> T.Value { return box.read() }
fn main() -> i64 {
    let a = Box[i64] { item: 42 }
    let b = Box[bool] { item: true }
    assert_eq(read_box(a), 42)
    if !read_box(b) { return 1 }
    println("generic trait heads")
    return 0
}
)");
    int status = -1;
    const auto text = compile_and_run_keel(path, "generic_traits", status);
    check(status == 0 && text == "generic trait heads\n", "independent generic implementations specialize and run");
}

void test_wave1_effect_contracts() {
    expect_compile_error("E0209", "fn work() {}; @pure fn wrapper() { work() }");
    expect_compile_error("E0209", R"(@pure fn wrapper() { println("effect") })");
    for (const auto* slot : {"io", "clock", "rng", "fs", "net"}) {
        expect_compile_error("E0209", std::string("@pure fn wrapper() { let read = context.") + slot + " }");
    }
    expect_compile_error("E0209", "const ID: Key[i64] = Key[i64] {}; @pure fn f() { let n = context.get(ID) }");
    expect_compile_error("E0219", "fn work() {}; @no_alloc fn f() { work() }");
    expect_compile_error("E0219", "struct S { n: i64 }; @no_alloc fn f() { let r = new S { n: 0 } }");
    // Retain `++`: this fixture verifies the retired E0219 diagnostic.
    expect_compile_error("E0219", R"(@no_alloc fn f() { let x = "a" ++ "b" })");
    expect_compile_error("E0220", "fn work() {}; @no_suspend fn f() { work() }");
    // Retain lowercase C ABI: this fixture verifies the no-suspend contract on a legacy extern.
    expect_compile_error("E0220", R"(extern "c" fn work(); @no_suspend fn f() { unsafe { work() } })");
    expect_compile_error("E0886", "trait Work { fn work(self) }; @no_suspend fn f(x: dyn Work) { x.work() }");
    expect_compile_error("E0220", "@no_suspend fn f(work: fn()) { work() }");
    expect_compile_error("E0729", "fn work() {}; fn f() { let cb: @no_suspend fn() = work }");
    expect_compile_error("E0729", "fn work() {}; fn f(cb: @pure fn()) {}; fn outer() { f(work) }");
    expect_compile_error("E0729", "fn work() {}; fn f() -> @no_alloc fn() { return work }");
    expect_compile_error("E0729", R"(
@no_alloc
fn fast() {}
fn slow() {}
fn f() { let mut cb: @no_alloc fn() = fast; cb = slow }
)");

    namespace fs = std::filesystem;
    const auto path = fs::current_path() / ".keelc_test_effects.keel";
    {
        std::ofstream source(path);
        source << R"(
@pure
@no_alloc
@no_suspend
fn plus(n: i64) -> i64 { return n + 1 }
@no_suspend
fn run(callback: @no_suspend fn(i64) -> i64) -> i64 { return callback(41) }
fn main() -> i64 {
    let callback: @no_suspend fn(i64) -> i64 = plus
    let weaker: fn(i64) -> i64 = callback
    assert_eq(run(plus), 42)
    assert_eq(callback(2), 3)
    assert_eq(weaker(10), 11)
    println("effect contracts")
    return 0
}
)";
    }
    int status = -1;
    const auto output = compile_and_run_keel(path.string(), "wave1_effects", status);
    fs::remove(path);
    check(status == 0 && output == "effect contracts\n", "function values preserve callable effect guarantees");
}

void test_wave1_ownership_errors() {
    const std::string resource = R"(
@unique
struct Ticket { n: i64 }
impl Ticket { fn destroy(self) {} }
struct Pair { ticket: Ticket }
enum Payload { Has(Ticket), Empty }
)";
    expect_compile_error("E0709", resource + "fn f() { let h = Ticket { n: 1 } }");
    expect_compile_error("E0709", resource + R"(
fn f() {
    let mut h = Pair { ticket: Ticket { n: 1 } }
    h = Pair { ticket: Ticket { n: 2 } }
}
)");
    expect_compile_error("E0713", resource + "fn f() { let h = Ticket { n: 1 }; let duplicate = h }");
    expect_compile_error("E0713", resource + "fn f() { let h = Payload.Has(Ticket { n: 1 }); let duplicate = h }");
    expect_compile_error("E0714", resource + "fn f() { let h = new Pair { ticket: Ticket { n: 1 } } }");
    expect_compile_error("E0715", resource + "fn f(h: Ticket) { let same = h == h }");
    expect_compile_error("E0715", "struct N { x: f64 }; enum V { N(N) }; fn f(a: V) { let same = a != a }");
    expect_compile_error("E0208", resource + R"(
fn f(flag: bool) {
    let h = Ticket { n: 1 }
    if flag { h.destroy() }
    let code = h.n
}
)");
    expect_compile_error("E0208", resource + R"(
fn f(flag: bool) {
    let h = Ticket { n: 1 }
    while flag { h.destroy() }
}
)");
    expect_compile_error("E0208", resource + R"(
fn f() {
    let h = Ticket { n: 1 }
    defer h.destroy()
    h.destroy()
}
)");

    expect_compile_error("E0709", resource + R"(
fn f() {
    let mut pair = Pair { ticket: Ticket { n: 1 } }
    pair.ticket = Ticket { n: 2 }
    pair.ticket.destroy()
}
)");
    expect_compile_error("E0208", resource + R"(
fn f() {
    let pair = Pair { ticket: Ticket { n: 1 } }
    let ticket = move pair.ticket
    let n = pair.ticket.n
    ticket.destroy()
}
)");

    expect_compile_error("E0713", resource + R"(
enum GenericPayload[T] { Held(T), Empty }
fn f() {
    let original = GenericPayload[Ticket].Held(Ticket { n: 1 })
    let copy = original
}
)");
    expect_compile_error("E0715", R"(
enum Payload[T] { Held(T), Empty }
fn f(x: Payload[f64]) { let same = x == x }
)");

    const std::string fallible = "enum E { Fail }; fn fail() -> Result[i64, E] { return Err(E.Fail) }; ";
    expect_compile_error("E0710", fallible + "fn f() { let pending = fail(); let duplicate = pending }");
    expect_compile_error("E0710", fallible +
        "fn drain(r: Result[i64, E]) { let v = r catch e { 0 } }; fn f() { let pending = fail(); drain(pending) }");
    expect_compile_error("E0711", fallible + "fn f() { fail(); }");
    expect_compile_error("E0711", fallible + "fn f() { let _ = fail() }");
    expect_compile_error("E0711", fallible + "fn f() { let pending = fail() }");
    expect_compile_error("E0711", fallible + R"(
fn f(flag: bool) {
    let pending = fail()
    if flag { return }
    let value = pending catch err { 0 }
}
)");

    const std::string view = "@view struct View { n: i64 }; ";
    expect_compile_error("E0712", view + "fn f() -> View { return View { n: 1 } }");
    expect_compile_error("E0712", view + "fn f() { let v = new View { n: 1 } }");
    expect_compile_error("E0712", view + "struct Stored { v: Option[View] }");
    expect_compile_error("E0712", view + "enum Stored { Held(View) }");
    expect_compile_error("E0712", view + "fn f() -> fn() -> i64 { let v = View { n: 1 }; let cb = || v.n; return cb }");
}

void test_wave1_value_and_ownership_runtime() {
    namespace fs = std::filesystem;
    const auto path = fs::current_path() / ".keelc_test_values.keel";
    {
        std::ofstream source(path);
        source << R"(
struct Leaf { name: String }
struct Record { leaf: Leaf, ref_value: ref mut Leaf }
enum Value[T] { Stored(T), Empty }

@unique
struct Ticket { n: i64 }
impl Ticket { fn destroy(self) { assert_eq(self.n, 1) } }

struct Tickets { first: Ticket, second: Ticket }

enum E { Fail }
fn fallible() -> Result[i64, E] { return Err(E.Fail) }
fn transfer() -> Result[i64, E] { let r = fallible(); return r }
fn propagate() -> Result[i64, E] { return Ok(try fallible()) }
fn observe(move r: Result[i64, E]) -> i64 {
    return match r { Ok(n) => n, Err(e) => 21 }
}

fn main() -> i64 {
    let a: ref mut Leaf = new Leaf { name: "keel" }
    let b: ref mut Leaf = new Leaf { name: "keel" }
    let mut initial = Leaf { name: "ke" + "el" }
    let copied = initial
    initial.name = "other"
    let left = Value[Record].Stored(Record { leaf: copied, ref_value: a })
    let right = Value[Record].Stored(Record { leaf: Leaf { name: "keel" }, ref_value: a })
    let separate = Value[Record].Stored(Record { leaf: copied, ref_value: b })
    if left != right || left == separate || left == Value[Record].Empty || initial == copied { return 1 }
    let ticket = Ticket { n: 1 }
    let owned = move ticket
    defer owned.destroy()
    let mut pair = Tickets { first: Ticket { n: 1 }, second: Ticket { n: 1 } }
    let first = move pair.first
    first.destroy()
    assert_eq(pair.second.n, 1)
    pair.first = Ticket { n: 1 }
    pair.second.destroy()
    pair.first.destroy()
    let pending = transfer()
    assert_eq(observe(pending), 21)
    let other = propagate()
    assert_eq(other catch e { 42 }, 42)
    println("values and ownership")
    return 0
}
)";
    }
    int status = -1;
    const auto output = compile_and_run_keel(path.string(), "wave1_values", status);
    fs::remove(path);
    check(status == 0 && output == "values and ownership\n", "structural equality and linear ownership run natively");
}

void test_modal_activations() {
    const auto fixture_dir = std::filesystem::path(KEELC_FIXTURE_DIR) / "stage1_conformance";
    int status = -1;
    const auto output = compile_and_run_keel((fixture_dir / "v1_p0_s0_modal.keel").string(), "modal", status);
    check(status == 0 && output == "modal islands PASS\n", "modal activations, transfers and early returns execute");
    const auto evacuated = compile_and_run_keel((fixture_dir / "v1_p0_s0_evacuate.keel").string(), "evacuate", status);
    check(status == 0 && evacuated == "modal evacuation PASS\n",
          "nested evacuation preserves data and cold errors after destroying scratch");
    const auto collections = fixture_dir / "v1_hardening_s0_evacuation";
    const auto copied = compile_and_run_keel(collections.string() + ".keel", "collection_evacuation", status);
    std::ifstream expected(collections.string() + ".stdout");
    check(status == 0 && copied == std::string(std::istreambuf_iterator<char>(expected), {}),
          "evacuated map keys and values, set elements and deque entries survive source destruction");
    expect_hardening_error("opaque_evacuation", "E0905");
    expect_hardening_error("read_escape", "E0905");
    expect_hardening_error("array_escape", "E0905");
    expect_hardening_error("collection_escape", "E0905", {"outer.push(s)", "map.insert(1, s)", "return HashMap"});
    expect_hardening_error("spawn_escape", "E0908");
    expect_hardening_error("pinned_override", "E0904", {"island.pin_mut", "island.unpin_mut"});
    const auto projected = compile_and_run_keel((fixture_dir / "v1_p0_s0_mvs.keel").string(), "mvs", status);
    check(status == 0 && projected == "mutable projections and UnsafeCell PASS\n",
          "disjoint borrowed projections write back and shared UnsafeCell aliases observe updates");
    const auto snapshot = compile_and_run_keel((fixture_dir / "v1_p0_s0_enum_snapshot.keel").string(), "snapshot", status);
    check(status == 0 && snapshot == "enum snapshot PASS\n",
          "enum payload bindings survive overwrite of the subject through a managed alias");

    for (const auto& [fixture, code] : std::vector<std::pair<std::string, std::string>>{
             {"e0901", "E0901"}, {"e0902", "E0902"}, {"e0903", "E0903"},
             {"e0904", "E0904"}, {"e0905", "E0905"}, {"e0905_evacuate", "E0905"},
             {"e0905_spawn", "E0905"}, {"e0906", "E0906"},
             {"e0907", "E0907"}, {"e0908_pool", "E0908"}, {"e0908_transfer", "E0908"},
             {"e0908_cell", "E0908"}, {"e0909", "E0909"}}) {
        keel::DiagEngine diagnostics;
        keel::driver::LoadedProgram program;
        const auto source = fixture_dir / ("v1_p0_s0_neg_" + fixture + ".keel");
        if (keel::driver::ModuleLoader(diagnostics).load(source.string(), program))
            (void)keel::sema::Checker(program.ast, diagnostics).check(program.merged_file);
        const auto found = std::ranges::find(diagnostics.diagnostics(), code, &keel::Diagnostic::code);
        check(found != diagnostics.diagnostics().end(), ("modal fixture diagnoses " + code).c_str());
    }
}

void test_modal_reference_storage() {
    expect_compile_error("E0202", "fn f() { let x = None }");
    expect_compile_error("E0901", "struct Node { next: Option[ref Node] }");
    expect_compile_error("E0901", "struct Node { next: [2]ref Node }");
    expect_compile_error("E0901", "struct Box[T] { value: Option[T] }; fn f(box: Box[ref i64]) {}");
    expect_compile_error("E0901", "package x.pg\nstruct Node { next: Option[ref Node] }");
    expect_compile_error("E0901", "package x.redis\nstruct Node { next: Option[ref Node] }");
    expect_compile_error("E0906", "struct Window { elements: []i64 }");
    expect_compile_error("E0906", "struct Window { elements: Option[[]mut i64] }");
    expect_compile_error("E0901", "struct Node { v: i64 }; enum Holder { Hold(ref Node), Empty }");
    expect_compile_error("E0906", "enum Holder { Hold([]i64), Empty }");
    expect_compile_error("E0901", "enum Holder[T] { Hold(T) }; fn f(x: Holder[ref i64]) {}");
    expect_compile_error("E0906", "enum Holder[T] { Hold(T) }; fn f(x: Holder[[]i64]) {}");
    expect_hardening_error("collection_layout", "E0901", {"Vec[ref Node]", "HashMap[i64, ref Node]"});
    expect_hardening_error("collection_layout", "E0906", {"Vec[[]i64]"});
    expect_hardening_error("arena_errors", "E0907",
                           {"Vec[AnyError]", "HashMap[i64, AnyError].new()", "Deque[AnyError]",
                            "HashSet[AnyError]", "new(arena)"});
    expect_compile_error("E0902", R"(
struct Node { n: i64 }
fn bad(source: ref frozen Node) {
    let dest: ref mut Node = source
}
)");
    expect_compile_error("E0902", R"(
struct Node { n: i64 }
struct Root { next: ref mut Node }
fn bad(root: ref Node) { root.next.n = 42 }
)");
    const std::string viewpoints = R"(
struct Leaf { value: i64 }
struct Inner { child: Option[ref mut Leaf] }
enum Item { Item(Inner) }
struct Root { inner: Inner, arr: [1]Inner, item: Item }
fn consume(i: Inner) {}
fn read(r: ref frozen Root) -> ref frozen Root { r }
)";
    expect_compile_error("E0902", viewpoints + R"(
fn bad(cfg: ref frozen Root) {
    let i = { cfg.inner }
    match i.child { Some(leaf) => { leaf.value = 99 }, None => void }
}
)");
    expect_compile_error("E0902", viewpoints + R"(
fn bad(cfg: ref frozen Root, first: bool) -> Inner {
    if first { read(cfg).arr[0] } else { match cfg.item { Item.Item(i) => i } }
}
)");
    expect_compile_error("E0902", viewpoints + R"(
fn bad(cfg: ref frozen Root) { let boxed = new { cfg.inner } }
)");
    expect_compile_error("E0902", viewpoints + R"(
trait Read { fn value(self) -> i64 }
impl Read for Inner { fn value(self) -> i64 { 0 } }
fn bad(cfg: ref frozen Root, fresh: Inner, choose: bool) -> dyn Read {
    if choose { cfg.inner } else { fresh }
}
)");
    expect_compile_error("E0902", viewpoints + R"(
struct WithResult { result: Result[void, Inner] }
fn bad(cfg: ref frozen WithResult) {
    cfg.result catch error { consume(error) }
}
)");
    expect_hardening_error("frozen_view", "E0902");
    expect_hardening_error("outer_view", "E0903");
    expect_hardening_error("index_store", "E0908");
    const TestSources sources("modal_reference_storage");
    const auto path = sources.put("ref.keel", R"(
struct Node { n: i64 }
struct Root { next: Option[ref mut Node] }
@view
struct Window { elements: []mut i64 }
fn query(node: ref Node) -> i64 { node.n }
fn from_frozen(root: ref frozen Root) -> i64 {
    match root.next { Some(node) => query(node), None => 0 }
}
fn check_frozen(root: ref frozen Root) -> i64 {
    let next: Option[ref frozen Node] = root.next
    from_frozen(root)
}
fn main() -> i64 {
    let node: ref mut Node = new Node { n: 1 }
    node.n = 42
    assert_eq(query(node), 42)
    assert_eq(sizeof(ref mut Node), 8)
    assert_eq(sizeof(Option[ref frozen Node]), 8)
    return 0
}
)");
    int status = -1;
    (void)compile_and_run_keel(path, "modal_ref_storage", status);
    check(status == 0, "managed capabilities share the pointer ABI and adapt read-only projections");
}

void test_nested_mutable_projections() {
    const std::string declarations = R"(
struct Leaf { v: i64 }
struct Pair { a: Leaf, b: Leaf }
impl Leaf {
    fn bump(mut self) -> i64 { self.v += 1; return self.v }
    fn set(mut self, x: i64) { self.v = x }
}
)";
    expect_compile_error("E0909", declarations + R"(
impl Pair { fn bad(mut self) { self.a.set(self.a.bump()) } }
)");
    expect_compile_error("E0909", declarations + R"(
impl Pair {
    fn set_a(mut self, x: i64) { self.a.v = x }
    fn bad(mut self) { self.set_a(self.a.bump()) }
}
)");
    expect_compile_error("E0909", declarations + R"(
fn bad() {
    let mut p = Pair { a: Leaf { v: 1 }, b: Leaf { v: 2 } }
    p.a.set(p.a.bump())
}
)");
    const TestSources files("nested_projections");
    const auto source = files.put("main.keel", declarations + R"(
fn main() -> i64 {
    let mut p = Pair { a: Leaf { v: 1 }, b: Leaf { v: 2 } }
    p.a.set(p.b.bump())
    p.a.set(1)
    assert_eq(p.b.v, 3)
    return 0
}
)");
    int status = -1;
    (void)compile_and_run_keel(source, "nested_projections", status);
    check(status == 0, "disjoint nested borrows and sequential borrows remain valid");
}

void test_wave1_placement_and_context_errors() {
    for (const auto* call : {"arena_create(1)", "arena_destroy(1)", "arena_used(1)", "arena_live(1)"}) {
        expect_compile_error("E0703", std::string("fn f() { ") + call + " }");
    }
    expect_compile_error("E0705", "struct N { x: i64 }; fn f() { let r = new(42) N { x: 1 } }");
    expect_compile_error("E0902", "struct N { x: i64 }; fn f(r: ref N) { r.x = 4 }");
    expect_compile_error("E0707", R"(
package std.mem
struct ArenaMgr { handle: i64 }
struct N { x: i64 }
fn escaped() -> Option[ref N] {
    let mgr = ArenaMgr { handle: 0 }
    let r = new(mgr) N { x: 1 }
    return Some(r)
}
)");
    expect_compile_error("E0707", R"(
package std.mem
struct ArenaMgr { handle: i64 }
struct N { x: i64 }
struct Container { item: Option[ref mut N] }
fn escaped() -> Container {
    let mgr = ArenaMgr { handle: 0 }
    return Container { item: Some(new(mgr) N { x: 1 }) }
}
)");
    expect_compile_error("E0730", "fn f() { with (io: 1) {} }");
    expect_compile_error("E0731", "const ID: Key[i64] = Key[i64] {}; fn f() { with (ID: true) {} }");
    expect_compile_error("E0732", "const ID: Key[i64] = Key[i64] {}; fn f() { with (ID: 0, ID: 1) {} }");
    expect_compile_error("E0733", "fn f() { let id = 1; let x = context.get(id) }");
    expect_compile_error("E0733", "fn f() { let id = 1; with (id: 1) {} }");
}

void test_p1_cleanup() {
    const auto path = std::string(KEELC_FIXTURE_DIR) + "/stage1_conformance/v1_p1_s0_cleanup.keel";
    int status = -1;
    const auto output = compile_and_run_keel(path, "p1_cleanup", status);
    std::ifstream expected(path.substr(0, path.size() - 5) + ".stdout");
    check(status == 0 && output == std::string(std::istreambuf_iterator<char>(expected), {}),
          "using disarms on the moved branch and errdefer runs only on errors");
    const auto cancel = std::string(KEELC_FIXTURE_DIR) + "/stage1_conformance/v1_p1_s0_cancel";
    const auto canceled = compile_and_run_keel(cancel + ".keel", "p1_cancel", status);
    std::ifstream canceled_output(cancel + ".stdout");
    check(status == 0 && canceled == std::string(std::istreambuf_iterator<char>(canceled_output), {}),
          "sticky cancellation propagates through try and runs each registered cleanup once");
    const auto normal_exit = std::filesystem::path(KEELC_FIXTURE_DIR) / "stage1_conformance" /
        "v1_hardening_s0_cancel_exit";
    const auto canceled_exit = compile_and_run_keel(normal_exit.string() + ".keel", "canceled_exit", status);
    std::ifstream expected_exit(normal_exit.string() + ".stdout");
    check(status == 0 && canceled_exit == std::string(std::istreambuf_iterator<char>(expected_exit), {}),
          "errdefer runs on canceled void and successful Result exits");
    expect_compile_error("E0910", R"(
struct Handle { value: i64 }
impl Handle { fn destroy(self) {} }
fn use(consume: bool) {
    using let handle = Handle { value: 1 }
    if consume { let other = move handle; other.destroy() }
    print_i64(handle.value)
}
)");
    expect_compile_error("E0910", R"(
struct Handle { value: i64 }
impl Handle { fn close(self) {} }
fn use() {
    using let handle = Handle { value: 1 }
    handle.close()
    handle.close()
}
)");
    expect_compile_error("E0910", R"(
@unique
struct Handle { value: i64 }
impl Handle { fn destroy(self) {} }
fn use() {
    using let handle = Handle { value: 1 }
    handle.destroy()
    handle;
}
)");
}

void test_p1_definition_bounds() {
    const auto directory = std::filesystem::path(KEELC_FIXTURE_DIR) / "stage1_conformance";
    const auto source = (directory / "v1_p1_s0_bounds.keel").string();
    int status = -1;
    const auto output = compile_and_run_keel(source, "p1_bounds", status);
    check(status == 0 && output == "42\n", "bounded definitions can forward symbolic arguments");
    std::ifstream invalid(directory / "v1_p1_s0_neg_bounds.keel");
    expect_compile_error("E0913", std::string(std::istreambuf_iterator<char>(invalid), {}));
    expect_compile_error("E0913", R"(
trait A { fn ok(self) -> i64 }
fn bad_field[T: A](x: T) -> i64 { return x.secret }
)");
    expect_compile_error("E0913", R"(
trait A { fn ok(self) -> i64 }
struct Box[T] { val: T }
impl[T: A] Box[T] {
    fn bad_impl(self) -> i64 { return self.val.missing() }
}
)");
    const TestSources generic_impl("generic_impl_bounds");
    const auto valid_impl = generic_impl.put("main.keel", R"(
trait A { fn ok(self) -> i64 }
trait B { fn read(self) -> i64 }
struct Box[T] { val: T }
impl[T: A] B for Box[T] {
    fn read(self) -> i64 { self.val.ok() }
}
impl[T: A] Box[T] {
    fn forward(self) -> i64 { self.read() }
}
fn main() {}
)");
    int valid_status = -1;
    (void)compile_and_run_keel(valid_impl, "generic_impl_bounds", valid_status);
    check(valid_status == 0, "bounded definitions can call trait methods on symbolic receivers");
    expect_compile_error("E0913", R"(
trait Readable { fn read(self) -> i64 }
trait Writable { fn write(self) -> i64 }
fn write[T: Writable](value: T) -> i64 { value.write() }
fn unused[T: Readable](value: T) -> i64 { write(value) }
)");
}

void test_p1_isolation() {
    const auto directory = std::filesystem::path(KEELC_FIXTURE_DIR) / "stage1_conformance";
    int status = -1;
    const auto output = compile_and_run_keel((directory / "v1_p1_s0_isolate.keel").string(), "p1_isolate", status);
    std::ifstream expected(directory / "v1_p1_s0_isolate.stdout");
    check(status == 0 && output == std::string(std::istreambuf_iterator<char>(expected), {}),
          "isolate unwinds all armed cleanups in LIFO order and returns aggregate payloads");
    expect_hardening_error("isolate_explicit", "E0911", {"isolate[[]i64]"});
    expect_hardening_error("isolate_alias", "E0903", {"mutate_ref(c)", "cell.set(99)"});
    expect_hardening_error("isolate_alias", "E0911",
                           {"iso(|| -> i64 { n })", "let f = iso[i64]", "std.err.isolate[[]i64]", "handle.destroy()"});
    const auto calls = directory / "v1_hardening_s0_isolate_calls";
    const auto resolved = compile_and_run_keel(calls.string() + ".keel", "isolate_call_resolution", status);
    std::ifstream expected_calls(calls.string() + ".stdout");
    check(status == 0 && resolved == std::string(std::istreambuf_iterator<char>(expected_calls), {}),
          "aliased and qualified isolate calls use explicit types and respect local shadowing");
    expect_compile_error("E0911", R"(
fn f() {
    let mut stack = 1
    isolate(|| -> i64 { stack }) catch { 0 }
}
)");
    expect_compile_error("E0911", R"(
struct Token { value: i64 }
fn f(token: ref mut Token) {
    isolate(|| -> ref mut Token { token }) catch { token }
}
)");
    keel::DiagEngine diagnostics;
    keel::driver::LoadedProgram program;
    const auto negative = (directory / "v1_p1_s0_neg_isolate_modal.keel").string();
    if (keel::driver::ModuleLoader(diagnostics).load(negative, program))
        (void)keel::sema::Checker(program.ast, diagnostics).check(program.merged_file);
    check(std::ranges::any_of(diagnostics.diagnostics(), [](const auto& item) { return item.code == "E0903"; }),
          "isolate downgrades the outer island root to TempRo");

    const std::string contract = R"(
trait ErrorManager {
    @no_suspend
    fn decide(self, info: TrapInfo, locked: bool) -> TrapDecision
}
struct Policy { state: i64 }
fn suspendable() {}
)";
    expect_compile_error("E0912", contract + R"(
impl ErrorManager for Policy {
    fn decide(self, info: TrapInfo, locked: bool) -> TrapDecision { TrapDecision.IsolateTask }
}
)");
    expect_compile_error("E0912", contract + R"(
impl ErrorManager for Policy {
    @no_suspend
    fn decide(self, info: TrapInfo, locked: bool) -> TrapDecision {
        suspendable()
        TrapDecision.IsolateTask
    }
}
)");
}

void test_p1_effect_forwarding() {
    const auto directory = std::filesystem::path(KEELC_FIXTURE_DIR) / "stage1_conformance";
    int status = -1;
    const auto output = compile_and_run_keel((directory / "v1_p1_s0_effects.keel").string(), "p1_effects", status);
    std::ifstream expected(directory / "v1_p1_s0_effects.stdout");
    check(status == 0 && output == std::string(std::istreambuf_iterator<char>(expected), {}),
          "effects_of admits a checked pure closure and forwards its contract through aliases");
    std::ifstream invalid(directory / "v1_p1_s0_neg_effects.keel");
    expect_compile_error("E0914", std::string(std::istreambuf_iterator<char>(invalid), {}));
    expect_compile_error("E0914", "@effects_of(value) fn invalid(value: i64) {}");
    expect_compile_error("E0914", "@effects_of(no_such_parameter) fn invalid[T](f: fn(T)) {}");
    expect_compile_error("E0914", "@effects_of(f) fn invalid(mut f: fn()) {}");
    expect_compile_error("E0914", R"(
        @no_alloc
        @effects_of(callback)
        fn run(callback: fn()) { callback() }
        @no_alloc
        fn f() { run(|| { let r = new 42 }) }
    )");
    expect_compile_error("E0914", R"(
        fn work() {}
        @no_suspend
        @effects_of(callback)
        fn run(callback: fn()) { callback() }
        @no_suspend
        fn f() { run(work) }
    )");
    expect_compile_error("E0209", R"(
        @pure
        @effects_of(callback)
        fn run(callback: fn()) { println("independent"); callback() }
    )");
    expect_compile_error("E0209", R"(
        @pure
        @effects_of(callback)
        fn run(callback: fn()) { callback() }
        @pure
        fn f() { let alias = run; alias(|| {}) }
    )");
    expect_compile_error("E0914", R"(
        fn f() -> fn() -> i64 { let captured = 1; return || { captured } }
    )");
}

void test_typed_error_manager() {
    const auto base = std::filesystem::path(KEELC_FIXTURE_DIR) / "stage1_conformance" /
        "v1_hardening_s0_typed_error_manager";
    const auto source = base.string() + ".keel";
    int status = -1;
    const auto output = compile_and_run_keel(source, "typed_error_manager", status);
    std::ifstream expected(base.string() + ".stdout");
    check(status == 0 && output == std::string(std::istreambuf_iterator<char>(expected), {}),
          "typed error evidence handles traps and preserves service bookkeeping");

    keel::DiagEngine diagnostics;
    keel::driver::LoadedProgram program;
    if (keel::driver::ModuleLoader(diagnostics).load(source, program)) {
        const auto sema = keel::sema::Checker(program.ast, diagnostics).check(program.merged_file);
        std::vector<std::string> observed;
        for (const auto& [_, slots] : sema.with_slots) {
            for (const auto& slot : slots) {
                if (slot.decision.ends_with("__std.err.ErrorManagerV1__decide") && !slot.trap_observer.empty())
                    observed.push_back(slot.decision);
            }
        }
        std::ranges::sort(observed);
        check(observed == std::vector<std::string>{"ServiceErrMgr__std.err.ErrorManagerV1__decide",
                                                   "StrictErrMgr__std.err.ErrorManagerV1__decide"},
              "both standard managers use V1 decisions and preserve trap bookkeeping");
    }
    expect_hardening_error("error_manager_suspend", "E0912", {"pub fn decide", "suspendable()"});
}

void test_p1_field_reflection() {
    const auto directory = std::filesystem::path(KEELC_FIXTURE_DIR) / "stage1_conformance";
    int status = -1;
    const auto output = compile_and_run_keel((directory / "v1_p1_s0_reflection.keel").string(), "p1_reflection", status);
    std::ifstream expected(directory / "v1_p1_s0_reflection.stdout");
    check(status == 0 && output == std::string(std::istreambuf_iterator<char>(expected), {}),
          "field reflection preserves declaration order and filters the cross-package list");

    expect_compile_error("E0915", R"(
        struct Settings { pub value: i64 }
        fn f() -> i64 { std.meta.fields(Settings).len() }
    )");
    expect_compile_error("E0915", R"(
        struct Settings { pub value: i64 }
        fn f(runtime: Settings) -> i64 { fields_of(comptime runtime).len() }
    )");
    expect_compile_error("E0915", R"(
        struct Settings { pub value: i64 }
        fn f() -> i64 { comptime { std.meta.fields(Settings).len() } }
    )");

    keel::DiagEngine diagnostics;
    keel::driver::LoadedProgram program;
    const auto path = (directory / "v1_p1_s0_neg_reflection.keel").string();
    check(keel::driver::ModuleLoader(diagnostics).load(path, program), "reflection diagnostic fixture loads");
    const auto invalid = [&](const keel::Diagnostic& item) {
        return item.code == "E0915" && item.message.find("private field") != std::string::npos;
    };
    (void)keel::sema::Checker(program.ast, diagnostics).check(program.merged_file);
    check(std::ranges::any_of(diagnostics.diagnostics(), invalid),
          "the checker rejects private cross-package reflection");
    keel::DiagEngine comptime_diagnostics;
    keel::comptime::ComptimeEngine(program.ast, comptime_diagnostics).run_annotation_pipeline(program.merged_file);
    check(std::ranges::any_of(comptime_diagnostics.diagnostics(), invalid),
          "the comptime VM rejects the same private field");
}

void test_p1_stack_evidence() {
    TestSources sources("p1_stack_evidence");
    const auto path = sources.put("evidence.keel", R"(
import std.mem
import std.task

@no_alloc
extern "C" fn keel_coro_yield()

struct Policy { marker: i64 }
impl Policy {
    @no_suspend
    fn decide(self, info: TrapInfo, holding: bool) -> TrapDecision {
        if self.marker != 42 || holding || info.kind != TrapKind.DivByZero {
            return TrapDecision.AbortProcess
        }
        TrapDecision.IsolateTask
    }
}

const VALUE: Key[i64] = Key[i64] {}

@no_alloc
fn divide(by: i64) -> i64 { 2 / by }

@no_alloc
fn entry(mem: ArenaMgr, task: TaskMgr, policy: Policy) -> i64 {
    with (mem: mem, task: task, err: policy, VALUE: 42) {
        return isolate(|| -> i64 {
            unsafe { keel_coro_yield() }
            divide(0)
        }) catch { 42 }
    }
    return 0
}

fn main() {
    using let tasks = TaskMgr.local(1)
    tasks.spawn(|| {
        let manager = ArenaMgr.create(4096)
        defer manager.destroy()
        let nested = TaskMgr.local(1)
        defer nested.destroy()
        assert_eq(entry(manager, nested, Policy { marker: 42 }), 42)
    }) catch { assert_eq(0, 1) }
    assert_eq(if tasks.join(0) { 1 } else { 0 }, 1)
}
)");
    keel::DiagEngine diagnostics;
    keel::driver::LoadedProgram program;
    keel::driver::ModuleLoader loader(diagnostics);
    check(loader.load(path, program), "stack evidence fixture loads");
    const auto checked = keel::sema::Checker(program.ast, diagnostics).check(program.merged_file);
    if (diagnostics.has_errors() && !program.sources.empty())
        diagnostics.emit_human(*program.sources.front(), std::cerr);
    check(!diagnostics.has_errors(), "error and other evidence scopes allow suspension under @no_alloc");
    if (diagnostics.has_errors()) return;
    const auto module = keel::ir::Lowerer(program.ast, checked).lower(program.merged_file);
    keel::codegen::LlvmBackend backend;
    std::string llvm, error;
    check(backend.emit_llvm_ir(module, llvm, error), error.c_str());
    const auto entry = llvm_function_body(llvm, "keel_fn_entry");
    check(entry.find("alloca { ptr, ptr }") != std::string_view::npos &&
          entry.find("@malloc(") == std::string_view::npos,
          "evidence frame has two pointers and needs no heap allocation");
    for (const auto* slot : {"mem", "task", "ctx", "err"}) {
        const auto symbol = std::string("@keel_evidence_") + slot;
        check(entry.find(symbol + "_push(") != std::string_view::npos &&
              entry.find(symbol + "_pop(") != std::string_view::npos,
              "evidence bindings push and pop the stack frame");
    }
    int status = -1;
    (void)compile_and_run_keel(path, "p1_suspending_isolate", status);
    check(status == 0, "a task can suspend and trap with an active stack-backed ErrorManager");
}

void test_wave1_placement_and_context() {
    namespace fs = std::filesystem;
    const auto path = fs::current_path() / ".keelc_test_wave1.keel";
    {
        std::ofstream source(path);
        source << R"(
package wave.fixture
import std.mem
const FIRST: Key[i64] = Key[i64] {}
pub const SECOND: Key[i64] = Key[i64] {}
struct Box { n: i64 }
const BOX: Key[ref Box] = Key[ref Box] {}
fn allocate(mgr: ArenaMgr) -> ref Box { return new(mgr) Box { n: 17 } }
fn lookup(key: Key[i64]) -> i64 {
    return match context.get(key) { Some(n) => n, None => -1 }
}
fn early() -> i64 {
    with (FIRST: 99) { return lookup(FIRST) }
    return -1
}
@domain_entry
fn root_wiring() { with (clock: 1) {} }
fn main() -> i64 {
    let ambient = std.mem.ArenaMgr.create(4096)
    let explicit = ArenaMgr.create(4096)
    defer ambient.destroy()
    defer explicit.destroy()
    with (mem: ambient, wave.fixture.FIRST: 21, SECOND: 42) {
        let a: ref Box = new Box { n: 13 }
        let b: ref Box = new(explicit) Box { n: 17 }
        let some: Option[ref Box] = Some(b)
        let none: Option[ref Box] = None
        assert_eq(sizeof(Option[ref Box]), 8)
        assert_eq(sizeof(a), 8)
        assert_eq(a.n, 13)
        assert_eq((some ?? a).n, 17)
        assert_eq((none ?? a).n, 13)
        assert_eq(match some { Some(n) => n.n, None => 0 }, 17)
        assert_eq(ambient.live(), 1)
        assert_eq(explicit.live(), 1)
        with (BOX: new Box { n: 23 }, mem: explicit) {
            assert_eq(ambient.live(), 2)
            assert_eq(explicit.live(), 1)
            assert_eq((context.get(BOX) ?? a).n, 23)
        }
        assert_eq(lookup(wave.fixture.FIRST), 21)
        assert_eq(lookup(SECOND), 42)
        assert_eq(early(), 99)
        assert_eq(context.get(FIRST) ?? 0, 21)
    }
    assert_eq(lookup(FIRST), -1)
    assert_eq(lookup(SECOND), -1)
    let local_id: Key[i64] = Key[i64] {}
    with (local_id: 80) {
        let outer_id = local_id
        let local_id: Key[i64] = Key[i64] {}
        with (local_id: 90) {
            assert_eq(lookup(outer_id), 80)
            assert_eq(lookup(local_id), 90)
        }
    }
    root_wiring()
    println("placement and keys")
    return 0
}
)";
    }
    int status = -1;
    const auto output = compile_and_run_keel(path.string(), "wave1_placement", status);
    fs::remove(path);
    check(status == 0 && output == "placement and keys\n", "explicit placement preserves ambient mem and nominal context");
}

void test_kir_v2_wave1_reference_extensions() {
    run_kir_v2("wave1_refs", R"(KIR 2
STRUCT Node n:i64
CTX_KEY 1234 i64
FN main i64
LET m mem (call arena_create (int 4096))
LET n REF Node (NEW_IN (var m) (struct Node n=(int 17)))
LET maybe OPT_REF Node (wrap some OPT_REF Node (var n))
LET none OPT_REF Node (wrap none OPT_REF Node)
EXPR (call assert_eq (sizeof OPT_REF Node) (int 8))
EXPR (call assert_eq (field (orelse (var maybe) (var n)) n 0) (int 17))
EXPR (call assert_eq (field (orelse (var none) (var n)) n 0) (int 17))
WITH_CTX 1234 (int 55)
EXPR (call assert_eq (orelse (ctx_get 1234 i64) (int 0)) (int 55))
ENDWITH_CTX
EXPR (call assert_eq (orelse (ctx_get 1234 i64) (int 0)) (int 0))
EXPR (call assert_eq (call arena_live (var m)) (int 1))
EXPR (call arena_destroy (var m))
RET (int 0)
ENDFN
)", "");
}

void test_kir_v2_structs_and_scalars() {
    run_kir_v2("structs", R"(KIR 2
FN main i64
LET o Outer (struct Outer p=(struct Point x=(int 4) y=(int 6)))
SET (field (field (var o) p 0) x 0) (int 7)
LET p struct:Point (struct_spread Point (field (var o) p 0) y=(int 2))
EXPR (call assert_eq (field (var p) x 0) (int 7))
EXPR (call assert_eq (field (var p) y 1) (int 2))
LET f f64 (un - (bin + (cast f64 (int 2)) (float 0.5)))
EXPR (call assert_eq (cast i64 (var f)) (int -2))
EXPR (call assert_eq (ifexpr i64 (un ! (bool 0)) (bin << (int 3) (int 2)) (int 0)) (int 12))
EXPR (call assert_eq (intop wrapping_add (int 9223372036854775807) (int 1)) (int -9223372036854775808))
EXPR (call assert_eq (intop overflowing_sub (int -9223372036854775808) (int 1)) (int 9223372036854775807))
EXPR (call assert_eq (intop saturating_mul (int 9223372036854775807) (int -2)) (int -9223372036854775808))
EXPR (call assert_eq (orelse (intop checked_mul (int 3) (int 4)) (int 0)) (int 12))
EXPR (call assert_eq (orelse (intop checked_add (int 9223372036854775807) (int 1)) (int 8)) (int 8))
EXPR (call println (str "KIR=\"v2\"\\"))
RET (int 0)
ENDFN
STRUCT Outer p:struct:Point
STRUCT_C Point [x:i64 y:i64]
)", "KIR=\"v2\"\\\n");
}

void test_kir_v2_fixed_width_scalars() {
    const char* kir = R"(KIR 2
EXT unused_scalar_ext f32 [i8 u16 isize usize char]
STRUCT Sample signed:i16 letter:char
ENUM Failure Code(u16)
ENUM Other Missing
FN expect void condition:bool
EXPR (call assert_eq (cast i64 (var condition)) (int 1))
ENDFN
FN precision32 f32 x:f32
RET (un - (bin / (bin * (bin - (bin + (var x) (scalar f32 1)) (var x)) (scalar f32 4)) (scalar f32 2)))
ENDFN
FN precision64 f64 x:f64
RET (un - (bin / (bin * (bin - (bin + (var x) (scalar f64 1)) (var x)) (scalar f64 4)) (scalar f64 2)))
ENDFN
FN narrow_result res:f32:Failure x:f64
RET (wrap ok res:f32:Failure (cast f32 (var x)))
ENDFN
FN size_result errunion:usize:Failure,Other x:isize
RET (wrap ok errunion:usize:Failure,Other (cast usize (var x)))
ENDFN
FN main i64
LET byte u8 (scalar u8 255)
EXPR (call expect (bin > (var byte) (scalar u8 127)))
EXPR (call expect (bin == (bin / (var byte) (scalar u8 2)) (scalar u8 127)))
EXPR (call expect (bin == (bin % (var byte) (scalar u8 2)) (scalar u8 1)))
EXPR (call expect (bin == (bin >> (var byte) (scalar u8 1)) (scalar u8 127)))
EXPR (call expect (bin == (bin & (var byte) (scalar u8 0xF0)) (scalar u8 240)))
LET signed_byte i8 (scalar i8 -128)
EXPR (call expect (bin < (var signed_byte) (scalar i8 0)))
EXPR (call expect (bin == (bin / (var signed_byte) (scalar i8 3)) (scalar i8 -42)))
EXPR (call expect (bin == (bin % (var signed_byte) (scalar i8 3)) (scalar i8 -2)))
EXPR (call expect (bin == (bin % (var signed_byte) (scalar i8 -1)) (scalar i8 0)))
EXPR (call expect (bin == (bin >> (var signed_byte) (scalar i8 1)) (scalar i8 -64)))
EXPR (call assert_eq (cast i64 (var signed_byte)) (int -128))
EXPR (call expect (bin == (un - (scalar i8 -127)) (scalar i8 127)))
LET word u32 (scalar u32 4294967295)
EXPR (call expect (bin >= (var word) (scalar u32 2147483648)))
EXPR (call expect (bin == (bin / (var word) (scalar u32 2)) (scalar u32 2147483647)))
EXPR (call expect (bin == (bin % (var word) (scalar u32 2)) (scalar u32 1)))
LET signed_word i32 (scalar i32 -2147483648)
EXPR (call expect (bin <= (var signed_word) (scalar i32 -1)))
EXPR (call expect (bin == (bin / (var signed_word) (scalar i32 3)) (scalar i32 -715827882)))
EXPR (call expect (bin == (bin % (var signed_word) (scalar i32 3)) (scalar i32 -2)))
LET max u64 (scalar u64 18446744073709551615)
EXPR (call expect (bin > (var max) (scalar u64 9223372036854775808)))
EXPR (call expect (bin == (bin / (var max) (scalar u64 2)) (scalar u64 9223372036854775807)))
EXPR (call expect (bin == (bin % (var max) (scalar u64 2)) (scalar u64 1)))
EXPR (call assert_eq (cast i64 (var max)) (int -1))
EXPR (call expect (bin == (cast u8 (var max)) (var byte)))
EXPR (call assert_eq (scalar i64 -9223372036854775808) (int -9223372036854775808))

LET codepoint u32 (scalar u32 0x10FFFF)
LET value Sample (struct Sample signed=(scalar i16 -32768) letter=(cast char (var codepoint)))
EXPR (call assert_eq (cast i64 (field (var value) signed 0)) (int -32768))
EXPR (call expect (bin == (field (var value) letter 1) (scalar char 0x10FFFF)))
EXPR (call expect (bin > (field (var value) letter 1) (scalar char 0)))
EXPR (call assert_eq (cast i64 (field (var value) letter 1)) (int 1114111))
EXPR (call expect (bin == (cast u8 (field (var value) letter 1)) (var byte)))
MATCH (enum Failure Code 0 (scalar u16 65535))
ARM variant:Failure:0:code:u16
EXPR (call assert_eq (cast i64 (var code)) (int 65535))
ENDMATCH
LET size usize (catch (call size_result (scalar isize -1)) err errunion:Failure,Other (scalar usize 0))
EXPR (call expect (bin > (var size) (scalar usize 0)))
EXPR (call expect (scalar bool 1))

LET f f32 (catch (call narrow_result (scalar f64 16777217)) err Failure (scalar f32 0))
EXPR (call expect (bin == (var f) (scalar f32 16777216)))
EXPR (call expect (bin == (cast f64 (call precision32 (var f))) (scalar f64 0)))
EXPR (call expect (bin == (call precision64 (scalar f64 16777216)) (scalar f64 -2)))
EXPR (call expect (bin > (cast f64 (var max)) (scalar f64 0)))
EXPR (call expect (bin < (cast f32 (var signed_byte)) (scalar f32 0)))
LET nan32 f32 (bin / (scalar f32 0.0) (scalar f32 0.0))
EXPR (call expect (bin != (var nan32) (var nan32)))
LET nan64 f64 (bin / (scalar f64 0.0) (scalar f64 0.0))
EXPR (call expect (bin != (var nan64) (var nan64)))
LET signed_fraction f32 (scalar f32 -128.75)
LET unsigned_fraction f64 (scalar f64 18446744073709549568)
EXPR (call expect (bin == (cast i8 (var signed_fraction)) (var signed_byte)))
EXPR (call expect (bin == (cast u64 (var unsigned_fraction)) (scalar u64 18446744073709549568)))
EXPR (call expect (bin == (cast u16 (scalar f64 -0.75)) (scalar u16 0)))
EXPR (call println (str "fixed-width scalars"))
RET (int 0)
ENDFN
)";
    run_kir_v2("fixed_width_scalars", kir, "fixed-width scalars\n");
    run_kir_v2("fixed_width_scalars_release", kir, "fixed-width scalars\n", true);
}

void test_kir_v2_fixed_width_intops() {
    struct IntOpCase {
        const char* type;
        const char* op;
        const char* lhs;
        const char* rhs;
        const char* wrapped;
        const char* saturated;
        const char* result_for_6_and_2;
    };
    const IntOpCase cases[] = {
        {"i8", "add", "127", "1", "-128", "127", "8"},
        {"i8", "sub", "-128", "1", "127", "-128", "4"},
        {"i8", "mul", "-64", "3", "64", "-128", "12"},
        {"i32", "add", "2147483647", "1", "-2147483648", "2147483647", "8"},
        {"i32", "sub", "-2147483648", "1", "2147483647", "-2147483648", "4"},
        {"i32", "mul", "-2147483648", "-1", "-2147483648", "2147483647", "12"},
        {"u8", "add", "255", "1", "0", "255", "8"},
        {"u8", "sub", "0", "1", "255", "0", "4"},
        {"u8", "mul", "128", "3", "128", "255", "12"},
        {"u64", "add", "18446744073709551615", "1", "0", "18446744073709551615", "8"},
        {"u64", "sub", "0", "1", "18446744073709551615", "0", "4"},
        {"u64", "mul", "9223372036854775808", "3", "9223372036854775808", "18446744073709551615", "12"},
    };
    std::ostringstream kir;
    kir << "KIR 2\nFN main void\n";
    for (const auto& test : cases) {
        const auto scalar = [&](const char* value) { return std::string("(scalar ") + test.type + " " + value + ")"; };
        const auto intop = [&](const char* mode, const std::string& lhs, const std::string& rhs) {
            return std::string("(intop ") + mode + "_" + test.op + " " + lhs + " " + rhs + ")";
        };
        const auto expect = [&](const std::string& value, const char* expected) {
            kir << "EXPR (call assert_eq (cast i64 (bin == " << value << ' ' << scalar(expected) << ")) (int 1))\n";
        };
        kir << "LET lhs " << test.type << ' ' << scalar(test.lhs) << '\n';
        kir << "LET rhs " << test.type << ' ' << scalar(test.rhs) << '\n';
        expect(intop("wrapping", "(var lhs)", "(var rhs)"), test.wrapped);
        expect(intop("saturating", "(var lhs)", "(var rhs)"), test.saturated);
        expect("(orelse " + intop("checked", "(var lhs)", "(var rhs)") + " " + scalar("42") + ")", "42");
        expect("(orelse " + intop("checked", scalar("6"), scalar("2")) + " " + scalar("42") + ")",
               test.result_for_6_and_2);
    }
    kir << "ENDFN\n";
    const auto program = kir.str();
    run_kir_v2("fixed_width_intops", program.c_str(), "");
    run_kir_v2("fixed_width_intops_release", program.c_str(), "", true);
}

void test_kir_v2_scalar_traps() {
    struct TrapCase {
        const char* name;
        const char* type;
        const char* literal;
        const char* expr;
        const char* message;
    };
    constexpr auto char_trap = "invalid unicode scalar value in char cast";
    constexpr auto float_trap = "float to integer cast out of range or NaN";
    const TrapCase cases[] = {
        {"cast_surrogate", "u32", "0xD800", "(cast char (var x))", char_trap},
        {"cast_above_unicode", "u32", "0x110000", "(cast char (var x))", char_trap},
        {"cast_char_before_truncation", "u64", "4294967361", "(cast char (var x))", char_trap},
        {"cast_negative_char", "i8", "-1", "(cast char (var x))", char_trap},
        {"cast_nan", "f32", "nan", "(cast i8 (var x))", float_trap},
        {"cast_signed_too_high", "f32", "128", "(cast i8 (var x))", float_trap},
        {"cast_signed_too_low", "f64", "-129", "(cast i8 (var x))", float_trap},
        {"cast_unsigned_too_high", "f64", "18446744073709551616", "(cast u64 (var x))", float_trap},
        {"cast_unsigned_too_low", "f64", "-1", "(cast u64 (var x))", float_trap},
        {"unsigned_division_by_zero", "u8", "0", "(bin / (scalar u8 127) (var x))", "division by zero"},
        {"unsigned_remainder_by_zero", "u32", "0", "(bin % (scalar u32 42) (var x))", "modulo by zero"},
        {"signed_division_overflow", "i8", "-128", "(bin / (var x) (scalar i8 -1))", "signed division overflow"},
        {"signed_negation_overflow", "i8", "-128", "(un - (var x))", "integer negation overflow"},
        {"signed_add_overflow", "i8", "127", "(bin + (var x) (scalar i8 1))", "integer overflow"},
        {"signed_sub_overflow", "i8", "-128", "(bin - (var x) (scalar i8 1))", "integer overflow"},
        {"signed_mul_overflow", "i8", "64", "(bin * (var x) (scalar i8 2))", "integer overflow"},
        {"unsigned_sub_overflow", "u8", "0", "(bin - (var x) (scalar u8 1))", "integer overflow"},
        {"unsigned_mul_overflow", "u64", "18446744073709551615", "(bin * (var x) (scalar u64 2))", "integer overflow"},
        {"shift_width", "u8", "8", "(bin >> (scalar u8 255) (var x))", "shift count out of bounds"},
    };
    for (const auto& test : cases) {
        std::ostringstream kir;
        kir << "KIR 2\nFN exercise void x:" << test.type << "\nEXPR " << test.expr << "\nENDFN\n"
            << "FN main void\nEXPR (call exercise (scalar " << test.type << ' ' << test.literal << "))\nENDFN\n";
        const auto program = kir.str();
        run_kir_v2(test.name, program.c_str(), "", false, test.message);
        run_kir_v2(test.name, program.c_str(), "", true, test.message);
    }
}

void test_kir_v2_match() {
    const char* kir = R"(KIR 2
STRUCT Wide a:i64 b:i64 c:i64 d:i64 e:i64
ENUM Choice Empty Pair(i64,bool) Record(Wide,i64)
ENUM Other Failure
FN main i64
LET v enum:Choice (enum Choice Pair 1 (int 42) (bool 1))
MATCH (var v)
ARM variant:Choice:0
EXPR (call print_i64 (int -1))
ARM variant:Choice:1:n:i64,b:bool
MATCH (var b)
ARM bool:1
EXPR (call print_i64 (var n))
DEFAULT
EXPR (call print_i64 (int -2))
ENDMATCH
ENDMATCH
MATCH (wrap some opt:i64 (int 9))
ARM some:x:i64
EXPR (call assert_eq (var x) (int 9))
ARM none
EXPR (call assert_eq (int 0) (int 1))
ENDMATCH
MATCH (wrap none opt:i64)
ARM none
EXPR (call println (str "none"))
ENDMATCH
MATCH (wrap ok res:i64:Choice (int 11))
ARM ok:y:i64
MATCH (var y)
ARM int:11
EXPR (call println (str "ok"))
ENDMATCH
ARM err:z:Choice
EXPR (call assert_eq (int 0) (int 1))
ENDMATCH
LET wide Wide (struct Wide a=(int 1) b=(int 2) c=(int 3) d=(int 4) e=(int 5))
LET v2 Choice (enum Choice Record 2 (var wide) (int 6))
MATCH (widen errunion:Choice,Other 0 (var v2))
ARM errunion:0:Choice:2:record:Wide,last:i64
EXPR (call assert_eq (field (var record) a 0) (int 1))
EXPR (call assert_eq (field (var record) b 1) (int 2))
EXPR (call assert_eq (field (var record) e 4) (int 5))
EXPR (call assert_eq (var last) (int 6))
DEFAULT
EXPR (call assert_eq (int 0) (int 1))
ENDMATCH
RET (int 0)
ENDFN
)";
    run_kir_v2("match", kir, "42\nnone\nok\n");
    run_kir_v2("match_release", kir, "42\nnone\nok\n", true);
}

void test_kir_v2_defers_and_loops() {
    run_kir_v2("defers", R"(KIR 2
FN run i64
LET x i64 (int 10)
DEFER
EXPR (call print_i64 (var x))
ENDDEFER
WHILE (bool 1)
DEFER
EXPR (call println (str "break outer"))
ENDDEFER
IF (bool 1)
DEFER
EXPR (call println (str "break inner"))
ENDDEFER
BREAK
ENDIF
ENDWHILE
FOR i (int 1) (int 3) 1
DEFER
EXPR (call print_i64 (var i))
ENDDEFER
IF (bin == (var i) (int 2))
CONTINUE
ELSE
SET x (bin + (var x) (var i))
ENDIF
ENDFOR
FOR i (int 0) (int 0) 0
EXPR (call assert_eq (int 0) (int 1))
ENDFOR
FOR i (int 9223372036854775807) (int 9223372036854775807) 1
EXPR (call assert_eq (var i) (int 9223372036854775807))
ENDFOR
DEFER
EXPR (call println (str "return"))
ENDDEFER
IF (bool 1)
LET x i64 (int 99)
DEFER
EXPR (call print_i64 (var x))
SET x (int 0)
ENDDEFER
RET (var x)
ENDIF
RET (int -1)
ENDFN
FN main i64
EXPR (call assert_eq (call run) (int 99))
RET (int 0)
ENDFN
)", "break inner\nbreak outer\n1\n2\n3\n99\nreturn\n14\n");
}

void test_kir_v2_try_catch_and_context() {
    run_kir_v2("try_context", R"(KIR 2
ENUM First Bad(i64)
ENUM Second Other
ENUM Third Last(i64)
STRUCT Node n:i64
FN fail res:i64:Second
RET (wrap err res:i64:Second (enum Second Other 0))
ENDFN
FN guarded errunion:i64:First,Second a:mem
DEFER
EXPR (call println (str "outer"))
ENDDEFER
WITH_MEM (var a)
WITH_CTX 18446744073709551615 (int 13)
DEFER
EXPR (call assert_eq (orelse (ctx_get 18446744073709551615 i64) (int -1)) (int 13))
EXPR (call println (str "inner"))
ENDDEFER
LET node heap:Node (new (struct Node n=(int 1)))
SET (field (var node) n 0) (int 2)
EXPR (call assert_eq (field (var node) n 0) (int 2))
LET x i64 (try (call fail))
RET (wrap ok errunion:i64:First,Second (var x))
ENDWITH_CTX
ENDWITH_MEM
RET (wrap err errunion:i64:First,Second (widen errunion:i64:First,Second 0 (enum First Bad 0 (int -1))))
ENDFN
FN early i64 a:mem
WITH_MEM (var a)
WITH_CTX 18446744073709551615 (int 1)
RET (orelse (ctx_get 18446744073709551615 i64) (int -1))
ENDWITH_CTX
ENDWITH_MEM
RET (int -1)
ENDFN
FN fail_union errunion:void:Second,Third
RET (wrap err errunion:void:Second,Third (enum Third Last 0 (int 17)))
ENDFN
FN relay_union errunion:void:First,Second,Third
EXPR (try (call fail_union))
RET (wrap ok errunion:void:First,Second,Third)
ENDFN
FN main i64
LET a mem (call arena_create (int 65536))
LET code errunion:i64:Second,First (call guarded (var a))
EXPR (call assert_eq (catch (var code) err errunion:i64:First,Second (int 55)) (int 55))
MATCH (var code)
ARM err:error:errunion:Second,First
MATCH (var error)
ARM errunion:0:First:0:n:i64
EXPR (call assert_eq (int 0) (int 1))
ARM errunion:1:Second:0
EXPR (call println (str "second"))
DEFAULT
EXPR (call assert_eq (int 0) (int 1))
ENDMATCH
DEFAULT
EXPR (call assert_eq (int 0) (int 1))
ENDMATCH
LET explicit errunion:First,Second (widen errunion:First,Second 0 (enum First Bad 0 (int 27)))
MATCH (var explicit)
ARM errunion:0:First:0:n:i64
EXPR (call assert_eq (var n) (int 27))
DEFAULT
EXPR (call assert_eq (int 0) (int 1))
ENDMATCH
EXPR (call assert_eq (call arena_live (var a)) (int 1))
EXPR (call assert_eq (orelse (ctx_get 18446744073709551615 i64) (int 21)) (int 21))
EXPR (call assert_eq (call early (var a)) (int 1))
WITH_CTX 18446744073709551615 (int 7)
WHILE (bool 1)
WITH_CTX 18446744073709551615 (int 8)
BREAK
ENDWITH_CTX
ENDWHILE
EXPR (call assert_eq (orelse (ctx_get 18446744073709551615 i64) (int -1)) (int 7))
ENDWITH_CTX
EXPR (call assert_eq (orelse (ctx_get 18446744073709551615 i64) (int 22)) (int 22))
EXPR (call arena_destroy (var a))
LET root ref:Node (new (struct Node n=(int 5)))
EXPR (call assert_eq (field (var root) n 0) (int 5))
LET relay errunion:void:First,Second,Third (call relay_union)
MATCH (var relay)
ARM err:e:errunion:First,Second,Third
MATCH (var e)
ARM errunion:2:Third:0:p:i64
EXPR (call assert_eq (var p) (int 17))
DEFAULT
EXPR (call assert_eq (int 0) (int 1))
ENDMATCH
DEFAULT
EXPR (call assert_eq (int 0) (int 1))
ENDMATCH
EXPR (catch (var relay) _ errunion:First,Second,Third (call println (str "caught void")))
RET (int 0)
ENDFN
)", "inner\nouter\nsecond\ncaught void\n");
}

void test_kir_v2_branch_blocks() {
    run_kir_v2("branch_blocks", R"(KIR 2
ENUM Failure Bad
FN fail res:i64:Failure
RET (wrap err res:i64:Failure (enum Failure Bad 0))
ENDFN
FN early i64
DEFER
EXPR (call println (str "outer defer"))
ENDDEFER
LET result i64 (catch (call fail) _ Failure (block (defer (block (expr (call println (str "catch defer"))))) (expr (call println (str "catch return"))) (ret (int 1))))
RET (var result)
ENDFN
FN missing i64
RET (orelse (wrap none opt:i64) (block (ret (int 9))))
ENDFN
FN main i64
EXPR (call assert_eq (call early) (int 1))
EXPR (call assert_eq (call missing) (int 9))
LET recovered i64 (catch (call fail) _ Failure (block (expr (call println (str "catch tail"))) (tail (int 42))))
EXPR (call assert_eq (var recovered) (int 42))
LET x i64 (int 0)
LET result i64 (orelse (wrap none opt:i64) (block (let x i64 (int 7)) (defer (block (set x (int -1)) (tail (call println (str "fallback defer"))))) (tail (var x))))
EXPR (call assert_eq (var result) (int 7))
EXPR (call assert_eq (var x) (int 0))
EXPR (call assert_eq (orelse (wrap some opt:i64 (int 8)) (block (ret (int 2)))) (int 8))
LET answer i64 (ifexpr i64 (bool 1) (block (let n i64 (int 0)) (while (bool 1) (block (set n (bin + (var n) (int 1))) (if (bin == (var n) (int 1)) (block (continue)) (block (break))))) (tail (var n))) (block (ret (int 3))))
EXPR (call assert_eq (var answer) (int 2))
EXPR (call assert_eq (ifexpr i64 (bool 0) (int 0) (block (expr (call println (str "else tail"))) (tail (int 12)))) (int 12))
EXPR (catch (wrap err res:void:Failure (enum Failure Bad 0)) _ Failure (block (expr (call println (str "void handler")))))
EXPR (catch (wrap err res:void:Failure (enum Failure Bad 0)) _ Failure (block (tail (call println (str "void tail")))))
RET (int 0)
ENDFN
)", "catch return\ncatch defer\nouter defer\ncatch tail\nfallback defer\nelse tail\nvoid handler\nvoid tail\n");
}

void test_kir_v2_match_expression_blocks() {
    const char* kir = R"(KIR 2
ENUM Failure Bad(i64) Unavailable
ENUM Choice Payload(i64) Other Last
FN recover i64
LET r res:i64:Failure (wrap err res:i64:Failure (enum Failure Bad 0 (int 13)))
RET (catch (var r) e Failure (block (expr (call println (str "recover"))) (match void (var e) (arm variant:Failure:0:n:i64 (block (ret (var n)))) (arm variant:Failure:1 (block (ret (int -1)))))))
ENDFN
FN choose i64 input:opt:i64
LET answer i64 (match_expr i64 (var input) (arm some:n:i64 (block (let total i64 (var n)) (for i (int 1) (int 3) 1 (block (set total (bin + (var total) (var i))))) (expr (call println (str "some arm"))) (tail (var total)))) (arm none (block (let zero i64 (int 0)) (expr (call println (str "none arm"))) (tail (var zero)))))
RET (var answer)
ENDFN
FN guarded str n:i64
RET (match_expr str (var n) (default (block (tail (ifexpr str (bin > (var n) (int 10)) (str "guard true") (str "guard fallback"))))))
ENDFN
FN guarded_enum i64 c:Choice
RET (match_expr i64 (var c) (arm variant:Choice:1 (int 3)) (default (ifexpr i64 (match_expr bool (var c) (arm variant:Choice:0:n:i64 (bin > (var n) (int 0))) (default (bool 0))) (match_expr i64 (var c) (arm variant:Choice:0:n:i64 (var n))) (match_expr i64 (var c) (arm variant:Choice:0 (int 0)) (default (match_expr i64 (var c) (arm variant:Choice:2 (int -1))))))))
ENDFN
FN main i64
EXPR (call assert_eq (call recover) (int 13))
EXPR (call assert_eq (call choose (wrap some opt:i64 (int 36))) (int 42))
EXPR (call assert_eq (call choose (wrap none opt:i64)) (int 0))
EXPR (call println (call guarded (int 15)))
EXPR (call println (call guarded (int 3)))
EXPR (call assert_eq (call guarded_enum (enum Choice Payload 0 (int 7))) (int 7))
EXPR (call assert_eq (call guarded_enum (enum Choice Payload 0 (int -7))) (int 0))
EXPR (call assert_eq (call guarded_enum (enum Choice Other 1)) (int 3))
EXPR (call assert_eq (call guarded_enum (enum Choice Last 2)) (int -1))
RET (int 0)
ENDFN
)";
    const char* output = "recover\nsome arm\nnone arm\nguard true\nguard fallback\n";
    run_kir_v2("match_expr_blocks", kir, output);
    run_kir_v2("match_expr_blocks_release", kir, output, true);
}

void test_kir_v2_with_expression_blocks() {
    const char* kir = R"(KIR 2
ENUM Failure Bad
STRUCT Node n:i64
FN fail res:i64:Failure
RET (wrap err res:i64:Failure (enum Failure Bad 0))
ENDFN
FN guarded res:i64:Failure a:mem
DEFER
EXPR (call assert_eq (orelse (ctx_get 42 i64) (int -1)) (int -1))
EXPR (call println (str "outer defer"))
ENDDEFER
RET (wrap ok res:i64:Failure (with_expr i64 (mem (var a)) (ctx 42 (int 11)) (ctx 43 (orelse (ctx_get 42 i64) (int -1))) (block (defer (block (expr (call assert_eq (orelse (ctx_get 43 i64) (int -1)) (int 11))) (expr (call println (str "inner defer"))))) (let node heap:Node (new (struct Node n=(int 9)))) (tail (ifexpr i64 (bool 1) (block (tail (try (call fail)))) (int 0))))))
ENDFN
FN early i64 a:mem
RET (bin + (with_expr i64 (mem (var a)) (ctx 42 (int 23)) (block (ret (orelse (ctx_get 42 i64) (int -1))))) (int 100))
ENDFN
FN main i64
LET a mem (call arena_create (int 4096))
DEFER
EXPR (call arena_destroy (var a))
ENDDEFER
LET total i64 (with_expr i64 (mem (var a)) (ctx 42 (int 12)) (block (let node heap:Node (new (struct Node n=(int 30)))) (defer (block (set (field (var node) n 0) (int 0)) (expr (call assert_eq (orelse (ctx_get 42 i64) (int -1)) (int 12))))) (tail (bin + (field (var node) n 0) (orelse (ctx_get 42 i64) (int -1))))))
EXPR (call assert_eq (var total) (int 42))
EXPR (call assert_eq (call early (var a)) (int 23))
EXPR (call assert_eq (catch (call guarded (var a)) _ Failure (int 7)) (int 7))
EXPR (call assert_eq (orelse (ctx_get 42 i64) (int -1)) (int -1))
EXPR (call assert_eq (orelse (ctx_get 43 i64) (int -1)) (int -1))
LET root heap:Node (new (struct Node n=(int 0)))
EXPR (call assert_eq (call arena_live (var a)) (int 2))
EXPR (with_expr void (mem none) (ctx 42 (int 11)) (block (block (expr (call assert_eq (orelse (ctx_get 42 i64) (int -1)) (int 11))))))
EXPR (with_expr void none (block))
RET (int 0)
ENDFN
)";
    const char* output = "inner defer\nouter defer\n";
    run_kir_v2("with_expr_blocks", kir, output);
    run_kir_v2("with_expr_blocks_release", kir, output, true);
}

void test_kir_v2_traits() {
    const char* kir = R"(KIR 2
FN main i64
EXPR (call print_str (call keel_argv (int 1)))
LET source Counter (struct Counter n=(int 39))
LET value dyn:Read (make_dyn Read Counter (var source))
EXPR (call assert_eq (call read (var value)) (int 42))
LET p heap:Counter (new (var source))
LET dynamic dyn:Read (make_dyn Read Counter (var p))
EXPR (dyn_call Read 1 void (var dynamic))
RET (int 0)
ENDFN
VTABLE read_counter Read Counter get announce
TRAIT Read [get(i64)->i64 announce()->void]
STRUCT Counter n:i64
EXT keel_println void String
EXT keel_argv str i64
FN get i64 self:Counter offset:i64
RET (bin + (field (var self) n 0) (var offset))
ENDFN
FN announce void self:ref:Counter
EXPR (call keel_println (str "dynamic"))
RET (void)
ENDFN
FN read i64 value:dyn:Read
RET (dyn_call Read 0 i64 (var value) (int 3))
ENDFN
)";
    run_kir_v2("dyn", kir, "dynamic\n");
    run_kir_v2("dyn_release", kir, "dynamic\n", true);
}

void test_kir_deserialization_errors() {
    struct Test {
        const char* name;
        const char* kir;
    };
    const Test tests[] = {
        {"unknown version", "KIR 99\nFN main i64\nRET (int 0)\nENDFN\n"},
        {"missing header", "FN main void\nENDFN\n"},
        {"field index out of range", "KIR 2\nSTRUCT P x:i64\nFN main void\nEXPR (field (struct P) x 1)\nENDFN\n"},
        {"field name and index disagree", "KIR 2\nSTRUCT P x:i64 y:i64\nFN main void\nEXPR (field (struct P) x 1)\nENDFN\n"},
        {"variant index out of range", "KIR 2\nENUM E X\nFN main void\nEXPR (enum E X 1)\nENDFN\n"},
        {"variant payload arity", "KIR 2\nENUM E X(i64)\nFN main void\nEXPR (enum E X 0)\nENDFN\n"},
        {"unknown struct", "KIR 2\nSTRUCT P p:struct:Missing\n"},
        {"unknown enum", "KIR 2\nFN main void\nEXPR (enum Missing X 0)\nENDFN\n"},
        {"unknown trait", "KIR 2\nFN f void x:dyn:Missing\nENDFN\n"},
        {"unknown vtable method", "KIR 2\nTRAIT T get()->i64\nSTRUCT S\nVTABLE v T S missing\n"},
        {"invalid dyn call index", "KIR 2\nTRAIT T get()->i64\nFN f i64 x:dyn:T\nRET (dyn_call T 2 i64 (var x))\nENDFN\n"},
        {"bad call arity", "KIR 2\nFN main void\nEXPR (call print_i64)\nENDFN\n"},
        {"extra expression operand", "KIR 2\nFN main void\nEXPR (int 1 2)\nENDFN\n"},
        {"u8 scalar overflow", "KIR 2\nFN main void\nEXPR (scalar u8 256)\nENDFN\n"},
        {"i8 scalar underflow", "KIR 2\nFN main void\nEXPR (scalar i8 -129)\nENDFN\n"},
        {"negative unsigned literal", "KIR 2\nFN main void\nEXPR (scalar u16 -1)\nENDFN\n"},
        {"u64 scalar overflow", "KIR 2\nFN main void\nEXPR (scalar u64 18446744073709551616)\nENDFN\n"},
        {"f32 scalar overflow", "KIR 2\nFN main void\nEXPR (scalar f32 1e40)\nENDFN\n"},
        {"malformed float scalar", "KIR 2\nFN main void\nEXPR (scalar f64 1.5abc)\nENDFN\n"},
        {"surrogate char literal", "KIR 2\nFN main void\nEXPR (scalar char 0xD800)\nENDFN\n"},
        {"char literal above Unicode range", "KIR 2\nFN main void\nEXPR (scalar char 0x110000)\nENDFN\n"},
        {"intop on f32", "KIR 2\nFN main void\nEXPR (intop wrapping_add (scalar f32 1) (scalar f32 2))\nENDFN\n"},
        {"intop on f64", "KIR 2\nFN main void\nEXPR (intop saturating_sub (float 1) (float 2))\nENDFN\n"},
        {"intop on bool", "KIR 2\nFN main void\nEXPR (intop checked_mul (bool 1) (bool 0))\nENDFN\n"},
        {"intop on strings", "KIR 2\nFN main void\nEXPR (intop checked_add (str \"1\") (str \"2\"))\nENDFN\n"},
        {"intop with mixed signedness", "KIR 2\nFN main void\nEXPR (intop checked_add (scalar u8 1) (scalar i8 2))\nENDFN\n"},
        {"non-place assignment", "KIR 2\nFN main void\nSET (int 1) (int 2)\nENDFN\n"},
        {"wrong block closer", "KIR 2\nFN main void\nIF (bool 1)\nENDWHILE\nENDFN\n"},
        {"missing defer closer", "KIR 2\nFN main void\nDEFER\nENDFN\n"},
        {"missing function closer", "KIR 2\nFN main void\nRET\n"},
        {"duplicate ELSE", "KIR 2\nFN main void\nIF (bool 1)\nELSE\nELSE\nENDIF\nENDFN\n"},
        {"unbalanced expression", "KIR 2\nFN main void\nEXPR (call print_i64 (int 1)\nENDFN\n"},
        {"unterminated string", "KIR 2\nFN main void\nEXPR (str \"hello)\nENDFN\n"},
        {"unexpected match arm", "KIR 2\nFN main void\nMATCH (int 1)\nDEFAULT\nARM int:1\nENDMATCH\nENDFN\n"},
        {"break outside loop", "KIR 2\nFN main void\nBREAK\nENDFN\n"},
        {"inline break outside loop", "KIR 2\nFN main void\nEXPR (ifexpr void (bool 1) (block (break)) (block))\nENDFN\n"},
        {"missing value block tail", "KIR 2\nFN main i64\nRET (ifexpr i64 (bool 1) (block) (int 0))\nENDFN\n"},
        {"inline statement after tail", "KIR 2\nFN main i64\nRET (ifexpr i64 (bool 1) (block (tail (int 0)) (ret (int 1))) (int 0))\nENDFN\n"},
        {"inline return escapes defer", "KIR 2\nFN main void\nEXPR (ifexpr void (bool 1) (block (defer (block (ret)))) (block))\nENDFN\n"},
        {"inline default precedes arm", "KIR 2\nFN main i64\nRET (match_expr i64 (int 1) (default (int 0)) (arm int:1 (int 1)))\nENDFN\n"},
        {"inline match arm type mismatch", "KIR 2\nFN main i64\nRET (match_expr i64 (int 1) (default (block (tail (bool 0)))))\nENDFN\n"},
        {"incomplete integer value match", "KIR 2\nFN main i64\nRET (match_expr i64 (int 2) (arm int:1 (int 1)))\nENDFN\n"},
        {"incomplete bool value match", "KIR 2\nFN main i64\nRET (match_expr i64 (bool 0) (arm bool:1 (int 1)))\nENDFN\n"},
        {"incomplete enum value match", "KIR 2\nENUM E A B\nFN main i64\nRET (match_expr i64 (enum E B 1) (arm variant:E:0 (int 1)))\nENDFN\n"},
        {"match fallback switches scrutinees", R"(KIR 2
FN choose i64 first:bool second:bool
RET (match_expr i64 (var first) (arm bool:1 (int 1)) (default (match_expr i64 (var second) (arm bool:0 (int 0)))))
ENDFN
)"},
        {"match guard mutates its scrutinee", R"(KIR 2
FN choose i64 b:bool
RET (ifexpr i64 (match_expr bool (var b) (arm bool:1 (block (set b (bool 0)) (tail (bool 1)))) (default (bool 0))) (match_expr i64 (var b) (arm bool:1 (int 1))) (int 0))
ENDFN
)"},
        {"invalid with memory binding", "KIR 2\nFN main void\nEXPR (with_expr void (mem (int 0)) (block))\nENDFN\n"},
        {"recursive by-value layout", "KIR 2\nSTRUCT A b:opt:B\nSTRUCT B a:A\n"},
        {"KIR 1 malformed nesting", "KIR 1\nFN main void\nWHILE (bool true)\nENDIF\nENDFN\n"},
        {"KIR 1 bad arity", "KIR 1\nFN main void\nEXPR (call assert_eq (int 1))\nENDFN\n"},
    };
    namespace fs = std::filesystem;
    const auto exe = (fs::current_path() / ".kir_rejected.exe").string();
    const auto obj = (fs::current_path() / ".kir_rejected.o").string();
    for (const auto& test : tests) {
        const auto label = std::string(test.name) + " is rejected before LLVM";
        check(keel_backend_compile_kir(test.kir, exe.c_str(), obj.c_str(), 0, 0) == 2, label.c_str());
        check(!fs::exists(obj) && !fs::exists(exe), "malformed KIR leaves no build outputs");
        fs::remove(obj);
        fs::remove(exe);
    }
}

int main() {
    test_modal_activations();
    test_modal_reference_storage();
    test_nested_mutable_projections();
    test_formatter_cli_exit_codes();
    test_native_select();
    test_capturing_spawn();
    test_kir_spawn_closure();
    test_generic_channels();
    test_kir_channel_slots();
    test_restricted_const_generics();
    test_dynamic_trait_contract();
    test_dynamic_trait_metadata();
    test_wave1_metadata();
    test_wave1_trait_completeness();
    test_wave1_generic_trait_heads();
    test_wave1_effect_contracts();
    test_wave1_ownership_errors();
    test_wave1_value_and_ownership_runtime();
    test_wave1_placement_and_context_errors();
    test_wave1_placement_and_context();
    test_p1_stack_evidence();
    test_p1_cleanup();
    test_p1_isolation();
    test_typed_error_manager();
    test_p1_definition_bounds();
    test_p1_effect_forwarding();
    test_p1_field_reflection();
    test_kir_v2_wave1_reference_extensions();

    test_issue3_scalars_and_canonical_error_unions();
    test_issue4_visibility_and_bmeta();
    test_try_in_defer();
    test_issue20_manifest_and_default_dag();
    test_wave1_trait_orphan_rule();
    test_issue7_comptime_and_annotations();
    test_annotation_codegen();
    test_tail_call_after_expression_cleanup();
    test_explicit_aggregate_layout();
    test_stage0_template_execution();
    test_structural_patterns();
    test_annotation_recipes();
    test_annotation_governance();
    test_annotation_bmeta();
    test_issue8_tir_mgr_graph_and_policy();
    test_tir_last_use_storage_reuse();
    test_issue9_dual_track_and_type_metadata();
    test_issue21_step_dag_and_lazypath();
    test_issue22_build_options_and_links_native();
    test_sema_rejects_unhandled_result_and_immutable_assign();
    test_sema_rejects_move_pure_and_trait_bounds();
    test_sema_enum_alias_match_exhaustiveness();
    test_stage0_ptr_intrinsics_require_unsafe();
    test_hello_world_llvm();
    test_order_demo_llvm();
    test_full_features_demo_llvm();
    test_multifile_arena_app_llvm();

    test_m1_m2_closure_e2e();
    test_dyn_trait_vtable_dispatch();
    test_ffi_extern_c_and_unsafe();
    test_virtual_thread_ffi();
    test_keelc_test_runner();
    test_phase0_cli();
    test_minver_resolver_and_v1_v2_coexistence();
    test_sparse_registry_lockfile_and_cap_audit();
    test_context_slot_monomorphic_devirt_release_aot();
    test_context_slot_types_and_override_folding();
    test_llvm_optimization_levels();
    test_llvm_constant_arrays();
    test_llvm_integer_range_proofs();
    test_llvm_selected_aggregate_call();
    test_llvm_context_loop_hoisting();
    test_target_abi_descriptor();
    test_kir_backend_c_abi();
    test_kir_v2_structs_and_scalars();
    test_kir_v2_fixed_width_scalars();
    test_kir_v2_fixed_width_intops();
    test_kir_v2_scalar_traps();
    test_kir_v2_match();
    test_kir_v2_defers_and_loops();
    test_kir_v2_try_catch_and_context();
    test_kir_v2_branch_blocks();
    test_kir_v2_match_expression_blocks();
    test_kir_v2_with_expression_blocks();
    test_kir_v2_traits();
    test_kir_deserialization_errors();
    if (g_failed == 0) {
        std::cout << "All keelc static LLVM 23 + embedded LLD pipeline tests passed!\n";
        return 0;
    }
    std::cerr << g_failed << " pipeline test(s) failed.\n";
    return 1;
}
