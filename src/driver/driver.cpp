#include <cstdint>

#include "keel/driver/driver.hpp"
#include "keel/codegen/kir_backend.h"
#include "keel/driver/ai_context.hpp"
#include "keel/codegen/debug_decode.hpp"
#include "check_tool.hpp"
#include "c_interop.hpp"
#include "doc_tool.hpp"
#include "fmt_tool.hpp"
#include "lint_tool.hpp"
#include "lsp.hpp"
#include "native_build.hpp"
#include "semantic_tooling.hpp"
#include "tool_dispatch.hpp"

#include "keel/codegen/llvm_backend.hpp"
#include "keel/build/tidy.hpp"
#include "keel/build/build_timings.hpp"
#include "keel/common/diag.hpp"
#include "keel/common/target.hpp"
#include "keel/build/fetch.hpp"
#include "keel/build/ephemeral_probe.hpp"
#include "keel/build/global_cache.hpp"
#include "keel/build/manifest.hpp"
#include "keel/build/options.hpp"
#include "keel/build/obs_manifest.hpp"
#include "keel/build/registry.hpp"
#include "keel/build/step_dag.hpp"
#include "keel/build/wasm_chunks.hpp"
#include "keel/build/wasm_size.hpp"
#include "keel/build/wasm_split.hpp"
#include "keel/comptime/eval.hpp"
#include "keel/driver/query_session.hpp"
#include "keel/driver/stage1_bridge.hpp"
#include "keel/frontend/formatter.hpp"
#include "keel/ir/analysis.hpp"
#include "keel/ir/lower.hpp"
#include "keel/sema/bmeta.hpp"
#include "keel/sema/checker.hpp"
#include "keel/sema/json.hpp"
#include "keel/runtime/rt_mem.h"
#include "keel/runtime/rt_perf_counters.h"
#include "keel/runtime/rt_test.h"

#if KEEL_HAS_DEV_TOOLS
#include "keel/dev/dev_daemon.hpp"
#include <csignal>
#endif

extern "C" uint64_t keel_monotonic_now_ns(void);

#include <algorithm>
#include <atomic>
#include <bit>
#include <cerrno>
#include <charconv>
#include <cstdio>
#include <cstdlib>
#include <chrono>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <limits>
#include <map>
#include <memory>
#include <random>
#include <ranges>
#include <set>
#include <sstream>
#include <string_view>
#include <system_error>
#include <thread>
#include <unordered_map>
#include <unordered_set>

#if defined(_WIN32)
#include <fcntl.h>
#include <io.h>
#include <process.h>
#include <windows.h>
#elif defined(__APPLE__)
#include <crt_externs.h>
#include <fcntl.h>
#include <mach-o/dyld.h>
#include <sys/param.h>
#include <unistd.h>
#else
#include <fcntl.h>
#include <unistd.h>
#endif
#if !defined(_WIN32)
#include <sys/stat.h>
#endif

namespace keel::driver {
int run_obs_cli(int argc, char** argv);
int run_ci_governance_cli(int argc, char** argv, const std::string& compiler);
namespace {

std::string current_executable_path(const char* argv0) {
    std::string resolved;
#if defined(_WIN32)
    std::wstring buffer(32768, L'\0');
    const auto length = GetModuleFileNameW(nullptr, buffer.data(),
                                           static_cast<DWORD>(buffer.size()));
    if (length != 0 && length < buffer.size()) {
        buffer.resize(length);
        const auto bytes = WideCharToMultiByte(CP_UTF8, 0, buffer.data(), static_cast<int>(buffer.size()),
                                               nullptr, 0, nullptr, nullptr);
        if (bytes > 0) {
            resolved.resize(static_cast<std::size_t>(bytes));
            WideCharToMultiByte(CP_UTF8, 0, buffer.data(), static_cast<int>(buffer.size()),
                                resolved.data(), bytes, nullptr, nullptr);
        }
    }
#elif defined(__APPLE__)
    std::uint32_t size = 0;
    _NSGetExecutablePath(nullptr, &size);
    if (size != 0) {
        std::vector<char> buffer(size, '\0');
        if (_NSGetExecutablePath(buffer.data(), &size) == 0) {
            buffer.resize(std::char_traits<char>::length(buffer.data()));
            resolved.assign(buffer.begin(), buffer.end());
        }
    }
#else
    std::vector<char> buffer(4096);
    for (;;) {
        const auto length = ::readlink("/proc/self/exe", buffer.data(), buffer.size());
        if (length < 0) break;
        if (static_cast<std::size_t>(length) < buffer.size()) {
            resolved.assign(buffer.data(), static_cast<std::size_t>(length));
            break;
        }
        buffer.resize(buffer.size() * 2);
    }
#endif
    if (resolved.empty() && argv0 && *argv0) resolved = argv0;
    if (resolved.empty()) return {};
    std::error_code error;
    const auto absolute = std::filesystem::absolute(resolved, error);
    if (!error) return absolute.lexically_normal().string();
    return resolved;
}

bool enable_memory_sanitizer() {
#if defined(_WIN32)
    return _putenv_s("KEEL_SANITIZE_MEM", "1") == 0;
#else
    return ::setenv("KEEL_SANITIZE_MEM", "1", 1) == 0;
#endif
}

bool is_check_positional(const std::string_view argument) {
    return !argument.empty() && !argument.starts_with('-');
}

bool has_cli_option(int argc, char** argv, std::string_view option) {
    for (int i = 2; i < argc; ++i) {
        if (std::string_view(argv[i]) == "--") break;
        if (std::string_view(argv[i]) == option) return true;
    }
    return false;
}

bool has_probe_option(int argc, char** argv) {
    for (int i = 2; i < argc; ++i) {
        const std::string_view arg = argv[i];
        if (arg == "--") break;
        if (arg == "--probe" || arg.starts_with("--probe=")) return true;
    }
    return false;
}

bool check_uses_host_tool(int argc, char** argv) {
    bool watch_or_all = false;
    int positionals = 0;
    for (int i = 2; i < argc; ++i) {
        const std::string_view argument = argv[i] ? argv[i] : "";
        if (argument == "--") {
            for (++i; i < argc; ++i) {
                const std::string_view input = argv[i] ? argv[i] : "";
                if (is_check_positional(input)) ++positionals;
            }
            break;
        }
        if (argument == "--all-targets" || argument == "--watch" || argument == "--watch-once" ||
            argument.starts_with("--watch-cycles=") || argument == "..." ||
            argument.ends_with("/..."))
            watch_or_all = true;
        if (argument == "-o" || argument == "--format") {
            ++i;
            continue;
        }
        if (is_check_positional(argument)) {
            ++positionals;
            std::error_code error;
            if (std::filesystem::is_directory(argument, error) &&
                !std::filesystem::is_regular_file(std::filesystem::path(argument) / "keel.mod", error))
                watch_or_all = true;
        }
    }
    return watch_or_all || positionals > 1;
}

std::string dispatch_executable_path(int argc, char** argv) {
    const char* invoked = argc > 0 ? argv[0] : nullptr;
    const auto actual = current_executable_path(invoked);
    if (actual.empty()) return {};
    return actual;
}

// A dereference is an access to a one-field record at offset zero. Apply that
// view only at the access itself so nullable pointers keep their own layout
// in aggregates such as Option[*T].
void prepare_pointer_lowering(AstContext& ast, sema::SemaResult& semantics) {
    auto& types = semantics.types;
    const auto original_size = types.size();
    std::vector<sema::SemTypeId> deref_view(original_size, sema::kInvalidType);
    for (sema::SemTypeId id = 0; id < original_size; ++id) {
        const auto* pointer = types.raw_pointer(id);
        if (!pointer) continue;
        const auto pointee = pointer->pointee;
        types.get(id).kind = sema::HeapRefSem{pointee, true};
        if (pointee == types.void_type()) continue;
        sema::StructTypeSem storage;
        storage.name = "__keel_deref_" + std::to_string(id);
        storage.fields.push_back({"value", pointee, true});
        deref_view[id] = types.make_heap_ref(types.add({std::move(storage)}));
    }
    const auto original_exprs = ast.exprs.size();
    for (uint32_t i = 0; i < original_exprs; ++i) {
        const auto& expr = ast.exprs.get(i);
        const auto* unary = std::get_if<UnaryExpr>(&expr.kind);
        if (!unary || unary->op != TokenKind::Star) continue;
        const auto operand = unary->operand;
        const auto view = ast.add_expr({expr.span, CastExpr{operand, {}}});
        const auto record_view = [&](auto& expression_types) {
            const auto source = expression_types.find(operand.index);
            if (source != expression_types.end() && source->second < deref_view.size() &&
                deref_view[source->second] != sema::kInvalidType)
                expression_types[view.index] = deref_view[source->second];
        };
        record_view(semantics.expr_types);
        for (auto& [name, expression_types] : semantics.mono_expr_types) record_view(expression_types);
        ast.exprs.get(i).kind = FieldExpr{view, "value", {}};
    }
}

void synthesize_test_runner(LoadedProgram& prog) {
    std::vector<DeclId> extra_decls;
    std::vector<StmtId> main_stmts;
    struct CollectedTest { std::string name; ExprId body; Span span; };
    std::vector<CollectedTest> collected;
    for (auto did : prog.merged_file.decls) {
        const auto& d = prog.ast.decls.get(did.index);
        if (auto* td = std::get_if<TestDecl>(&d.kind)) {
            collected.push_back(CollectedTest{td->name, td->body, d.span});
        }
    }
    for (const auto& ct : collected) {
        std::string fn_name = "__keel_test_" + std::to_string(extra_decls.size());
        FnDecl tf;
        tf.is_pub = false;
        tf.name = fn_name;
        tf.body = ct.body;
        DeclId tfd = prog.ast.add_decl(DeclNode{ct.span, std::move(tf), "", "", std::nullopt});
        extra_decls.push_back(tfd);
        ExprId callee = prog.ast.add_expr(ExprNode{ct.span, IdentExpr{{fn_name}, {}}});
        ExprId call = prog.ast.add_expr(ExprNode{ct.span, CallExpr{callee, {}}});
        main_stmts.push_back(prog.ast.add_stmt(StmtNode{ct.span, ExprStmt{call}}));
        ExprId pcallee = prog.ast.add_expr(ExprNode{ct.span, IdentExpr{{"println"}, {}}});
        ExprId msg = prog.ast.add_expr(ExprNode{ct.span, StringExpr{"\"[PASS] " + ct.name + "\""}});
        ExprId pcall = prog.ast.add_expr(ExprNode{ct.span, CallExpr{pcallee, {msg}}});
        main_stmts.push_back(prog.ast.add_stmt(StmtNode{ct.span, ExprStmt{pcall}}));
    }
    for (auto ed : extra_decls) prog.merged_file.decls.push_back(ed);
    // Add the synthetic runner entry point.
    ExprId zero = prog.ast.add_expr(ExprNode{Span{}, IntExpr{"0"}});
    main_stmts.push_back(prog.ast.add_stmt(StmtNode{Span{}, ReturnStmt{zero}}));
    ExprId mblk = prog.ast.add_expr(ExprNode{Span{}, BlockExpr{false, std::move(main_stmts), ExprId{}}});
    TypeId i64_ty = prog.ast.add_type(TypeNode{Span{}, NamedType{{"i64"}, {}}});
    FnDecl mfn;
    mfn.name = "main";
    mfn.ret_type = i64_ty;
    mfn.body = mblk;
    prog.merged_file.decls.push_back(prog.ast.add_decl(DeclNode{Span{}, std::move(mfn), "", "", std::nullopt}));
}

comptime::ComptimeConfig semantic_config() {
    comptime::ComptimeConfig config;
    if (const auto* previews = std::getenv("KEEL_PREVIEWS")) {
        std::string_view enabled(previews);
        while (!enabled.empty()) {
            const auto comma = enabled.find(',');
            if (const auto item = enabled.substr(0, comma); !item.empty())
                config.enabled_previews.emplace(item);
            if (comma == std::string_view::npos) break;
            enabled.remove_prefix(comma + 1);
        }
    }
    return config;
}

void append_framed(std::string& bytes, std::string_view value) {
    bytes += std::to_string(value.size()) + ":";
    bytes += value;
}

sema::InputHashes semantic_inputs(const SemanticAnalysis& analysis, const SemanticQueryOptions& options) {
    const auto& program = analysis.program;
    sema::InputHashes inputs;
    for (const auto& source : program.sources)
        inputs.emplace("file:" + source->path(), sema::content_hash(source->text()));

    // Import resolution is rechecked against the filesystem for each request.
    // Record the merge order and any failed lookups as part of the dependency key.
    std::string resolution;
    append_framed(resolution, std::to_string(program.loaded_paths.size()));
    for (const auto& path : program.loaded_paths) append_framed(resolution, path);
    append_framed(resolution, std::to_string(analysis.diagnostics.diagnostics().size()));
    for (const auto& diagnostic : analysis.diagnostics.diagnostics()) {
        append_framed(resolution, diagnostic.code);
        append_framed(resolution, diagnostic.message);
        append_framed(resolution, diagnostic.hint);
        append_framed(resolution, std::to_string(diagnostic.span.offset));
        append_framed(resolution, std::to_string(diagnostic.span.length));
        append_framed(resolution, std::to_string(static_cast<unsigned>(diagnostic.severity)));
    }
    inputs.emplace("imports", sema::content_hash(resolution));

    std::string config;
    for (const bool flag : {options.syntax_only, options.dump_ast, options.synthesize_tests, options.local_lints})
        config += flag ? '1' : '0';
    append_framed(config, options.target_triple);
    append_framed(config, options.config.target_os);
    append_framed(config, options.config.target_arch);
    append_framed(config, std::to_string(options.config.pointer_width));
    append_framed(config, std::to_string(options.config.max_steps));
    append_framed(config, std::to_string(options.config.max_depth));
    std::vector<std::string_view> previews(options.config.enabled_previews.begin(), options.config.enabled_previews.end());
    std::ranges::sort(previews);
    for (const auto preview : previews) append_framed(config, preview);
    inputs.emplace("options", sema::content_hash(config));
    return inputs;
}

void print_usage(std::ostream& out) {
    out << "Usage:\n"
        << "  keelc check <file|dir|./...> [--all-targets] [--watch|--watch-once] [--watch-cycles=N]\n"
        << "  keelc check <file.keel> [--syntax-only] [--format=json] [--dump-ast] [--dump-ir] [--emit-llvm]\n"
        << "  keelc check [file|project] --ci-governance [--governance-base=<ref>] [--governance-evidence=<path>] [--json]\n"
        << "  keelc init  [dir]\n"
        << "  keelc fetch [project_dir] [--update] [--offline]\n"
        << "  keelc lsp\n"
        << "  keelc build [dir_or_file] [-o <output>] [optimization] [--release-symbols=none|line-tables]\n"
        << "              [--emit-llvm] [--dump-ir] [--wasm-chunks=single|layered] [--wasm-trace]\n"
        << "              [--wasm-split-plan=<path> [--apply-plan] [--dry-run]]\n"
        << "              [--verify-perf-lock] [--obs-anchors=explicit]\n"
        << "  keelc build --shared <file.keel> [-o <lib>] [--emit-c-header <out.h>]\n"
        << "  keelc build --emit-c-header <out.h> <file.keel>\n"
        << "  keelc emit-header <file.keel> -o <out.h>\n"
        << "  keelc bindgen <file.h> [-o <out.keel>]\n"
        << "  keelc doc     [file|dir] [--html] [--json] [-o <output>]\n"
        << "  keelc lint    [file|dir|./...] [--fix] [--format=json] [--deny-warnings]\n"
        << "                [--ai-hints|--strict-ai] [--baseline <path>|--no-baseline]\n"
        << "                [--ack <finding_id> --reason \"...\"] [--ack-all --reason \"...\"]\n"
        << "                [--update-baseline] [--show-acked]\n"
        << "  keelc tidy    [project_dir] [--check] [--format=json]\n"
        << "  keelc cache   [info|gc|verify|clean] [--global-cache-dir <dir>] [--format=json]\n"
        << "  keelc inspect <file.keel>\n"
        << "  keelc inspect ai-context <file.keel> [--symbol <name>] [--format=json]\n"
        << "  keelc run   [dir_or_file] [--sanitize=mem] [--emit-llvm] [--dump-ir] [optimization]\n"
        << "  keelc run|test <file> --probe '<spec>' [--json]\n"
        << "  keelc test  [dir_or_file] [--sanitize=mem[,quarantine]] [--doc] [--json]\n"
        << "              [--sim] [--seed=N] [--shrink] [--track-alloc=<category>]\n"
        << "  keelc bench <fixture> [--iterations=N] [--warmup=N] [--baseline <path>] [--pmu] [--json]\n"
        << "  keelc profile <fixture> [--metric <metric>] --json\n"
        << "  keelc debug decode <packet> --symbols <dir> [--json]\n"
        << "  keelc obs {overview|probe open|drill-down|causal-slice|probe close} --target <socket>\n"
        << "  keelc dev <dir> [--port <p>] [--agent-stream] [--once]\n"
        << "  keelc fmt   <file.keel> [--check] [--stdin] [--diff]\n"
        << "  keelc <tool> [args...]  (runs keel-<tool> beside keelc, in KEEL_TOOL_PATH, or in PATH)\n"
        << "Use keelc wasm pack-base --target=wasm32-unknown-unknown --out <dir> [--base-url=<url>] [--include=all|core,...].\n"
        << "Layered WASM options: --wasm-static-manifest=<path>, --wasm-base-url=<url>, --wasm-debug.\n"
        << "Optimization: -O0 (default), -O2, -O3, -Os, -Oz, or --opt=0/2/3/s/z.\n"
        << "Coroutines: --coro-mode=auto|stackful|stackless (default auto: stackful at -O0,\n"
        << "            stackless at -O2/-O3/--release; KEEL_CORO_MODE is the env fallback).\n"
        << "  --release selects -O3 unless an explicit level is supplied.\n";
}

namespace fs = std::filesystem;

struct WasmSplitBuild;
int execute_impl(const Options& options, const ModuleLoader::Overlay* overlay,
                 build::WasmChunkMode wasm_chunks = build::WasmChunkMode::Single,
                 const ProjectImportContext& project = {}, std::string_view stage1_kir = {},
                 const WasmSplitBuild* split = nullptr, const NativeProject* native = nullptr,
                 build::StepId selected = build::kInvalidStep, bool finish_script = false);
bool write_atomic(const fs::path& path, std::string_view bytes);
int run_wasm_cli(int argc, char** argv);
int run_dev_cli(int argc, char** argv);

bool validate_obs_anchors(std::string_view mode) {
    if (mode == "explicit") return true;
    if (mode == "service-boundaries") {
        std::cerr << "--obs-anchors=service-boundaries is unsupported until Tier 2 probes are emitted\n";
    } else {
        std::cerr << "invalid --obs-anchors (expected explicit)\n";
    }
    return false;
}
std::string wasm_stage1_compiler();
int run_bench(const Options& opts, const std::string& compiler);
int run_profile(const Options& opts, const std::string& compiler);
int run_test_json(int argc, char** argv);
int run_test_program(const Options& opts, const std::string& executable);
bool set_process_env(const char* key, const char* value);

void print_bench_usage(std::ostream& out) {
    out << "Usage: keelc bench <fixture> [-O0|-O2|-O3|-Os|-Oz] [--iterations=N] [--warmup=N]"
           " [--baseline <path>] [--pmu] [--json]\n";
}

int bench_cli(Options opts, int argc, char** argv) {
    for (int i = 2; i < argc; ++i) {
        const std::string_view arg = argv[i];
        if (arg == "--help" || arg == "-h") {
            print_bench_usage(std::cout);
            return 0;
        }
        if (arg == "--json") opts.json_diag = true;
        else if (arg == "--pmu") opts.bench_pmu = true;
        else if (const auto level = build::parse_opt_flag(arg)) opts.opt_level = *level;
        else if (arg.starts_with("--iterations=") || arg.starts_with("--warmup=")) {
            const bool warmup = arg.starts_with("--warmup=");
            const auto count = build::parse_cli_uint(arg.substr(arg.find('=') + 1));
            if (!count || (!warmup && *count == 0)) {
                std::cerr << "invalid bench option " << arg << '\n';
                return 2;
            }
            (warmup ? opts.bench_warmup : opts.bench_iterations) = *count;
        } else if ((arg == "--baseline" && i + 1 < argc && argv[i + 1][0] != '-') ||
                   (arg.starts_with("--baseline=") && arg.size() > 11)) {
            opts.bench_baseline = arg == "--baseline" ? argv[++i] : arg.substr(11);
        } else if (opts.input_path.empty() && !arg.empty() && !arg.starts_with('-')) {
            opts.input_path = arg;
        } else {
            std::cerr << "invalid bench argument " << arg << '\n';
            return 2;
        }
    }
    if (opts.input_path.empty()) {
        print_bench_usage(std::cerr);
        return 2;
    }
    return run_bench(opts, dispatch_executable_path(argc, argv));
}

int profile_cli(Options opts, int argc, char** argv) {
    opts.bench_iterations = 1;
    opts.bench_warmup = 0;
    opts.profile_metric = "evacuate_bytes";
    for (int i = 2; i < argc; ++i) {
        const std::string_view arg = argv[i];
        if (arg == "--json") opts.json_diag = true;
        else if (arg == "--metric" && i + 1 < argc && argv[i + 1][0] != '-') opts.profile_metric = argv[++i];
        else if (arg.starts_with("--metric=") && arg.size() > 9) opts.profile_metric = arg.substr(9);
        else if (const auto level = build::parse_opt_flag(arg)) opts.opt_level = *level;
        else if (opts.input_path.empty() && !arg.starts_with('-')) opts.input_path = arg;
        else {
            std::cerr << "usage: keelc profile <fixture> [--metric <metric>] --json\n";
            return arg == "--help" || arg == "-h" ? 0 : 2;
        }
    }
    if (opts.input_path.empty()) {
        std::cerr << "usage: keelc profile <fixture> [--metric <metric>] --json\n";
        return 2;
    }
    return run_profile(opts, dispatch_executable_path(argc, argv));
}

int debug_cli(Options opts, int argc, char** argv) {
    constexpr std::string_view usage = "Usage: keelc debug decode <packet> --symbols <dir> [--json]\n";
    if (argc == 3 && (std::string_view(argv[2]) == "--help" || std::string_view(argv[2]) == "-h")) {
        std::cout << usage;
        return 0;
    }
    if (argc < 4 || std::string_view(argv[2]) != "decode") {
        std::cerr << usage;
        return 2;
    }
    for (int i = 3; i < argc; ++i) {
        const std::string_view arg = argv[i];
        if (arg == "--help" || arg == "-h") {
            std::cout << usage;
            return 0;
        }
        if (arg == "--json") opts.json_diag = true;
        else if ((arg == "--symbols" && i + 1 < argc && argv[i + 1][0] != '-') ||
                 (arg.starts_with("--symbols=") && arg.size() > 10)) {
            opts.debug_symbols = arg == "--symbols" ? argv[++i] : arg.substr(10);
        } else if (opts.input_path.empty() && !arg.empty() && !arg.starts_with('-')) {
            opts.input_path = arg;
        } else {
            std::cerr << "invalid debug decode argument " << arg << '\n';
            return 2;
        }
    }
    if (opts.input_path.empty() || opts.debug_symbols.empty()) {
        std::cerr << usage;
        return 2;
    }
    std::cout << keel_debug_decode_packet_json(opts.input_path.c_str(), opts.debug_symbols.c_str()) << '\n';
    return 0;
}

// Tier 4 coroutine mode selected on the command line. The driver's Options
// struct is shared with the build system, so the value is mirrored into the
// environment before any backend entry point runs (including project builds
// that forward work to nested compiler passes).
std::string g_coro_mode_flag;

codegen::CoroMode selected_coro_mode() {
    if (!g_coro_mode_flag.empty()) {
        if (const auto parsed = codegen::parse_coro_mode(g_coro_mode_flag)) return *parsed;
    }
    if (const char* env = std::getenv("KEEL_CORO_MODE")) {
        if (const auto parsed = codegen::parse_coro_mode(env)) return *parsed;
    }
    return codegen::CoroMode::Auto;
}

int fetch_cli(int argc, char** argv) {
    fs::path project;
    build::FetchOptions options;
    for (int i = 2; i < argc; ++i) {
        const std::string_view arg = argv[i];
        if (arg == "--update") options.update = true;
        else if (arg == "--offline") options.offline = true;
        else if (arg == "--help" || arg == "-h") {
            std::cout << "Usage: keelc fetch [project_dir] [--update] [--offline]\n";
            return 0;
        } else if (project.empty() && !arg.empty() && !arg.starts_with('-')) {
            project = arg;
        } else {
            std::cerr << "invalid fetch argument: " << arg << '\n';
            return 2;
        }
    }
    std::string error;
    if (build::fetch_dependencies(project.empty() ? fs::path(".") : project, options, error)) return 0;
    std::cerr << "error: " << error << '\n';
    return 1;
}

ModuleLoader::Overlay dependency_overlay(const fs::path& project,
                                          const std::vector<build::DependencySource>& dependencies,
                                          NativeProject* native) {
    ModuleLoader::Overlay overlay;
    std::map<fs::path, fs::path> mapped;
    const auto mount = [&](const fs::path& root, const fs::path& relative, const fs::path& source,
                           const std::string& forwarding_import = {}) {
        const auto target = project / "src" / relative;
        // Local project files keep the normal import precedence.
        if (fs::is_regular_file(target)) return;
        const auto [prior, inserted] = mapped.emplace(target, source);
        if (!inserted && prior->second != source)
            throw std::runtime_error("ambiguous dependency module " + relative.generic_string());
        if (!inserted) return;
        const auto alias = fs::weakly_canonical(target).string();
        if (native) native->overlay_sources.emplace(alias, std::pair{root, source});
        if (!forwarding_import.empty()) {
            overlay.emplace(alias, "import " + forwarding_import + "\n");
            return;
        }
        std::ifstream input(source, std::ios::binary);
        if (!input) throw std::runtime_error("cannot open dependency source " + source.string());
        std::ostringstream text;
        text << input.rdbuf();
        if (input.bad()) throw std::runtime_error("cannot read dependency source " + source.string());
        overlay.emplace(alias, std::move(text).str());
    };
    for (const auto& dep : dependencies) {
        if (native) native->dependency_manifests.try_emplace(dep.root, dep.manifest);
        const auto source = dep.root / "src";
        if (fs::is_directory(source)) {
            for (const auto& file : fs::recursive_directory_iterator(source)) {
                if (file.is_regular_file() && file.path().extension() == ".keel")
                    mount(dep.root, fs::path(dep.alias) / file.path().lexically_relative(source), file.path());
            }
        }
        for (const auto& entry : {source / "lib.keel", source / (dep.package + ".keel"),
                                  dep.root / (dep.package + ".keel"), source / "main.keel"}) {
            if (!fs::is_regular_file(entry)) continue;
            // Give the entry the same virtual directory as its sibling modules.
            const auto leaf = entry.parent_path() == source ? entry.stem().string() : "__keel_fetch_entry";
            mount(dep.root, fs::path(dep.alias) / (leaf + ".keel"), entry);
            mount(dep.root, dep.alias + ".keel", entry, dep.alias + "." + leaf);
            break;
        }
    }
    return overlay;
}

ModuleLoader::Overlay load_project_overlay(const fs::path& root, build::Manifest& manifest,
                                           NativeProject* native = nullptr) {
    std::vector<build::DependencySource> dependencies;
    std::string error;
    if (!build::load_dependency_sources(root, manifest, dependencies, error)) throw std::runtime_error(error);
    return dependency_overlay(root, dependencies, native);
}

class ScratchDirectory {
public:
    ScratchDirectory(const fs::path& parent, std::string_view prefix) {
        std::random_device random;
        for (int i = 0; i < 16; ++i) {
            auto candidate = parent / (std::string(prefix) + std::to_string(random()));
            if (fs::create_directory(candidate)) {
                path = std::move(candidate);
                return;
            }
        }
        throw std::runtime_error("cannot create temporary directory under " + parent.string());
    }

    ScratchDirectory(const ScratchDirectory&) = delete;
    ScratchDirectory& operator=(const ScratchDirectory&) = delete;
    ~ScratchDirectory() { std::error_code ec; fs::remove_all(path, ec); }

    fs::path path;
};

void init_project(const Options& options) {
    const auto root = options.input_path.empty() ? fs::current_path() : fs::absolute(options.input_path);
    const auto canonical = fs::weakly_canonical(root);
    auto name = (canonical.has_filename() ? canonical.filename() : canonical.parent_path().filename()).string();
    for (auto& c : name) {
        if (!(c >= 'a' && c <= 'z') && !(c >= 'A' && c <= 'Z') &&
            !(c >= '0' && c <= '9')) c = '_';
    }
    if (!build::valid_package_name(name)) name = "keel_app";
    const auto source = options.init_mode == "lib" ? "src/lib.keel" : "src/main.keel";
    std::vector<fs::path> files;
    if (options.init_mode == "work") files = {"keel.work"};
    else files = {"keel.mod", source, "tests/main_test.keel"};
    for (const auto& file : files) {
        if (fs::exists(fs::symlink_status(root / file))) {
            throw std::runtime_error("package initialization would overwrite " + (root / file).string());
        }
    }
    fs::create_directories(root);
    const ScratchDirectory scratch(root, ".keel-init-");
    const auto& staging = scratch.path;
    std::string error;
    if (!build::init_package(staging.string(), name, options.init_mode, error))
        throw std::runtime_error(error);
    if (options.init_mode != "work") {
        std::ifstream input(staging / source);
        std::ostringstream contents;
        contents << input.rdbuf();
        input.close();
        write_interop_output((staging / source).string(),
            Formatter::insert_return_arrows(SourceFile(source, contents.str())));
        fs::create_directory(staging / "tests");
        write_interop_output((staging / "tests/main_test.keel").string(),
            "test \"arithmetic\" {\n    assert_eq(2 + 2, 4)\n}\n");
    }
    for (const auto& file : files) fs::create_directories((root / file).parent_path());
    std::size_t published = 0;
    try {
        for (const auto& file : files) {
            fs::copy_file(staging / file, root / file);
            ++published;
        }
    } catch (...) {
        std::error_code ec;
        for (std::size_t i = 0; i < published; ++i) fs::remove(root / files[i], ec);
        throw;
    }
}

struct ProjectInput {
    std::string source;
    build::StepId step = build::kInvalidStep;
};

struct ProjectEntry {
    ProjectInput input;
    std::string library_file;
    bool shared = false;
};

void evaluate_project_build(const Options& options, const fs::path& root, NativeProject& native,
                            build::BuildOptions& build_options, const NativeBuild::Compile& compile) {
    build::StepDag dag;
    build::BuildEvalResult evaluation;
    std::string error;
    const auto target = options.target_triple.empty() ? native_host_target() : options.target_triple;
    const build::BuildEvalDomain domain{target, native_host_target(),
        {options.define_opts.begin(), options.define_opts.end()}};
    std::ifstream input(root / "build.keel");
    std::ostringstream source;
    source << input.rdbuf();
    if (!input || !domain.evaluate(source.str(), native.manifest, dag, build_options, evaluation, error))
        throw std::runtime_error(error.empty() ? "cannot read build.keel" : error);
    native.script = std::make_unique<NativeBuild>(root, fs::path{}, std::move(dag), std::move(evaluation), compile);
}

std::vector<ProjectInput> script_test_inputs(const Options& options, const fs::path& root,
                                             NativeProject& native, const NativeBuild::Compile& compile) {
    if (!fs::is_regular_file(root / "build.keel")) return {};
    build::BuildOptions build_options;
    evaluate_project_build(options, root, native, build_options, compile);
    auto& script = *native.script;
    std::vector<ProjectInput> tests;
    for (const auto& step : script.dag.steps()) {
        if (step.kind == build::StepKind::CompileTest)
            tests.push_back({script.source(step.id).generic_string(), step.id});
    }
    return tests;
}

ProjectEntry resolve_project_entry(const Options& options, const fs::path& root,
                                   NativeProject& native, const build::DefaultStepDag& layout,
                                   const NativeBuild::Compile& compile) {
    ProjectEntry entry;
    if (fs::exists(root / "build.keel") && !options.eject_build) {
        build::BuildOptions build_options;
        evaluate_project_build(options, root, native, build_options, compile);
        auto& script = *native.script;
        const auto& evaluation = script.evaluation;
        if (options.build_help) {
            std::cout << build_options.render_help();
            return {};
        }
        fs::create_directories(root / ".keel-cache");
        write_interop_output((root / ".keel-cache/build_cfg.keel").string(), Formatter::insert_return_arrows(
            SourceFile("build_cfg.keel", build_options.emit_build_cfg_keel())));
        write_interop_output((root / ".keel-cache/graph.key").string(), evaluation.graph_key.to_hex() + "\n");
        if (evaluation.entry_step != build::kInvalidStep) {
            const auto& artifact = script.dag.steps()[evaluation.entry_step];
            entry.input = {script.source(artifact.id).generic_string(), artifact.id};
            if (artifact.kind == build::StepKind::CompileLib && !options.target_triple.starts_with("wasm")) {
                entry.library_file = "lib" + fs::path(artifact.output_path).filename().string();
                entry.shared = artifact.shared_library;
            }
        } else if (evaluation.default_target != build::kInvalidStep) {
            if (options.command == Options::Command::Build) script.run_commands(evaluation.default_target);
            return {};
        }
    } else {
        if (options.eject_build) {
            write_interop_output((root / "build.keel").string(), Formatter::insert_return_arrows(
                SourceFile("build.keel", build::eject_build_keel(native.manifest, layout))));
            return {};
        }
        entry.input.source = layout.entry_bin.empty() ? layout.entry_lib : layout.entry_bin;
    }
    if (entry.input.source.empty()) throw std::runtime_error("project has no entry source");
    return entry;
}

int execute_project(Options options, const fs::path& root, build::WasmChunkMode wasm_chunks) {
    NativeProject native;
    auto& mod = native.manifest;
    const auto overlay = load_project_overlay(root, mod, &native);
    native.flags.insert(options.define_opts.begin(), options.define_opts.end());
    const ProjectImportContext project{root.string(), mod.has_dependency_alias("x")};

    // Build scripts and applications use paths relative to the project root.
    struct RestoreDirectory {
        fs::path path = fs::current_path();
        ~RestoreDirectory() { std::error_code ec; fs::current_path(path, ec); }
    } restore;
    if (options.output_specified || options.output_path != "a.out")
        options.output_path = fs::absolute(options.output_path).string();
    if (!options.c_header_path.empty()) options.c_header_path = fs::absolute(options.c_header_path).string();
    if (!options.wasm_split_plan.empty()) options.wasm_split_plan = fs::absolute(options.wasm_split_plan).string();
    fs::current_path(root);
    const auto layout = build::synthesize_default_dag(".", mod);
    const NativeBuild::Compile compile = [&](const auto& artifact, const auto& source, const auto& output) {
        Options prerequisite;
        prerequisite.command = Options::Command::Build;
        prerequisite.input_path = source.string();
        prerequisite.output_path = output.string();
        prerequisite.output_specified = true;
        prerequisite.target_triple = artifact.target;
        prerequisite.opt_level = native_artifact_opt_level(artifact);
        prerequisite.shared_library = artifact.shared_library;
        prerequisite.static_library = artifact.kind == build::StepKind::CompileLib && !artifact.shared_library;
        if (execute_impl(prerequisite, &overlay, build::WasmChunkMode::Single, project, {}, nullptr, &native, artifact.id) != 0)
            throw std::runtime_error("failed to compile build prerequisite " + artifact.name);
    };
    if (options.command == Options::Command::Test) {
        auto tests = script_test_inputs(options, ".", native, compile);
        if (tests.empty()) {
            for (const auto& test : layout.test_files) tests.push_back({test});
        }
        if (tests.empty()) throw std::runtime_error("no tests/*_test.keel files found");
        int result = 0;
        for (const auto& test : tests) {
            options.input_path = test.source;
            if (const auto status = execute_impl(options, &overlay, wasm_chunks, project, {}, nullptr, &native, test.step);
                status != 0) result = status;
        }
        return result;
    }
    const auto entry = resolve_project_entry(options, ".", native, layout, compile);
    options.input_path = entry.input.source;
    if (options.input_path.empty()) return 0;
    if (options.command == Options::Command::Build && !options.shared_library && !entry.library_file.empty()) {
        options.shared_library = entry.shared;
        options.static_library = !entry.shared;
        if (!options.output_specified && options.output_path == "a.out") {
            fs::create_directories("keel-out/lib");
            options.output_path = "keel-out/lib/" + entry.library_file;
            options.output_specified = true;
        }
    }
    if (wasm_chunks == build::WasmChunkMode::Single &&
        options.command == Options::Command::Build && options.output_path == "a.out" &&
        !options.output_specified && !options.shared_library) {
        fs::create_directories("keel-out/bin");
        options.output_path = "keel-out/bin/" + mod.name;
        if (options.target_triple.starts_with("wasm")) options.output_path += ".wasm";
#if defined(_WIN32)
        else options.output_path += ".exe";
#endif
    }
    return execute_impl(options, &overlay, wasm_chunks, project, {}, nullptr, &native, entry.input.step, true);
}

}  // namespace

bool check_uses_host_tool_cli(int argc, char** argv) {
    return check_uses_host_tool(argc, argv);
}

const sema::BmetaSummary* SemanticAnalysis::bmeta() const {
    if (!semantics || diagnostics.has_errors()) return nullptr;
    std::call_once(bmeta_once_, [&] {
        bmeta_.emplace(sema::BmetaEmitter::emit(program.merged_file, program.ast, *semantics));
    });
    return &*bmeta_;
}

SemanticQuerySession::Engine::Publication SemanticQuerySession::analyze(
    const std::string& entry, SemanticQueryOptions options, std::stop_token subscriber,
    const ModuleLoader::Overlay* overlay) {
    if (subscriber.stop_requested()) return {};
    const auto revision = engine_.reserve_revision();
    auto pending = std::make_shared<SemanticAnalysis>();
    ModuleLoader loader(pending->diagnostics, subscriber, overlay, options.project);
    (void)loader.load(entry, pending->program);
    if (subscriber.stop_requested()) return {};

    const auto& sources = pending->program.sources;
    const auto& primary = sources.empty() ? entry : sources.front()->path();
    auto inputs = semantic_inputs(*pending, options);
    inputs.emplace("entry", sema::content_hash(primary));
    std::vector<std::string> dependencies;
    for (const auto& input : inputs) dependencies.push_back(input.first);
    auto snapshot = engine_.capture(revision, std::move(inputs));
    const auto key = "sema:" + primary;

    const auto analysis = engine_.query(snapshot, key, dependencies,
        [pending = std::move(pending), options = std::move(options)](const sema::QuerySnapshot&) mutable {
            auto& program = pending->program;
            auto& diagnostics = pending->diagnostics;
            if (options.dump_ast) {
                std::ostringstream out;
                dump_ast(program.ast, program.merged_file, out);
                pending->parsed_ast = std::move(out).str();
            }
            if (!diagnostics.has_errors() && !options.syntax_only) {
                DiagEngine annotations;
                comptime::ComptimeEngine ct(program.ast, annotations, std::move(options.config));
                ct.run_annotation_pipeline(program.merged_file);
                append_annotation_diagnostics(diagnostics, annotations);
                if (!diagnostics.has_errors()) {
                    if (options.synthesize_tests) synthesize_test_runner(program);
                    sema::Checker checker(program.ast, diagnostics, options.local_lints);
                    for (const auto& head : program.imported_impls) checker.register_external_impl(head);
                    pending->semantics.emplace(checker.check(program.merged_file));
                }
            }
            return std::shared_ptr<const SemanticAnalysis>(std::move(pending));
        }, subscriber);

    if (!analysis || subscriber.stop_requested()) return {};
    engine_.publish(snapshot, analysis);
    return {std::move(snapshot), analysis};
}

int run_cli(int argc, char** argv) {
    if (argc < 2) {
        print_usage(std::cerr);
        return 2;
    }

    Options opts;
    const std::string_view sub = argv[1];
    if (sub == "help") {
        print_usage(std::cout);
        return 0;
    }
    if (sub == "fetch") return fetch_cli(argc, argv);
    if (sub == "tidy") return build::run_tidy_cli(argc, argv);
    if (sub == "wasm") return run_wasm_cli(argc, argv);
    if (sub == "obs") return run_obs_cli(argc, argv);
    if (sub == "dev") return run_dev_cli(argc, argv);
    if (sub == "profile") return profile_cli(std::move(opts), argc, argv);
    if ((sub == "run" || sub == "test") && has_probe_option(argc, argv)) {
        const auto companion = wasm_stage1_compiler();
        if (has_stage1_analyzer() || !fs::is_regular_file(companion)) {
            std::cerr << "ephemeral probes require the Stage-1 frontend\n";
            return 2;
        }
        std::vector<const char*> arguments(argv + 1, argv + argc);
        return static_cast<int>(keel_backend_run(companion.c_str(), arguments.data(), arguments.size()));
    }
    if (sub == "cache") return build::run_cache_cli(argc, argv);
    if (sub == "fmt") return run_fmt_cli(argc, argv);
    if (sub == "doc") return run_doc_cli(argc, argv);
    if (sub == "inspect" && argc >= 3 &&
        std::string_view(argv[2] ? argv[2] : "") == "ai-context") {
        return run_inspect_ai_context_cli(argc, argv);
    }
    if (sub == "lint") {
        const auto executable = dispatch_executable_path(argc, argv);
        std::error_code error;
        if (!executable.empty() && std::filesystem::is_regular_file(executable, error))
            return run_lint_cli(argc, argv);
    }
    if (sub == "test") {
        bool doc_test = false;
        for (int i = 2; i < argc; ++i) {
            const std::string_view argument = argv[i] ? argv[i] : "";
            if (argument == "--") break;
            if (argument == "--json") return run_test_json(argc, argv);
            if (argument == "--doc") doc_test = true;
        }
        if (doc_test)
            return run_doctest_cli(argc, argv, current_executable_path(argc > 0 ? argv[0] : nullptr));
    }
    if (sub == "check" && has_cli_option(argc, argv, "--ci-governance"))
        return run_ci_governance_cli(argc, argv, has_stage1_analyzer() ? dispatch_executable_path(argc, argv) : wasm_stage1_compiler());
    if (sub == "check" && check_uses_host_tool(argc, argv))
        return run_check_cli(argc, argv, current_executable_path(argc > 0 ? argv[0] : nullptr));
    if (sub == "check") opts.command = Options::Command::Check;
    else if (sub == "build") opts.command = Options::Command::Build;
    else if (sub == "run") opts.command = Options::Command::Run;
    else if (sub == "test") opts.command = Options::Command::Test;
    else if (sub == "bench") opts.command = Options::Command::Bench;
    else if (sub == "debug") opts.command = Options::Command::Debug;
    else if (sub == "fmt") opts.command = Options::Command::Fmt;
    else if (sub == "init") opts.command = Options::Command::Init;
    else if (sub == "emit-header") opts.command = Options::Command::EmitHeader;
    else if (sub == "bindgen") opts.command = Options::Command::Bindgen;
    else if (sub == "doc") opts.command = Options::Command::Doc;
    else if (sub == "lint") opts.command = Options::Command::Lint;
    else if (sub == "inspect") opts.command = Options::Command::Inspect;
    else if (sub == "lsp") opts.command = Options::Command::Lsp;
    else {
        if (const auto status =
                dispatch_external_tool(sub, dispatch_executable_path(argc, argv), argc, argv))
            return *status;
        std::cerr << "unknown command: " << sub << "\n";
        print_usage(std::cerr);
        return 2;
    }

    if (opts.command == Options::Command::Bench) return bench_cli(std::move(opts), argc, argv);
    if (opts.command == Options::Command::Debug) return debug_cli(std::move(opts), argc, argv);

    auto wasm_chunks = build::WasmChunkMode::Single;
    int start_i = 2;
    if (argc >= 3 && std::string_view(argv[2]).size() > 0 && argv[2][0] != '-') {
        opts.input_path = argv[2];
        start_i = 3;
    }
    for (int i = start_i; i < argc; ++i) {
        const std::string_view arg = argv[i];
        if (arg == "--syntax-only") {
            opts.syntax_only = true;
        } else if (arg == "--format=json" || arg == "--json") {
            opts.json_diag = true;
        } else if (arg == "--dump-ast") {
            opts.dump_ast = true;
        } else if (arg == "--dump-ir") {
            opts.dump_ir = true;
        } else if (arg == "--emit-llvm") {
            opts.emit_llvm = true;
        } else if (arg == "--check") {
            opts.fmt_check = true;
        } else if (opts.input_path.empty() && !arg.empty() && !arg.starts_with('-')) {
            opts.input_path = arg;
        } else if (arg == "--emit-c-header" && opts.command == Options::Command::Build && i + 1 < argc) {
            opts.c_header_path = argv[++i];
        } else if (arg.starts_with("--emit-c-header=") && opts.command == Options::Command::Build) {
            opts.c_header_path = std::string(arg.substr(16));
        } else if ((arg == "--sanitize=mem" &&
                    (opts.command == Options::Command::Run || opts.command == Options::Command::Test)) ||
                   (arg == "--sanitize=mem,quarantine" && opts.command == Options::Command::Test)) {
            if (!enable_memory_sanitizer()) {
                std::cerr << "error: cannot set KEEL_SANITIZE_MEM\n";
                return 2;
            }
            opts.sanitize_quarantine |= arg == "--sanitize=mem,quarantine";
        } else if (arg.starts_with("--release-symbols=") && opts.command == Options::Command::Build) {
            const auto mode = build::parse_release_symbols(arg.substr(18));
            if (!mode) {
                std::cerr << "invalid --release-symbols (expected none|line-tables)\n";
                return 2;
            }
            opts.release_symbols = *mode;
        } else if (arg == "--emit-bmeta") {
            opts.emit_bmeta = true;
        } else if (arg == "--emit-mgr-graph") {
            opts.emit_mgr_graph = "mermaid";
        } else if (arg.starts_with("--emit-mgr-graph=")) {
            opts.emit_mgr_graph = std::string(arg.substr(17));
        } else if (arg == "--eject-build") {
            opts.eject_build = true;
        } else if (arg == "--release") {
            opts.release_opt = true;
        } else if (arg.starts_with("--coro-mode=")) {
            const std::string_view value = arg.substr(12);
            if (!codegen::parse_coro_mode(value)) {
                std::cerr << "invalid --coro-mode `" << value
                          << "` (expected auto|stackful|stackless)\n";
                return 2;
            }
            g_coro_mode_flag = std::string(value);
#if defined(_WIN32)
            _putenv_s("KEEL_CORO_MODE", g_coro_mode_flag.c_str());
#else
            ::setenv("KEEL_CORO_MODE", g_coro_mode_flag.c_str(), 1);
#endif
        } else if (const auto level = build::parse_opt_flag(arg)) {
            opts.opt_level = *level;
        } else if (arg == "--wasm-debug") {
            opts.wasm_debug = true;
        } else if (arg.starts_with("--wasm-static-manifest=") && arg.size() > 23) {
            opts.wasm_static_manifest = arg.substr(23);
        } else if (arg.starts_with("--wasm-base-url=") && arg.size() > 16) {
            opts.wasm_base_url = arg.substr(16);
        } else if (arg == "--help" || arg == "-h") {
            opts.build_help = true;
        } else if (arg == "--system-libs") {
            opts.system_libs = true;
        } else if (arg == "--shared") {
            opts.shared_library = true;
        } else if (arg.starts_with("--seed=") && opts.command == Options::Command::Test) {
            opts.test_seed = build::parse_cli_uint(arg.substr(7));
            if (!opts.test_seed) {
                std::cerr << "invalid --seed (expected an unsigned 64-bit integer)\n";
                return 2;
            }
        } else if (arg == "--sim" && opts.command == Options::Command::Test) {
            opts.test_sim = true;
        } else if (arg == "--shrink" && opts.command == Options::Command::Test) {
            opts.test_shrink = true;
        } else if (arg.starts_with("--track-alloc=") && arg.size() > 14 && opts.command == Options::Command::Test) {
            opts.track_alloc = arg.substr(14);
        } else if (arg.starts_with("--target=")) {
            opts.target_triple = std::string(arg.substr(9));
        } else if (arg == "--wasm-trace") {
            opts.wasm_trace = true;
        } else if (arg == "--verify-perf-lock" && opts.command == Options::Command::Build) {
            opts.verify_perf_lock = true;
        } else if (arg.starts_with("--obs-anchors=") && opts.command == Options::Command::Build) {
            opts.obs_anchors = arg.substr(14);
            if (!validate_obs_anchors(opts.obs_anchors)) return 2;
        } else if (arg.starts_with("--wasm-split-plan=") && arg.size() > 18) {
            opts.wasm_split_plan = arg.substr(18);
        } else if (arg == "--apply-plan") {
            opts.apply_plan = true;
        } else if (arg == "--dry-run") {
            opts.dry_run = true;
        } else if (arg.starts_with("--wasm-chunks=")) {
            const auto mode = arg.substr(14);
            if (mode == "layered") wasm_chunks = build::WasmChunkMode::Layered;
            else if (mode == "single") wasm_chunks = build::WasmChunkMode::Single;
            else {
                std::cerr << "invalid --wasm-chunks (expected single|layered)\n";
                return 2;
            }
        } else if (arg.starts_with("--link-lib=")) {
            opts.extra_libs.push_back(std::string(arg.substr(11)));
        } else if (arg.starts_with("-D") && arg.size() > 2) {
            std::string_view kv = arg.substr(2);
            size_t eq = kv.find('=');
            if (eq != std::string_view::npos) {
                opts.define_opts.emplace_back(std::string(kv.substr(0, eq)), std::string(kv.substr(eq + 1)));
            } else {
                opts.define_opts.emplace_back(std::string(kv), "true");
            }
        } else if (arg == "--lib") {
            opts.init_mode = "lib";
        } else if (arg == "--bin") {
            opts.init_mode = "bin";
        } else if (arg == "--work") {
            opts.init_mode = "work";
        } else if (arg == "-o" && i + 1 < argc) {
            opts.output_path = argv[++i];
            opts.output_specified = true;
        } else {
            std::cerr << "unknown option: " << arg << "\n";
            print_usage(std::cerr);
            return 2;
        }
    }
    if (!opts.wasm_split_plan.empty()) {
        const auto companion = wasm_stage1_compiler();
        if (has_stage1_analyzer() || !fs::is_regular_file(companion)) {
            std::cerr << "WASM split plans require the Stage-1 frontend\n";
            return 2;
        }
        std::vector<const char*> arguments(argv + 1, argv + argc);
        return static_cast<int>(keel_backend_run(companion.c_str(), arguments.data(), arguments.size()));
    }
    return execute_impl(opts, nullptr, wasm_chunks);
}

namespace {

bool is_wasm_target(const build::TargetTriple& target) {
    return target.arch == "wasm32" || target.arch == "wasm64";
}

struct WasmPackageInput {
    build::WasmPackage package;
    FileAst metadata_ast;
};

constexpr std::string_view wasm_core_package = "std.internal.rt";

fs::path wasm_core_source() {
    return fs::path(keel_backend_source_root()) / "std/internal/rt/rt.keel";
}

std::string wasm_import_package(const SourceImports& source, const ImportDecl& import,
                                const std::map<fs::path, std::string>& owners,
                                const std::map<std::string, WasmPackageInput>& packages) {
    FileAst imported;
    imported.package_path = import.path;
    const auto name = package_name(imported);
    fs::path path = fs::path(source.source_path).parent_path();
    for (const auto& part : import.path) path /= part;
    for (const auto extension : {".keel", ".bmeta"}) {
        const auto found = owners.find(path.string() + extension);
        if (found != owners.end()) return found->second;
    }
    if (packages.contains(name)) return name;
    if (name == wasm_core_package) return std::string(build::WasmChunkPlan::std_core);
    if (name == "std.io" || name == "std.build" || name == "std.meta")
        return std::string(build::WasmChunkPlan::std_core);
    // Package files can be reached by an import path whose final segment
    // names the file, even when the declaration names an enclosing package.
    std::string found;
    for (const auto& [file, owner] : owners) {
        if (file.stem() != import.path.back()) continue;
        if (!found.empty() && found != owner)
            throw std::runtime_error("ambiguous chunk owner for import `" + name + "`");
        found = owner;
    }
    if (!found.empty()) return found;
    throw std::runtime_error("no chunk owner for import `" + name + "`");
}

std::string read_wasm_input(const fs::path& path) {
    std::ifstream input(path, std::ios::binary);
    if (!input) throw std::runtime_error("cannot read `" + path.string() + "`");
    std::ostringstream bytes;
    bytes << input.rdbuf();
    if (input.bad()) throw std::runtime_error("cannot read `" + path.string() + "`");
    return std::move(bytes).str();
}

fs::path wasm_standard_source(std::string_view name) {
    if (name == build::WasmChunkPlan::std_core) return wasm_core_source();
    auto path = fs::path(keel_backend_source_root());
    while (!name.empty()) {
        const auto dot = name.find('.');
        const auto part = name.substr(0, dot);
        path /= part;
        if (dot == std::string_view::npos) return path / (std::string(part) + ".keel");
        name.remove_prefix(dot + 1);
    }
    throw std::invalid_argument("invalid WASM standard package");
}

std::string_view wasm_helper_pack(std::string_view name) {
    constexpr std::pair<std::string_view, std::string_view> packs[]{
        {"std.bytes", "bytes"}, {"std.collections", "collections"}, {"std.err", "err"}, {"std.json", "json"},
    };
    for (const auto& [package, archive] : packs)
        if (package == name) return archive;
    return {};
}

struct WasmBaseInputs {
    std::string target;
    std::string abi;
    std::string core;
    bool modular = false;
    std::map<std::string, std::string> archives;
    std::map<std::string, build::WasmPackage> standard;

    explicit WasmBaseInputs(std::string_view triple) : target(triple) {
        core = codegen::wasm_runtime_pack(triple, "micro", true);
        modular = !core.empty();
        if (!modular) core = codegen::wasm_runtime_library(triple);
        if (core.empty()) throw std::runtime_error("missing WASM runtime archive for " + target);
        auto material = "keel-wasm-abi.v9\n" + target + "\n" + (modular ? "modular\n" : "legacy\n");
        material += build::blake3_hex(read_wasm_input(core));
        if (modular) {
            for (const auto pack : {"gc", "collections", "bytes", "err", "json", "debug", "sqlite"}) {
                auto archive = codegen::wasm_runtime_pack(triple, pack, true);
                if (archive.empty()) continue;
                material += std::string(pack) + build::blake3_hex(read_wasm_input(archive));
                archives.emplace(pack, std::move(archive));
            }
        }
        abi = build::blake3_hex(material);
    }

    build::WasmPackage runtime(std::string_view name) const {
        const auto fingerprint = name == build::WasmChunkPlan::runtime ? abi : build::blake3_hex(abi + std::string(name));
        return {std::string(name), fingerprint, {{"abi", fingerprint}}, {}, {}};
    }

    const build::WasmPackage& standard_package(const std::string& name) {
        if (const auto found = standard.find(name); found != standard.end()) return found->second;
        build::WasmPackage package{.name = name};
        const auto entry = wasm_standard_source(name);
        for (const auto& file : fs::directory_iterator(entry.parent_path())) {
            if (!file.is_regular_file() || file.path().extension() != ".keel") continue;
            const auto source = read_wasm_input(file.path());
            package.sources.emplace(file.path().filename().string(), source);
            // Bundled package files declare their external dependencies as std imports.
            std::istringstream lines(source);
            for (std::string line; std::getline(lines, line);) {
                if (!line.starts_with("import std.")) continue;
                auto dependency = line.substr(7, line.find_first_of(" {\t", 7) - 7);
                if (dependency.ends_with('.')) dependency.pop_back();
                if (dependency == wasm_core_package) dependency = build::WasmChunkPlan::std_core;
                if (dependency != name && build::is_wasm_standard_package(dependency))
                    package.eager_imports.push_back(std::move(dependency));
            }
        }
        std::ranges::sort(package.eager_imports);
        const auto unique = std::ranges::unique(package.eager_imports);
        package.eager_imports.erase(unique.begin(), unique.end());
        std::vector<std::string> imports;
        for (const auto& dep : package.eager_imports)
            imports.push_back(standard_package(dep).semantic_fingerprint);
        package.semantic_fingerprint = build::WasmChunkPlanner::chunk_key(
            abi, build::opt_min_size, package.sources, std::move(imports));
        return standard.emplace(name, std::move(package)).first->second;
    }

    void add_standard(const std::string& name, std::map<std::string, build::WasmPackage>& inputs) {
        if (inputs.contains(name)) return;
        const auto& package = standard_package(name);
        inputs.emplace(name, package);
        for (const auto& dependency : package.eager_imports) add_standard(dependency, inputs);
    }
};

bool wasm_gc_method(std::string_view name) {
    return name.starts_with("LocalGcMgr__") || name.starts_with("$method.LocalGcMgr.");
}

struct WasmProgramPlan {
    build::WasmChunkPlan chunks;
    std::map<std::string, build::WasmMonoHome> specializations;
};

fs::path wasm_project_root(std::string_view input, const ProjectImportContext& project) {
    return fs::weakly_canonical(project.root.empty() ? fs::absolute(input).parent_path() : fs::path(project.root));
}

std::string trace_source_path(const fs::path& path, const fs::path& root) {
    const auto relative = fs::weakly_canonical(path).lexically_relative(root).generic_string();
    return build::wasm_split_detail::project_source(relative) ? relative : std::string{};
}

struct WasmSplitBuild {
    fs::path root;
    build::WasmSplitPlan plan;
    build::WasmTraceSymbols symbols;
    build::WasmSplitValidation validation;
    build::WasmSplitSourceVerifier verify_sources;
    bool apply = false;
};

std::optional<WasmSplitBuild> prepare_wasm_split(const fs::path& path, const fs::path& root,
                                                  bool apply, bool dry_run, ModuleLoader::Overlay& overlay,
                                                  build::WasmSplitSourceVerifier verify_sources) {
    try {
        WasmSplitBuild split{.root = root, .plan = build::WasmSplitPlan::parse(read_wasm_input(path)),
            .verify_sources = std::move(verify_sources), .apply = apply};
        const auto bundled = fs::path(path.string() + ".symbols.json");
        if (fs::is_regular_file(bundled)) {
            split.symbols = build::WasmTraceSymbols::parse(read_wasm_input(bundled));
        } else {
            const auto directory = path.has_parent_path() ? path.parent_path() : fs::path(".");
            for (const auto& file : fs::directory_iterator(directory)) {
                if (!file.is_regular_file() || !file.path().filename().string().ends_with(".symbols.json")) continue;
                try {
                    auto symbols = build::WasmTraceSymbols::parse(read_wasm_input(file.path()));
                    if (symbols.build_id == split.plan.build_id) {
                        split.symbols = std::move(symbols);
                        break;
                    }
                } catch (const std::exception&) {
                    // Adjacent symbol files can belong to other compiler tools.
                }
            }
        }
        if (split.symbols.build_id.empty()) throw std::runtime_error("missing build-matched WASM trace symbols");
        if (!split.symbols.target.empty() && split.symbols.target != wasm32_target_triple)
            throw std::runtime_error("split plan requires wasm32 trace symbols");
        split.validation = build::validate_wasm_split_plan(split.plan, split.symbols);
        if (!split.validation.ok) {
            std::cout << split.validation.json();
            return {};
        }
        build::WasmSplitSources preview;
        const auto edits = build::apply_wasm_split_plan(split.plan, split.symbols, root, true, split.verify_sources, &preview);
        if (dry_run || !edits.ok) std::cout << edits.json();
        if (!edits.ok) return {};
        for (auto& [file, source] : preview) overlay.insert_or_assign((root / file).string(), std::move(source));
        return split;
    } catch (const std::exception& error) {
        build::WasmSplitValidation result;
        result.errors.push_back({"E_SPLIT_INPUT", {}, path.string(), 0, error.what(),
            "Provide the plan and its matching trace symbols."});
        std::cout << result.json();
        return {};
    }
}

void apply_wasm_split_layout(build::WasmChunkPlan& chunks, const WasmSplitBuild& split) {
    const auto& plan = split.plan;
    if (chunks.entry != plan.entry) throw std::runtime_error("E_SPLIT_ENTRY: entry changed since profiling");
    for (const auto& name : plan.lazy_packages)
        if (!chunks.chunks.contains(name) || chunks.chunks.at(name).layer != build::WasmLayer::L2)
            throw std::runtime_error("E_SPLIT_IMPORT: projected source does not produce lazy package " + name);

    std::map<std::string, std::vector<std::string>> peers;
    for (const auto& [_, group] : plan.package_groups)
        for (const auto& name : group) peers.emplace(name, group);

    const auto expand = [&](std::vector<std::string> names, std::string_view requester) {
        std::set<std::string> selected;
        while (!names.empty()) {
            auto name = std::move(names.back());
            names.pop_back();
            if (!selected.insert(name).second) continue;
            const auto& dependencies = chunks.chunks.at(name).dependencies;
            names.insert(names.end(), dependencies.begin(), dependencies.end());
            if (const auto group = peers.find(name); group != peers.end())
                names.insert(names.end(), group->second.begin(), group->second.end());
        }
        std::vector<std::string> ids;
        for (const auto& name : chunks.order)
            if (name != requester && selected.contains(name)) ids.push_back(chunks.chunks.at(name).logical_id);
        return ids;
    };

    std::vector startup{chunks.entry};
    startup.insert(startup.end(), plan.eager_packages.begin(), plan.eager_packages.end());
    if (const auto hints = plan.prefetch_hints.find(chunks.entry); hints != plan.prefetch_hints.end())
        startup.insert(startup.end(), hints->second.begin(), hints->second.end());
    for (const auto& [name, chunk] : chunks.chunks)
        if (chunk.layer == build::WasmLayer::L0) startup.push_back(name);
    chunks.chunks.at(chunks.entry).preload = expand(std::move(startup), chunks.entry);

    for (const auto& [name, group] : peers) {
        if (name == chunks.entry) continue;
        auto roots = group;
        if (const auto hints = plan.prefetch_hints.find(name); hints != plan.prefetch_hints.end())
            roots.insert(roots.end(), hints->second.begin(), hints->second.end());
        chunks.prefetch[chunks.chunks.at(name).logical_id] = expand(std::move(roots), name);
    }
    for (const auto& [route, names] : plan.prefetch_hints) {
        if (route == chunks.entry) continue;
        chunks.prefetch[route] = expand(names, {});
        if (chunks.chunks.contains(route)) chunks.prefetch.try_emplace(chunks.chunks.at(route).logical_id, chunks.prefetch.at(route));
    }
}

int finish_wasm_split(const build::WasmChunkPlan& chunks, const fs::path& destination, const WasmSplitBuild& split) {
    auto report = split.validation;
    report.after_first_load_bytes = 0;
    const auto& entry = chunks.chunks.at(chunks.entry);
    for (const auto& [name, chunk] : chunks.chunks) {
        if (name != chunks.entry && std::ranges::find(entry.preload, chunk.logical_id) == entry.preload.end()) continue;
        const auto profiled = std::ranges::find(split.symbols.packages, name, &build::WasmTracePackage::name);
        if (chunk.external && profiled == split.symbols.packages.end())
            throw std::runtime_error("missing profiled size for external WASM chunk " + name);
        report.after_first_load_bytes += chunk.external ? profiled->raw_bytes : fs::file_size(destination / chunk.url);
    }
    report.saved_bytes = static_cast<int64_t>(report.before_first_load_bytes) - static_cast<int64_t>(report.after_first_load_bytes);
    report.saved_pct = build::wasm_split_detail::percent(static_cast<double>(report.saved_bytes), report.before_first_load_bytes);
    if (split.apply) {
        const auto edits = build::apply_wasm_split_plan(split.plan, split.symbols, split.root, false, split.verify_sources);
        std::cout << edits.json();
        if (!edits.ok) return 1;
    }
    std::cout << report.json();
    std::cerr << "WASM first load: " << report.before_first_load_bytes << " B raw before, "
              << report.after_first_load_bytes << " B after (" << report.saved_bytes << " B saved)\n";
    std::cerr << "Estimated first-load gzip delta (after minus before): "
              << report.estimated_first_load_delta_bytes << " B. "
              << report.recommendation << ". " << report.recommendation_reason << '\n';
    return 0;
}

void populate_trace_layout(build::WasmTraceSymbols& symbols, const build::WasmChunkPlan& plan) {
    symbols.entry = plan.entry;
    for (const auto& [name, chunk] : plan.chunks) {
        symbols.packages.push_back({name, chunk.layer, 0});
        for (const auto& dependency : chunk.dependencies) {
            if (std::ranges::none_of(symbols.imports, [&](const auto& import) {
                    return import.source_package == name && import.target_package == dependency;
                })) symbols.imports.push_back({{}, name, dependency, false});
        }
    }
    std::ranges::sort(symbols.imports, {}, [](const auto& import) {
        return std::tuple{import.file, import.source_package, import.target_package, import.is_lazy};
    });
}

void measure_trace_layout(build::WasmTraceSymbols& symbols, const build::WasmChunkPlan& plan,
                          const fs::path& destination) {
    for (auto& package : symbols.packages) {
        const auto bytes = read_wasm_input(destination / plan.chunks.at(package.name).url);
        package.raw_bytes = bytes.size();
        package.gzip_bytes = codegen::measure_gzip_size(bytes);
    }
    const auto loader = codegen::measure_gzip_size(read_wasm_input(destination / "keel-loader.mjs"));
    const auto host = codegen::measure_gzip_size(read_wasm_input(destination / "keel-wasm-host.mjs"));
    if (loader && host) symbols.layered_loader_gzip_bytes = *loader + *host;
}

void assign_wasm_mono_homes(WasmProgramPlan& program_plan, const LoadedProgram& program,
                            const sema::SemaResult& sema, const std::map<fs::path, std::string>& source_owners) {
    auto& plan = program_plan.chunks;
    const auto package_for = [&](std::string_view name) {
        if (name.empty()) return plan.entry;
        if (name == wasm_core_package) return std::string(build::WasmChunkPlan::std_core);
        return std::string(name);
    };
    std::set<std::pair<std::string, std::string>> public_types;
    for (const auto id : program.merged_file.decls) {
        const auto& decl = program.ast.decls.get(id.index);
        const auto owner = source_owners.find(decl.source_path);
        if (owner == source_owners.end()) continue;
        if (const auto* type = std::get_if<StructDecl>(&decl.kind); type && type->is_pub)
            public_types.emplace(owner->second, type->name);
        if (const auto* type = std::get_if<EnumDecl>(&decl.kind); type && type->is_pub)
            public_types.emplace(owner->second, type->name);
    }
    std::map<std::string, std::set<std::string>> callers;
    const auto record_callers = [&](const auto& calls) {
        for (const auto& [id, name] : calls) {
            const auto scope = program.ast.exprs.get(id).import_scope;
            if (scope) {
                const auto& path = program.ast.source_imports[scope - 1].source_path;
                if (const auto found = source_owners.find(path); found != source_owners.end())
                    callers[name].insert(found->second);
            }
        }
    };
    record_callers(sema.resolved_calls);
    for (const auto& [_, calls] : sema.mono_resolved_calls) record_callers(calls);

    std::map<std::string, std::map<std::string, std::string>> additions;
    for (const auto& mono : sema.mono_fns) {
        if (!mono.ast_fn || mono.ast_fn->is_extern || mono.ast_fn->from_metadata ||
            std::ranges::none_of(mono.type_subst, [](const auto& item) { return item.first != "Self"; }))
            continue;
        const auto* symbol = sema.symbols.lookup_fn(mono.mangled_name);
        const auto definition = package_for(symbol->defining_pkg);

        std::vector<build::WasmTypeOwner> types;
        std::unordered_set<sema::SemTypeId> visited;
        const auto collect = [&](auto&& self, sema::SemTypeId id) -> void {
            if (id >= sema.types.size() || !visited.insert(id).second) return;
            std::visit([&](const auto& type) {
                using T = std::decay_t<decltype(type)>;
                if constexpr (std::is_same_v<T, sema::StructTypeSem> || std::is_same_v<T, sema::EnumTypeSem>) {
                    const auto owner = package_for(type.defining_pkg);
                    const auto& name = type.generic_name.empty() ? type.name : type.generic_name;
                    if (plan.chunks.contains(owner)) {
                        const auto visibility = owner == build::WasmChunkPlan::std_core || owner.starts_with("std.")
                            ? build::WasmTypeVisibility::Standard
                            : public_types.contains({owner, name}) ? build::WasmTypeVisibility::Public
                                                                  : build::WasmTypeVisibility::Private;
                        types.push_back({owner, visibility});
                    }
                    for (auto arg : type.type_arguments) self(self, arg);
                } else if constexpr (std::is_same_v<T, sema::HeapRefSem> || std::is_same_v<T, sema::OptionTypeSem>) {
                    self(self, type.inner);
                } else if constexpr (std::is_same_v<T, sema::SliceTypeSem> || std::is_same_v<T, sema::FixedArraySem>) {
                    self(self, type.element);
                } else if constexpr (std::is_same_v<T, sema::RawPointerSem>) {
                    self(self, type.pointee);
                } else if constexpr (std::is_same_v<T, sema::ResultTypeSem>) {
                    self(self, type.ok);
                    self(self, type.err);
                } else if constexpr (std::is_same_v<T, sema::KeyTypeSem>) {
                    self(self, type.payload);
                } else if constexpr (std::is_same_v<T, sema::FnTypeSem>) {
                    for (auto arg : type.params) self(self, arg);
                    self(self, type.ret);
                } else if constexpr (std::is_same_v<T, sema::ErrorUnionTypeSem>) {
                    for (auto member : type.members) self(self, member);
                } else if constexpr (std::is_same_v<T, sema::DynTraitSem>) {
                    for (auto arg : type.arguments) self(self, arg);
                    for (const auto& [_, member] : type.associated) self(self, member);
                }
            }, sema.types.get(id).kind);
        };
        for (const auto& [name, type] : mono.type_subst)
            if (name != "Self") collect(collect, type);
        std::ranges::sort(types, {}, &build::WasmTypeOwner::package);

        auto callers_of_mono = callers.find(mono.mangled_name);
        if (callers_of_mono == callers.end()) {
            // Trait witnesses can instantiate a body without a direct call.
            // Keep that case local to the chunk whose vtable references it.
            program_plan.specializations.emplace(mono.mangled_name, build::WasmMonoHome{definition, true});
            continue;
        }
        if (build::is_wasm_standard_package(definition)) {
            // A client can instantiate a template with new type arguments.
            // Keep these bodies in their users instead of changing a base pack.
            program_plan.specializations.emplace(mono.mangled_name, build::WasmMonoHome{definition, true});
            for (const auto& caller : callers_of_mono->second)
                if (!plan.chunks.at(caller).is_base())
                    additions[caller].emplace(mono.mangled_name, plan.chunks.at(definition).key);
            continue;
        }
        std::optional<build::WasmMonoHome> home;
        for (const auto& caller : callers_of_mono->second) {
            auto candidate = build::WasmChunkPlanner::assign_mono_home(plan, definition, types, caller);
            if (!home || !candidate.internal) home = std::move(candidate);
        }
        program_plan.specializations.emplace(mono.mangled_name, *home);
        if (home->internal) continue;

        // The specialization's body travels with its home. Include its
        // defining sources in the key without changing logical import IDs.
        const auto& defining_chunk = plan.chunks.at(definition);
        auto& keys = additions[home->package];
        keys.emplace(mono.mangled_name, defining_chunk.key);
        if (home->package == build::WasmChunkPlan::std_core && home->package != definition) {
            for (const auto& [name, chunk] : plan.chunks) {
                if (std::ranges::find(defining_chunk.preload, chunk.logical_id) != defining_chunk.preload.end())
                    keys.emplace("source:" + name, chunk.key);
            }
        }
    }
    for (auto& [name, keys] : additions) {
        auto& chunk = plan.chunks.at(name);
        keys.emplace("base", chunk.key);
        chunk.key = build::WasmChunkPlanner::chunk_key(plan.target_abi_fingerprint,
            chunk.optimization(plan.opt_level), keys, {});
        const auto suffix = chunk.url.find('.');
        chunk.url.replace(suffix + 1, 16, chunk.key.substr(0, 16));
    }
}

WasmProgramPlan plan_wasm_chunks(const LoadedProgram& program, const sema::SemaResult& sema,
                                 WasmBaseInputs& base, const Options& options,
                                 build::WasmTraceSymbols* trace = nullptr, const fs::path& root = {}) {
    const int opt_level = options.opt_level >= 0 ? options.opt_level : options.release_opt ? 3 : 0;
    std::map<std::string, WasmPackageInput> packages;
    const std::string std_core(build::WasmChunkPlan::std_core);
    packages[std_core].package = base.standard_package(std_core);
    const auto& std_source = packages.at(std_core).package.sources.at("rt.keel");
    std::map<fs::path, std::string> owners;
    std::map<std::string_view, const SourceImports*> source_imports;
    for (const auto& source : program.ast.source_imports) source_imports[source.source_path] = &source;
    for (const auto& file : program.sources) {
        const fs::path path(file->path());
        FileAst metadata_ast;
        std::string semantic_fp;
        if (const auto it = source_imports.find(file->path()); it != source_imports.end()) {
            metadata_ast.package_path = it->second->package_path;
        } else if (path.extension() == ".bmeta") {
            build::HostBmeta metadata;
            std::string error;
            if (!build::parse_bmeta_json(file->text(), metadata, error)) throw std::runtime_error(error);
            semantic_fp = std::move(metadata.semantic_fingerprint);
            std::stringstream parts(metadata.pkg_name);
            for (std::string part; std::getline(parts, part, '.');) metadata_ast.package_path.push_back(part);
        }
        auto name = package_name(metadata_ast);
        if (name == wasm_core_package && file->text() == std_source) {
            owners.emplace(path, std_core);
            continue;
        }
        if (name.empty()) {
            name = path.stem().string();
            std::ranges::replace_if(name, [](char c) {
                return !(c >= 'a' && c <= 'z') && !(c >= 'A' && c <= 'Z') && !(c >= '0' && c <= '9');
            }, '_');
            metadata_ast.package_path = {name};
        }
        owners.emplace(path, name);
        if (trace && !build::is_wasm_base_package(name)) {
            const auto relative = trace_source_path(path, root);
            if (!relative.empty()) trace->source_hashes[relative] = build::blake3_hex(file->text());
        }
        auto& input = packages[name];
        input.package.name = name;
        if (!semantic_fp.empty()) input.package.semantic_fingerprint = std::move(semantic_fp);
        if (!input.package.sources.emplace(path.filename().generic_string(), file->text()).second)
            throw std::runtime_error("duplicate source name in chunk `" + name + "`");
        input.metadata_ast.package_path = std::move(metadata_ast.package_path);
    }
    for (const auto id : program.merged_file.decls) {
        const auto& declaration = program.ast.decls.get(id.index);
        if (const auto owner = owners.find(declaration.source_path); owner != owners.end())
            packages.at(owner->second).metadata_ast.decls.push_back(id);
        else if (const auto owner = packages.find(declaration.package_name); owner != packages.end())
            owner->second.metadata_ast.decls.push_back(id);
    }
    for (const auto& source : program.ast.source_imports) {
        const auto owner = owners.find(source.source_path);
        if (owner == owners.end()) continue;
        auto& package = packages.at(owner->second).package;
        for (const auto& import : source.imports) {
            if (import.path.empty()) continue;
            auto dependency = wasm_import_package(source, import, owners, packages);
            if (dependency == owner->second) continue;
            if (trace) trace->imports.push_back({trace_source_path(source.source_path, root),
                                               owner->second, dependency, import.is_lazy});
            auto& dependencies = import.is_lazy ? package.lazy_imports : package.eager_imports;
            dependencies.push_back(std::move(dependency));
        }
    }
    std::map<std::string, build::WasmPackage> standard;
    std::vector<std::string> runtime_packs;
    const auto references = [&](const auto& calls, const auto& predicate) {
        return std::ranges::any_of(calls, [&](const auto& call) {
            const auto scope = program.ast.exprs.get(call.first).import_scope;
            return predicate(call.second) && scope &&
                !build::is_wasm_base_package(owners.at(program.ast.source_imports[scope - 1].source_path));
        });
    };
    for (const auto pack : {"gc", "debug"}) {
        if (!base.archives.contains(pack)) continue;
        const bool gc = std::string_view(pack) == "gc";
        const auto uses_pack = [&](std::string_view name) {
            return gc ? wasm_gc_method(name) || name.starts_with("keel_local_gc_") :
                name == "keel_async_backtrace_format" || name.starts_with("keel_rt_audit_");
        };
        if ((!gc && options.wasm_debug) || references(sema.resolved_calls, uses_pack) ||
            std::ranges::any_of(sema.mono_resolved_calls, [&](const auto& calls) {
                return references(calls.second, uses_pack);
            }))
            runtime_packs.push_back("keel_rt_" + std::string(pack));
    }
    std::vector<build::WasmPackage> inputs;
    for (auto& [name, input] : packages) {
        if (build::is_wasm_standard_package(name)) {
            const auto& bundled = base.standard_package(name);
            for (const auto& [file, source] : input.package.sources) {
                const auto found = bundled.sources.find(file);
                if (found == bundled.sources.end() || found->second != source)
                    throw std::runtime_error("modified bundled WASM package `" + name + "`");
            }
            base.add_standard(name, standard);
            continue;
        }
        input.package.eager_imports.insert(input.package.eager_imports.end(), runtime_packs.begin(), runtime_packs.end());
        if (options.wasm_debug) input.package.sources.emplace("@wasm-debug", "1");
        if (input.package.semantic_fingerprint.empty()) {
            const auto metadata = sema::BmetaEmitter::emit(input.metadata_ast, program.ast, sema);
            build::HostBmeta contract;
            std::string error;
            if (!build::parse_bmeta_json(metadata.canonical_json, contract, error)) throw std::runtime_error(error);
            input.package.semantic_fingerprint = std::move(contract.semantic_fingerprint);
        }
        inputs.push_back(std::move(input.package));
    }
    for (auto& [_, package] : standard) inputs.push_back(std::move(package));
    inputs.push_back(base.runtime(build::WasmChunkPlan::runtime));
    for (const auto& pack : runtime_packs) inputs.push_back(base.runtime(pack));
    WasmProgramPlan result{build::WasmChunkPlanner::plan(
        owners.at(program.sources.front()->path()), base.abi, opt_level, std::move(inputs)), {}};
    assign_wasm_mono_homes(result, program, sema, owners);
    if (!options.wasm_static_manifest.empty()) {
        const auto manifest = build::WasmStaticManifest::parse(read_wasm_input(options.wasm_static_manifest));
        result.chunks.apply_static_manifest(manifest, base.target, options.wasm_base_url);
    }
    return result;
}

void emit_wasm_chunks(const build::WasmChunkPlan& plan, const fs::path& destination,
                      const fs::path& project_root,
                      const build::WasmChunkCompiler& compile, bool app_only = false,
                      build::WasmStaticManifest* manifest = nullptr) {
    build::ActionCache global(build::resolve_global_cache_root());
    build::ActionCache local(build::resolve_local_cache_root(project_root) / "wasm");
    const bool trace = std::getenv("KEEL_DEBUG_WASM_CACHE") != nullptr;
    for (const auto& package : plan.materialized_order()) {
        const auto& chunk = plan.chunks.at(package);
        auto& cache = chunk.layer == build::WasmLayer::L2 ? local : global;
        std::string digest, error, bytes;
        const auto hits = cache.metrics().hits;
        if (!cache.run_wasm_chunk(chunk, compile, digest, error)) throw std::runtime_error(error);
        if (trace)
            std::cerr << "[wasm-cache] " << (cache.metrics().hits > hits ? "hit " : "miss ") << package << '\n';
        if (!cache.read_blob(digest, bytes) || !write_atomic(destination / chunk.url, bytes))
            throw std::runtime_error("cannot materialize WASM chunk `" + chunk.url + "`");
        if (manifest) {
            const auto sha256 = sema::content_hash(bytes);
            manifest->packages.emplace(package, build::WasmStaticPackage{
                chunk.logical_id, chunk.package.semantic_fingerprint, chunk.key, chunk.url,
                sha256, build::WasmStaticManifest::sri(sha256), chunk.preload,
            });
        }
    }
    if (!app_only) {
        const auto loader = fs::path(keel_backend_source_root()) / "std/wasm/loader";
        for (const auto* file : {"keel-loader.mjs", "keel-wasm-host.mjs"}) {
            if (!write_atomic(destination / file, read_wasm_input(loader / file)))
                throw std::runtime_error("cannot write WASM loader file `" + std::string(file) + "`");
        }
    }
    if (manifest) {
        if (!write_atomic(destination / "keel-base-manifest.json", manifest->json()))
            throw std::runtime_error("cannot write keel-base-manifest.json");
    } else if (!write_atomic(destination / "importmap.json", plan.importmap_json())) {
        throw std::runtime_error("cannot write WASM importmap.json");
    }
}

bool needs_stage1_wasm_frontend(std::string_view name) {
    return name == "std.alloc" || name == "std.iter" || name == "std.text" || name == "std.compress";
}

std::string wasm_stage1_compiler() {
    auto path = fs::path(codegen::LlvmBackend::executable_directory()) / "keelc";
#if defined(_WIN32)
    path += ".exe";
#endif
    return path.string();
}

bool wasm_stage1_package_function(std::string_view name) {
    // Generic Keel bodies depend on the application's type arguments.
    if (name.starts_with("$method.")) name.remove_prefix(8);
    else if (name.starts_with("$impl.")) name.remove_prefix(6);
    else if (name.starts_with('$')) return false;
    auto suffix = name.find('$');
    return suffix == std::string_view::npos || name.substr(suffix) == "$place" || name.substr(suffix) == "$mut";
}

bool link_wasm_base_chunk(const WasmBaseInputs& base, const build::WasmChunkPlan& plan,
                          const build::WasmChunk& chunk, const ScratchDirectory& scratch,
                          std::string& bytes, std::string& error) {
    const auto& name = chunk.package.name;
    codegen::WasmChunkLinkage linkage{.package = name};
    codegen::KirModuleContracts contracts{.wasm_chunk = &linkage};
    const codegen::CodegenOptions options{
        .opt_level = build::opt_min_size,
        .verify_llvm = true,
        .coro_mode = codegen::CoroMode::Stackless,
        .shared_library = true,
        .target_triple = base.target,
        .contracts = &contracts,
    };
    const auto object = (scratch.path / "base.o").string();
    const auto output = (scratch.path / "base.wasm").string();
    std::vector<std::string> objects, libraries;
    if (chunk.layer == build::WasmLayer::L0) {
        if (name == build::WasmChunkPlan::runtime && !base.modular) {
            libraries = {"--export-all", "--whole-archive", base.core};
        } else {
            const auto& archive = name == build::WasmChunkPlan::runtime ? base.core : base.archives.at(name.substr(8));
            libraries.push_back("--export-dynamic");
            if (!codegen::append_wasm_archive_exports(archive, libraries, error)) return false;
        }
    } else {
        const auto entry = wasm_standard_source(name);
        codegen::LlvmBackend backend;
        if (!needs_stage1_wasm_frontend(name)) {
            SemanticQueryOptions query;
            query.config = semantic_config();
            query.config.target_os = "unknown";
            query.config.target_arch = "wasm32";
            query.config.pointer_width = 32;
            query.target_triple = base.target;
            SemanticQuerySession session;
            const auto [snapshot, result] = session.analyze(entry.string(), std::move(query));
            if (!result->semantics || result->diagnostics.has_errors()) {
                error = "cannot compile bundled `" + name + "` for Wasm";
                if (!result->program.sources.empty())
                    emit_diagnostics(result->program, *result->program.sources.front(), result->diagnostics, false, std::cerr);
                return false;
            }
            auto semantics = *result->semantics;
            // The immutable ABI also includes entries used when callers pass mutable places.
            const auto add_place_entry = [&](const FnDecl& fn, const std::string& symbol) {
                if (fn.is_pub && !fn.is_extern && std::ranges::any_of(fn.params, [](const auto& param) {
                        return param.is_mut && !param.is_move && !param.is_own;
                    })) semantics.place_functions.insert(symbol);
            };
            std::unordered_set<std::string> instances;
            for (const auto& mono : semantics.mono_fns) {
                if (std::ranges::any_of(mono.type_subst, [](const auto& item) { return item.first != "Self"; }))
                    instances.insert(mono.mangled_name);
                else if (mono.ast_fn)
                    add_place_entry(*mono.ast_fn, mono.mangled_name);
            }
            for (const auto id : result->program.merged_file.decls)
                if (const auto* fn = std::get_if<FnDecl>(&result->program.ast.decls.get(id.index).kind))
                    add_place_entry(*fn, fn->name);
            const auto module = ir::Lowerer(result->program.ast, semantics).lower(result->program.merged_file);
            for (const auto& fn : module.functions) {
                if (fn.is_extern || (base.archives.contains("gc") && wasm_gc_method(fn.name))) continue;
                const auto owner = fn.package_name == wasm_core_package ?
                    std::string(build::WasmChunkPlan::std_core) : fn.package_name;
                const auto symbol_name = std::string_view(fn.name).ends_with(".$place")
                    ? fn.name.substr(0, fn.name.size() - 7) : fn.name;
                const auto* symbol = semantics.symbols.lookup_fn(symbol_name);
                if (!symbol || !symbol->is_pub || instances.contains(symbol_name)) continue;
                if (name == owner) linkage.exports.insert(fn.name);
                else if (const auto found = plan.chunks.find(owner); found != plan.chunks.end())
                    linkage.imports.emplace(fn.name, found->second.logical_id);
            }
            if (!backend.compile_object(module, object, error, options)) return false;
            objects.push_back(object);
        }

        const auto compiler = wasm_stage1_compiler();
        const auto source = entry.string();
        const auto kir_path = scratch.path / "base.kir";
        const auto emit = "--emit-kir=" + kir_path.string();
        const auto target = "--target=" + base.target;
        const char* args[]{"check", source.c_str(), target.c_str(), emit.c_str()};
        if (keel_backend_run(compiler.c_str(), args, std::size(args)) != 0) {
            error = "cannot compile bundled `" + name + "` with the Stage-1 frontend";
            return false;
        }
        sema::TypePool types;
        ir::IrModule module;
        codegen::KirSourceLocationTable locations;
        if (!codegen::deserialize_kir_module(read_wasm_input(kir_path), types, module, error, &locations))
            return false;
        linkage.exports.clear();
        linkage.imports.clear();
        linkage.stage1_abi = true;
        for (const auto& fn : module.functions) {
            if (fn.is_extern || !wasm_stage1_package_function(fn.name) ||
                (base.archives.contains("gc") && wasm_gc_method(fn.name))) continue;
            const auto location = locations.functions.find(fn.name);
            if (location != locations.functions.end() && location->second.is_pub &&
                chunk.package.sources.contains(location->second.file))
                linkage.exports.insert(fn.name);
        }
        const auto stage1_object = (scratch.path / "base-stage1.o").string();
        if (!backend.compile_object(module, stage1_object, error, options)) return false;
        objects.push_back(stage1_object);
        const auto archive = base.archives.find(std::string(wasm_helper_pack(name)));
        if (archive != base.archives.end() && !codegen::append_wasm_archive_exports(archive->second, libraries, error))
            return false;
    }
    if (!codegen::LlvmBackend::link_wasm(objects, output, error, options, libraries)) return false;
    bytes = read_wasm_input(output);
    return true;
}

int analyze_wasm_trace_cli(int argc, char** argv) {
    constexpr std::string_view usage =
        "usage: keelc wasm analyze-trace <trace.json> --symbols <symbols.json> [--out <report.json>] [--plan-out <plan.json>]";
    fs::path trace, symbols, output, plan_output;
    for (int i = 3; i < argc; ++i) {
        const std::string_view arg = argv[i];
        const auto option = arg.substr(0, arg.find('='));
        auto* path = option == "--symbols" ? &symbols : option == "--trace" ? &trace :
            option == "--out" || option == "--output" ? &output : option == "--plan-out" ? &plan_output : nullptr;
        if (arg == "--help" || arg == "-h") {
            std::cout << usage << '\n';
            return 0;
        }
        if (path && path->empty() && arg.size() > option.size() + 1) *path = arg.substr(option.size() + 1);
        else if (path && path->empty() && arg == option && i + 1 < argc && argv[i + 1][0] != '-') *path = argv[++i];
        else if (trace.empty() && !arg.starts_with('-')) trace = arg;
        else {
            std::cerr << usage << '\n';
            return 2;
        }
    }
    if (trace.empty() || symbols.empty()) {
        std::cerr << usage << '\n';
        return 2;
    }
    try {
        const auto metadata = build::WasmTraceSymbols::parse(read_wasm_input(symbols));
        const auto report = build::analyze_wasm_trace(metadata, build::WasmRuntimeTrace::parse(read_wasm_input(trace)));
        if (!plan_output.empty()) {
            if (!write_atomic(plan_output.string() + ".symbols.json", metadata.json()) ||
                !write_atomic(plan_output, report.recommended_plan.json()))
                throw std::runtime_error("cannot write split plan and symbol snapshot `" + plan_output.string() + "`");
        }
        if (output.empty()) std::cout << report.json();
        else if (!write_atomic(output, report.json()))
            throw std::runtime_error("cannot write trace report `" + output.string() + "`");
        return 0;
    } catch (const std::exception& error) {
        std::cerr << "error: " << error.what() << '\n';
        return 1;
    }
}

int wasm_size_cli(int argc, char** argv) {
    constexpr std::string_view usage = "usage: keelc wasm size <file|dir> [--symbols <path>] [--json]\n";
    fs::path input;
    build::WasmSizeOptions options;
    bool json = false;
    for (int i = 3; i < argc; ++i) {
        const std::string_view arg = argv[i];
        if (arg == "--help" || arg == "-h") {
            std::cout << usage;
            return 0;
        }
        if (arg == "--json") json = true;
        else if (!options.trace_symbols && arg == "--symbols" && i + 1 < argc && argv[i + 1][0] != '-')
            options.trace_symbols = argv[++i];
        else if (!options.trace_symbols && arg.starts_with("--symbols=") && arg.size() > 10)
            options.trace_symbols = arg.substr(10);
        else if (input.empty() && !arg.empty() && !arg.starts_with('-')) input = arg;
        else {
            std::cerr << usage;
            return 2;
        }
    }
    if (input.empty()) {
        std::cerr << usage;
        return 2;
    }
    if (codegen::measure_gzip_size("")) {
        options.measure_gzip = [](std::span<const uint8_t> bytes) {
            return codegen::measure_gzip_size({reinterpret_cast<const char*>(bytes.data()), bytes.size()}).value();
        };
    }
    try {
        const auto report = build::analyze_wasm_size(input, options);
        std::cout << (json ? report.to_json() : report.to_human());
        return 0;
    } catch (const std::exception& error) {
        std::cerr << "error: " << error.what() << '\n';
        return 1;
    }
}

int run_wasm_cli(int argc, char** argv) {
    if (argc >= 3 && std::string_view(argv[2]) == "analyze-trace") return analyze_wasm_trace_cli(argc, argv);
    if (argc >= 3 && std::string_view(argv[2]) == "size") return wasm_size_cli(argc, argv);
    constexpr std::string_view usage =
        "usage: keelc wasm size <file|dir> [--symbols <path>] [--json]\n"
        "       keelc wasm pack-base --target=wasm32-unknown-unknown --out <dir> [--base-url=<url>] [--include=all|core,...]";
    if (argc == 3 && (std::string_view(argv[2]) == "--help" || std::string_view(argv[2]) == "-h")) {
        std::cout << usage << '\n';
        return 0;
    }
    if (argc < 3 || std::string_view(argv[2]) != "pack-base") {
        std::cerr << usage << '\n';
        return 2;
    }
    std::string target, base_url, include = "all";
    fs::path output;
    for (int i = 3; i < argc; ++i) {
        const std::string_view arg = argv[i];
        if (arg == "--out" && i + 1 < argc) output = argv[++i];
        else if (arg.starts_with("--out=")) output = arg.substr(6);
        else if (arg.starts_with("--target=")) target = arg.substr(9);
        else if (arg.starts_with("--base-url=")) base_url = arg.substr(11);
        else if (arg.starts_with("--include=")) include = arg.substr(10);
        else if (arg == "--help" || arg == "-h") {
            std::cout << usage << '\n';
            return 0;
        } else {
            std::cerr << "unknown pack-base option: " << arg << '\n' << usage << '\n';
            return 2;
        }
    }
    if (target != wasm32_target_triple || output.empty() || include.empty()) {
        std::cerr << usage << '\n';
        return 2;
    }
    try {
        WasmBaseInputs base(target);
        std::map<std::string, build::WasmPackage> standard;
        std::set<std::string> runtime{std::string(build::WasmChunkPlan::runtime)};
        if (include == "all") {
            for (const auto name : build::wasm_standard_packages) base.add_standard(std::string(name), standard);
            for (const auto name : build::wasm_runtime_packages)
                if (base.archives.contains(std::string(name.substr(8)))) runtime.emplace(name);
        } else {
            std::stringstream parts(include);
            for (std::string name; std::getline(parts, name, ',');) {
                if (name == "core") name = build::WasmChunkPlan::std_core;
                else if (name == "gc" || name == "debug") name = "keel_rt_" + name;
                else if (build::is_wasm_standard_package("std." + name)) name = "std." + name;
                if (build::is_wasm_standard_package(name)) base.add_standard(name, standard);
                else if (build::is_wasm_runtime_package(name) &&
                    (name == build::WasmChunkPlan::runtime || base.archives.contains(name.substr(8))))
                    runtime.insert(name);
                else throw std::invalid_argument("unknown or unavailable WASM base package `" + name + "`");
            }
        }
        if (!standard.empty()) base.add_standard(std::string(build::WasmChunkPlan::std_core), standard);
        std::vector<build::WasmPackage> inputs;
        for (const auto& name : runtime) inputs.push_back(base.runtime(name));
        for (auto& [_, package] : standard) inputs.push_back(std::move(package));
        const auto plan = build::WasmChunkPlanner::plan({}, base.abi, build::opt_min_size, std::move(inputs));
        build::WasmStaticManifest manifest{target, base.abi, base_url, {}};
        const ScratchDirectory scratch(fs::temp_directory_path(), "keel-wasm-base-");
        emit_wasm_chunks(plan, output, output, [&](const auto& chunk, auto& bytes, auto& error) {
            return link_wasm_base_chunk(base, plan, chunk, scratch, bytes, error);
        }, false, &manifest);
        return 0;
    } catch (const std::exception& error) {
        std::cerr << "error: " << error.what() << '\n';
        return 1;
    }
}

struct WasmChunkSymbols {
    std::unordered_map<std::string, std::string> owners;
    std::unordered_set<std::string> published;
    std::map<std::string, std::set<std::string>> relocated_definitions;
    bool stage1_abi = false;
};

void build_wasm_trace(const ir::IrModule& program, build::WasmTraceSymbols& symbols,
                      const Options& opts, codegen::CodegenOptions codegen_options,
                      const codegen::KirSourceLocationTable* locations = nullptr,
                      std::string_view keep_object = {}) {
    const auto output = opts.output_specified ? fs::path(opts.output_path) : fs::path("a.wasm");
    const auto trace_library = codegen::wasm_runtime_pack(opts.target_triple, "trace", false);
    if (trace_library.empty()) throw std::runtime_error("WASM trace runtime archive is unavailable");
    const ScratchDirectory scratch(fs::temp_directory_path(), "keel-wasm-trace-");
    const auto object = (scratch.path / "trace.o").string();
    const auto baseline = (scratch.path / "baseline.wasm").string();
    auto libraries = opts.extra_libs;
    codegen::append_wasm_runtime_libraries(opts.target_triple, libraries);
    symbols.target = opts.target_triple;
    std::ranges::sort(symbols.functions, {}, &build::WasmTraceFunction::name);
    if (symbols.functions.size() > 65536) throw std::runtime_error("WASM trace supports up to 65536 functions");
    for (auto& fn : symbols.functions) {
        const auto package = std::ranges::find(symbols.packages, fn.package, &build::WasmTracePackage::name);
        if (package != symbols.packages.end()) fn.layer = package->layer;
    }
    codegen_options.wasm_trace = &symbols;
    codegen::LlvmBackend backend;
    std::string error;
    if (!backend.compile_object(program, object, error, codegen_options, locations) ||
        !codegen::measure_wasm_trace_functions(object, symbols, error) ||
        !backend.link_wasm({object}, baseline, error, codegen_options, libraries)) throw std::runtime_error(error);
    const auto baseline_bytes = read_wasm_input(baseline);
    symbols.monolithic_app_bytes = baseline_bytes.size();
    symbols.monolithic_wasm_gzip_bytes = codegen::measure_gzip_size(baseline_bytes);
    for (auto& package : symbols.packages) {
        if (package.raw_bytes != 0) continue;
        for (const auto& fn : symbols.functions)
            if (fn.package == package.name) package.raw_bytes += fn.raw_bytes;
    }
    codegen_options.instrument_wasm_trace = true;
    libraries.push_back(trace_library);
    const auto traced_object = keep_object.empty() ? object : std::string(keep_object);
    if (!backend.compile_object(program, traced_object, error, codegen_options, locations) ||
        !backend.link_wasm({traced_object}, output.string(), error, codegen_options, libraries))
        throw std::runtime_error(error);
    symbols.build_id = symbols.fingerprint(build::blake3_hex(read_wasm_input(output)));
    if (!write_atomic(output.string() + ".symbols.json", symbols.json()))
        throw std::runtime_error("cannot write WASM trace symbols");
}

void build_wasm_program(const build::WasmChunkPlan& plan, const ir::IrModule& program,
                        const WasmChunkSymbols& symbols, const fs::path& destination, const fs::path& root,
                        const WasmBaseInputs& base, const Options& opts, codegen::KirModuleContracts effects = {}) {
    const ScratchDirectory scratch(fs::temp_directory_path(), "keel-wasm-");
    const auto& owners = symbols.owners;
    std::unordered_map<std::string, std::string> lazy_modules;
    std::unordered_set<std::string> routes;
    for (const auto& [_, chunk] : plan.chunks)
        routes.insert(chunk.package.lazy_imports.begin(), chunk.package.lazy_imports.end());
    for (const auto& [name, owner] : owners) {
        if (routes.contains(owner)) lazy_modules.emplace(name, plan.chunks.at(owner).logical_id);
    }
    const codegen::WasmChunkLinkage whole{
        .package = plan.entry, .lazy_modules = &lazy_modules, .stage1_abi = symbols.stage1_abi,
    };
    effects.wasm_chunk = &whole;
    std::string error;
    if (!routes.empty() && !codegen::infer_wasm_chunk_effects(program, wasm32_target_triple, effects, error))
        throw std::runtime_error(error);
    std::vector<std::string> chunk_libraries;
    if (const auto sqlite = base.archives.find("sqlite"); sqlite != base.archives.end())
        chunk_libraries.push_back(sqlite->second);
    emit_wasm_chunks(plan, destination, root, [&](const build::WasmChunk& chunk,
                                                  std::string& bytes, std::string& error) {
        if (chunk.is_base()) return link_wasm_base_chunk(base, plan, chunk, scratch, bytes, error);
        codegen::WasmChunkLinkage linkage{
            .package = chunk.package.name, .lazy_modules = &lazy_modules, .stage1_abi = symbols.stage1_abi,
        };
        auto contracts = effects;
        contracts.wasm_chunk = &linkage;
        const codegen::CodegenOptions options{
            .opt_level = plan.opt_level,
            .verify_llvm = true,
            .coro_mode = codegen::CoroMode::Stackless,
            .shared_library = true,
            .target_triple = base.target,
            .wasm_debug = opts.wasm_debug,
            .contracts = &contracts,
        };
        const auto object = (scratch.path / "chunk.o").string();
        const auto output = (scratch.path / "chunk.wasm").string();
        const auto relocated = symbols.relocated_definitions.find(chunk.package.name);
        for (const auto& [name, owner] : owners) {
            const bool published = symbols.published.contains(name);
            if (owner == chunk.package.name) {
                if (name == "main" || published) linkage.exports.insert(name);
            } else if (const auto it = plan.chunks.find(owner); it != plan.chunks.end()) {
                // Relocated bodies may call private helpers in their definition package.
                if (!published && (it->second.is_base() ||
                    (relocated != symbols.relocated_definitions.end() && relocated->second.contains(owner))))
                    continue;
                const auto& id = it->second.logical_id;
                linkage.imports.emplace(name, routes.contains(owner) ? "keel:lazy/" + id : id);
            }
        }
        codegen::LlvmBackend backend;
        if (!backend.compile_object(program, object, error, options)) return false;
        if (!codegen::LlvmBackend::link_wasm({object}, output, error, options, chunk_libraries)) return false;
        bytes = read_wasm_input(output);
        return true;
    }, !opts.wasm_static_manifest.empty());
}
void build_wasm_chunks(const WasmProgramPlan& program_plan, const ir::IrModule& program,
                       const sema::SemaResult& sema, const fs::path& destination, const fs::path& root,
                       const WasmBaseInputs& base, const Options& opts) {
    const auto& plan = program_plan.chunks;
    WasmChunkSymbols symbols;
    auto& owners = symbols.owners;
    for (const auto& fn : program.functions) {
        if (fn.is_extern || (base.archives.contains("gc") && wasm_gc_method(fn.name))) continue;
        const std::string owner = fn.package_name == wasm_core_package && !plan.chunks.contains(fn.package_name)
            ? std::string(build::WasmChunkPlan::std_core) : fn.package_name;
        owners.emplace(fn.name, owner.empty() ? plan.entry : owner);
    }

    for (const auto& [name, home] : program_plan.specializations) {
        for (const auto& symbol : {name, name + ".$place"}) {
            const auto owner = owners.find(symbol);
            if (owner == owners.end()) continue;
            if (home.internal) {
                owners.erase(owner);
            } else {
                if (home.package != owner->second)
                    symbols.relocated_definitions[home.package].insert(owner->second);
                owner->second = home.package;
                symbols.published.insert(symbol);
            }
        }
    }
    for (const auto& [name, _] : owners) {
        const auto symbol_name = std::string_view(name).ends_with(".$place")
            ? std::string_view(name).substr(0, name.size() - 7) : std::string_view(name);
        if (const auto* symbol = sema.symbols.lookup_fn(symbol_name); symbol && symbol->is_pub)
            symbols.published.insert(name);
    }
    build_wasm_program(plan, program, symbols, destination, root, base, opts);
}


// The Stage-1 snapshot describes the same inputs as KIR, including the resolved import paths.
int execute_wasm_stage1(const Options& opts, const ModuleLoader::Overlay* overlay,
                        const ProjectImportContext& project, std::string_view kir,
                        const WasmSplitBuild* split = nullptr) {
    if (kir.empty()) {
        const auto compiler = wasm_stage1_compiler();
        const auto opt = opts.opt_level == build::opt_size ? "s" : opts.opt_level == build::opt_min_size ? "z" :
            std::to_string(opts.opt_level >= 0 ? opts.opt_level : opts.release_opt ? 3 : 0);
        std::vector<std::string> args{opts.command == Options::Command::Build ? "build" : "check",
            opts.input_path, "--target=" + opts.target_triple, "--wasm-chunks=layered", "--opt=" + opt};
        if (opts.output_specified) args.insert(args.end(), {"-o", opts.output_path});
        if (!opts.wasm_static_manifest.empty()) args.push_back("--wasm-static-manifest=" + opts.wasm_static_manifest);
        if (!opts.wasm_base_url.empty()) args.push_back("--wasm-base-url=" + opts.wasm_base_url);
        if (opts.wasm_debug) args.push_back("--wasm-debug");
        for (const auto& [key, value] : opts.define_opts) args.push_back("-D" + key + "=" + value);
        std::vector<const char*> argv;
        for (const auto& arg : args) argv.push_back(arg.c_str());
        return static_cast<int>(keel_backend_run(compiler.c_str(), argv.data(), argv.size()));
    }

    const auto snapshot = analyze_with_stage1(opts.input_path, overlay, false);
    if (!snapshot || snapshot->files.empty()) throw std::runtime_error("cannot resolve Stage-1 WASM package graph");
    const auto input = fs::weakly_canonical(fs::absolute(opts.input_path));
    const auto resolve = [&](const fs::path& path) { return fs::weakly_canonical(input.parent_path() / path); };
    std::map<fs::path, std::string> owners;
    std::map<std::string, build::WasmPackage> packages;
    build::WasmTraceSymbols trace;
    const auto trace_root = wasm_project_root(opts.input_path, project);
    WasmBaseInputs base(opts.target_triple);
    const auto std_core = std::string(build::WasmChunkPlan::std_core);
    base.add_standard(std_core, packages);
    for (const auto& file : snapshot->files) {
        const auto path = resolve(file.path);
        auto name = file.package.empty() ? path.stem().string() : file.package;
        if (name == wasm_core_package) name = std_core;
        if (file.package.empty())
            std::ranges::replace_if(name, [](unsigned char c) {
                return !((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || c == '_');
            }, '_');
        const auto virtual_file = overlay ? overlay->find(path.string()) : ModuleLoader::Overlay::const_iterator{};
        auto source = overlay && virtual_file != overlay->end() ? virtual_file->second : read_wasm_input(path);
        owners.emplace(path, name);
        if (build::is_wasm_standard_package(name)) {
            const auto& bundled = base.standard_package(name);
            const auto found = bundled.sources.find(path.filename().string());
            if (found == bundled.sources.end() || found->second != source)
                throw std::runtime_error("modified bundled WASM package `" + name + "`");
            base.add_standard(name, packages);
        } else {
            if (opts.wasm_trace) {
                const auto relative = trace_source_path(path, trace_root);
                if (!relative.empty()) trace.source_hashes[relative] = build::blake3_hex(source);
            }
            auto& package = packages[name];
            package.name = name;
            package.sources.emplace(path.filename().string(), std::move(source));
        }
    }
    const auto& entry = owners.at(input);
    for (const auto& file : snapshot->files) {
        const auto path = resolve(file.path);
        const auto& name = owners.at(path);
        if (build::is_wasm_base_package(name)) continue;
        auto& package = packages.at(name);
        for (const auto& import : file.imports) {
            const auto provider = owners.find(resolve(import.resolved_path));
            if (provider == owners.end() || provider->second == name) continue;
            if (opts.wasm_trace) trace.imports.push_back({trace_source_path(path, trace_root), name,
                                                        provider->second, import.is_lazy});
            auto& imports = import.is_lazy ? package.lazy_imports : package.eager_imports;
            imports.push_back(provider->second);
        }
    }

    sema::TypePool types;
    ir::IrModule program;
    codegen::KirModuleContracts effects;
    codegen::KirSourceLocationTable locations;
    std::string error;
    if (!codegen::deserialize_kir_module(kir, types, program, error, &locations, &effects))
        throw std::runtime_error(error);
    WasmChunkSymbols symbols{.stage1_abi = true};
    for (auto& function : program.functions) {
        if (function.is_extern) continue;
        const auto location = locations.functions.find(function.name);
        if (location == locations.functions.end()) continue;
        const auto path = resolve(location->second.file);
        const auto owner = owners.find(path);
        if (owner == owners.end()) continue;
        function.package_name = owner->second;
        const bool standard = build::is_wasm_standard_package(owner->second);
        const bool gc_wrapper = base.archives.contains("gc") && wasm_gc_method(function.name);
        const bool published = location->second.is_pub;
        if (standard && (!published || gc_wrapper || !wasm_stage1_package_function(function.name))) continue;
        symbols.owners.emplace(function.name, owner->second);
        if (published) symbols.published.insert(function.name);
    }
    const auto references = [&](const auto& predicate) {
        return std::ranges::any_of(snapshot->references, [&](const auto& ref) {
            const auto owner = owners.find(resolve(ref.file));
            return owner != owners.end() && !build::is_wasm_base_package(owner->second) &&
                (predicate(ref.name) || predicate(ref.target_name));
        });
    };
    std::vector<std::string> packs;
    if (base.archives.contains("debug") && (opts.wasm_debug || references([](std::string_view name) {
            return name == "keel_async_backtrace_format" || name.starts_with("keel_rt_audit_");
        }))) packs.emplace_back("keel_rt_debug");
    if (base.archives.contains("gc") && references([](std::string_view name) {
            return name.starts_with("LocalGcMgr") || name.starts_with("keel_local_gc_");
        })) packs.emplace_back("keel_rt_gc");

    std::vector<build::WasmPackage> inputs;
    for (auto& [name, package] : packages) {
        if (!build::is_wasm_base_package(name)) {
            package.sources.emplace("@frontend", "stage1.v2");
            if (opts.wasm_debug) package.sources.emplace("@wasm-debug", "1");
            package.eager_imports.insert(package.eager_imports.end(), packs.begin(), packs.end());
            package.semantic_fingerprint = build::WasmChunkPlanner::chunk_key(base.abi, 0, package.sources, {});
        }
        inputs.push_back(std::move(package));
    }
    inputs.push_back(base.runtime(build::WasmChunkPlan::runtime));
    for (const auto& pack : packs) inputs.push_back(base.runtime(pack));
    auto plan = build::WasmChunkPlanner::plan(entry, base.abi, opts.opt_level, std::move(inputs));
    if (opts.wasm_trace) {
        populate_trace_layout(trace, plan);
        if (opts.target_triple == wasm32_target_triple && opts.extra_libs.empty()) {
            const ScratchDirectory baseline(fs::temp_directory_path(), "keel-wasm-trace-layout-");
            build_wasm_program(plan, program, symbols, baseline.path, trace_root, base, opts, effects);
            measure_trace_layout(trace, plan, baseline.path);
        }
        for (const auto& fn : program.functions) {
            if (fn.is_extern || fn.from_metadata || fn.package_name.empty() || !plan.chunks.contains(fn.package_name))
                continue;
            const auto& loc = locations.functions.at(fn.name);
            const auto effect = effects.may_suspend.find(fn.name);
            auto file = trace_source_path(resolve(loc.file), trace_root);
            if (file.empty()) file = fs::path(loc.file).filename().generic_string();
            trace.functions.push_back({.name = fn.name, .package = fn.package_name, .file = std::move(file),
                .line = loc.first.line, .no_suspend = effect != effects.may_suspend.end() && !effect->second,
                .is_pub = loc.is_pub});
        }
        build_wasm_trace(program, trace, opts, {.opt_level = opts.opt_level, .verify_llvm = true,
            .target_triple = opts.target_triple, .wasm_debug = opts.wasm_debug, .contracts = &effects}, &locations,
            opts.keep_object);
        return 0;
    }
    if (!opts.wasm_static_manifest.empty()) {
        const auto manifest = build::WasmStaticManifest::parse(read_wasm_input(opts.wasm_static_manifest));
        plan.apply_static_manifest(manifest, base.target, opts.wasm_base_url);
    }
    if (split) apply_wasm_split_layout(plan, *split);
    if (opts.command == Options::Command::Check) {
        std::cout << plan.importmap_json();
        return 0;
    }
    const auto root = project.root.empty() ? fs::current_path() : fs::path(project.root);
    const auto destination = opts.output_specified ? fs::path(opts.output_path) : root / "keel-out/wasm";
    build_wasm_program(plan, program, symbols, destination, root, base, opts, std::move(effects));
    return split ? finish_wasm_split(plan, destination, *split) : 0;
}

std::string observation_snapshot(const std::string& input, const ModuleLoader::Overlay* overlay) {
    auto snapshot = raw_stage1_snapshot(input, overlay);
    if (!snapshot.empty()) return snapshot;
    const auto report = detail::run_process(wasm_stage1_compiler(), {"check", fs::absolute(input).string(), "--emit-sema-json"});
    if (report.status != 0 || report.out.empty())
        throw std::runtime_error("could not collect Stage-1 semantic evidence\n" + report.err);
    return report.out;
}

std::string build_opt_name(int level) {
    if (level == build::opt_size) return "-Os";
    if (level == build::opt_min_size) return "-Oz";
    return "-O" + std::to_string(level);
}

int finish_observed_build(const Options& opts, const std::string& output, const ProjectImportContext& project,
                           const ModuleLoader::Overlay* overlay, std::span<const codegen::CoroFrameEvidence> frames,
                           const codegen::KirSourceLocationTable* locations = nullptr) {
    const auto snapshot = observation_snapshot(opts.input_path, overlay);
    const auto sema = sema::JsonReader(snapshot).read();
    for (const auto& diagnostic : sema.at("diagnostics").items())
        if (diagnostic.at("severity").text() == "error") throw std::runtime_error(std::string(diagnostic.source));
    const auto root = wasm_project_root(opts.input_path, project);
    build::ObsManifest manifest;
    manifest.anchor_mode = "explicit";
    manifest.target = opts.target_triple.empty()
        ? std::string(native_target_arch) + "-" + std::string(native_target_os) : opts.target_triple;
    manifest.build_id = codegen::executable_build_id(output);
    if (manifest.build_id.empty()) manifest.build_id = "blake3:" + build::blake3_hex(read_wasm_input(output));

    auto package = root.filename().string();
    if (const auto& files = sema.at("files").items(); !files.empty())
        package = files.front().at("package").text(package);
    if (package.empty()) package = "program";
    build::PathVirtualizer paths;
    const auto prefix = "/keel-ws/" + package;
    paths.add_mapping(root.generic_string(), prefix);
    const auto virtual_file = [&](const std::string& path) {
        if (build::obs_detail::virtual_path(path)) return path;
        const auto absolute = fs::weakly_canonical(fs::path(opts.input_path).parent_path() / path).generic_string();
        auto result = paths.virtualize(absolute);
        return build::obs_detail::virtual_path(result) ? result : prefix + "/" + fs::path(path).filename().generic_string();
    };
    std::set<uint32_t> ids;
    for (const auto& anchor : sema.at("obs_anchors").items()) {
        const auto tier = anchor.at("tier").number<unsigned>().value_or(1);
        if (tier == 2) continue;
        const auto id = anchor.at("site_id").number<uint32_t>();
        if (!id || !ids.insert(*id).second) continue;
        manifest.sites.push_back({.site_id = *id, .tier = tier, .symbol = anchor.at("qualified_name").text(),
            .virtual_file = virtual_file(anchor.at("file").text(opts.input_path)),
            .line = anchor.at("line").number<uint32_t>().value_or(0)});
    }
    for (const auto& frame : frames) {
        build::ObsSite site{.tier = 0, .symbol = frame.symbol, .virtual_file = virtual_file(opts.input_path),
            .generic_specialization = frame.generic_specialization,
            .coro_frame_bytes = frame.frame_bytes, .stackful_fallback = frame.stackful_fallback};
        if (frame.frame_bytes) site.coro_frame_includes_header_align = true;
        if (locations) {
            const auto loc = locations->functions.find(frame.symbol);
            if (loc != locations->functions.end()) {
                site.virtual_file = virtual_file(loc->second.file);
                site.line = loc->second.first.line;
            }
        }
        const auto& symbols = sema.at("symbols").items();
        const auto specialization = std::string_view(frame.generic_specialization);
        const auto name = specialization.empty() ? std::string_view(frame.symbol)
                                                 : specialization.substr(0, specialization.find('['));
        const auto symbol = std::ranges::find_if(symbols, [&](const sema::Json& row) {
            if (row.at("kind").text() != "fn") return false;
            if (row.at("qualified_name").text() == frame.symbol) return true;
            if (row.at("name").text() != name) return false;
            if (site.line == 0) return specialization.empty();
            return virtual_file(row.at("file").text()) == site.virtual_file &&
                (specialization.empty() || row.at("line").number<uint32_t>() == site.line);
        });
        if (symbol != symbols.end()) {
            site.symbol = symbol->at("qualified_name").text();
            site.virtual_file = virtual_file(symbol->at("file").text());
            site.line = symbol->at("line").number<uint32_t>().value_or(site.line);
        }
        const auto id = build::blake3_hex("coro-frame\n" + site.virtual_file + "\n" + frame.symbol);
        std::from_chars(id.data(), id.data() + 8, site.site_id, 16);
        while (site.site_id == 0 || !ids.insert(site.site_id).second) ++site.site_id;
        manifest.sites.push_back(std::move(site));
    }
    const auto manifest_path = output + ".obs-manifest.json";
    if (!write_atomic(manifest_path, manifest.to_json())) throw std::runtime_error("cannot write " + manifest_path);
    if (!opts.verify_perf_lock) return 0;

    auto lock = build::KeelPerfLock::from_json(read_wasm_input(root / "keel.perf-lock.json"));
    for (auto& rule : lock.frame_budgets) {
        build::TargetTriple target;
        if (!build::TargetTriple::parse(rule.target, target) || target.abi != "gnu") continue;
        if (target.arch == "arm64") target.arch = "aarch64";
        if (target.os.starts_with("darwin") || target.os.starts_with("macosx")) target.os = "macos";
        if (target.arch == native_target_arch && target.os == native_target_os) rule.target = manifest.target;
    }
    bool passed = true;
    for (const auto& effect : lock.check_effects(snapshot)) {
        if (effect.passed()) continue;
        std::cerr << "perf-lock: " << effect.symbol << " " << effect.effect << ": "
                  << (effect.observed ? "forbidden effect" : "missing semantic evidence") << '\n';
        passed = false;
    }
    const auto opt = build_opt_name(opts.opt_level >= 0 ? opts.opt_level : opts.release_opt ? 3 : 0);
    for (const auto& frame : lock.check_frames(manifest, manifest.target, opt)) {
        if (frame.passed) continue;
        std::cerr << "perf-lock: " << frame.symbol << ": " << frame.status;
        if (frame.coro_frame_bytes) std::cerr << " (" << *frame.coro_frame_bytes << " B)";
        std::cerr << '\n';
        passed = false;
    }
    return passed ? 0 : 1;
}

build::ProbeScalar probe_scalar(const sema::TypePool& types, sema::SemTypeId id, bool& is_signed) {
    if (id == sema::kInvalidType) return build::ProbeScalar::unsupported;
    const auto* primitive = std::get_if<sema::PrimType>(&types.get(id).kind);
    if (!primitive) return build::ProbeScalar::unsupported;
    using Kind = sema::PrimType::Kind;
    switch (primitive->kind) {
    case Kind::Bool: return build::ProbeScalar::boolean;
    case Kind::U8: case Kind::U16: case Kind::U32: return build::ProbeScalar::integer;
    case Kind::I8: case Kind::I16: case Kind::I32: case Kind::I64: case Kind::ISize:
        is_signed = true;
        return build::ProbeScalar::integer;
    default: return build::ProbeScalar::unsupported;
    }
}

struct BoundProbeSymbol {
    build::ProbeCguSymbol metadata;
    std::unordered_map<std::string, codegen::ProbeArgument> arguments;
};

BoundProbeSymbol bind_probe_symbol(const ir::IrFunction& fn, const sema::TypePool& types,
                                   std::string target, const std::string& key,
                                   const sema::Json::Array& declarations) {
    BoundProbeSymbol result{{std::move(target), fn.name, key, 0, {}}, {}};
    const auto field = [&](std::string name, sema::SemTypeId type, unsigned argument,
                           std::optional<unsigned> index, std::vector<build::ProbeFieldOrigin> origins = {}) {
        bool is_signed = false;
        const auto scalar = probe_scalar(types, type, is_signed);
        if (scalar == build::ProbeScalar::unsupported) return;
        result.metadata.fields.push_back({name, scalar, std::move(origins), false});
        result.arguments.emplace(std::move(name), codegen::ProbeArgument{argument, index, is_signed});
    };
    for (unsigned argument = 0; argument < fn.params.size(); ++argument) {
        const auto& parameter = fn.params[argument];
        if (parameter.type == sema::kInvalidType || parameter.borrowed || (argument == 0 && fn.borrow_mut_self)) continue;
        auto name = std::string_view(parameter.name);
        if (const auto suffix = name.rfind('.'); suffix != name.npos &&
            build::parse_cli_uint(name.substr(suffix + 1))) name = name.substr(0, suffix);
        field(std::string(name), parameter.type, argument, std::nullopt);
        const auto* structure = std::get_if<sema::StructTypeSem>(&types.get(parameter.type).kind);
        if (!structure || structure->transparent || structure->is_unique || structure->is_view) continue;
        const auto type = std::string_view(structure->name);
        const auto base = type.substr(0, type.find('$'));
        std::vector<std::string> owners;
        for (const auto& declaration : declarations) {
            if (declaration.at("kind").text() != "struct") continue;
            const auto name = declaration.at("name").text();
            const auto qualified = declaration.at("qualified_name").text();
            if (name != base && qualified != base && name != structure->generic_name) continue;
            const auto dot = qualified.rfind('.');
            const auto package = dot == std::string::npos ? std::string_view{} : std::string_view(qualified).substr(0, dot);
            if (structure->package_fingerprint.empty() || build::package_fingerprint(package) == structure->package_fingerprint)
                owners.push_back(qualified);
        }
        // KIR retains a package fingerprint even when the source package name
        // was omitted. An unbound aggregate has no trusted sensitivity mask.
        if (owners.empty()) continue;
        for (unsigned index = 0; index < structure->fields.size(); ++index) {
            const auto& member = structure->fields[index];
            std::vector<build::ProbeFieldOrigin> origins;
            for (const auto& owner : owners) origins.push_back({owner, index});
            field(member.name, member.type, argument, index, std::move(origins));
        }
    }
    return result;
}

void print_probe_status(std::string_view status, std::string_view data) {
    std::cout << "{\"schema_version\":1,\"build_id\":null,\"status\":" << doc_detail::json_quote(status)
              << ",\"coverage\":{\"window\":null,\"dropped\":0,\"missing\":[\"probe_capture\"]},\"data\":"
              << data << "}\n";
}

int execute_impl(const Options& opts, const ModuleLoader::Overlay* overlay,
                 build::WasmChunkMode wasm_chunks,
                 const ProjectImportContext& project, std::string_view stage1_kir, const WasmSplitBuild* split,
                 const NativeProject* native, build::StepId selected, bool finish_script) {
    const bool layered = wasm_chunks == build::WasmChunkMode::Layered;
    build::TargetTriple target;
    const bool is_wasm = build::TargetTriple::parse(opts.target_triple, target) && is_wasm_target(target);
    const bool observe = opts.verify_perf_lock || !opts.obs_anchors.empty();
    if (!opts.obs_anchors.empty() && !validate_obs_anchors(opts.obs_anchors)) return 2;
    if (observe && (is_wasm || opts.shared_library || opts.command != Options::Command::Build)) {
        std::cerr << "--obs-anchors and --verify-perf-lock require a native executable build\n";
        return 2;
    }
    if (opts.wasm_trace && (layered || opts.command != Options::Command::Build ||
        (opts.target_triple != wasm32_target_triple && opts.target_triple != "wasm64-unknown-unknown"))) {
        std::cerr << "--wasm-trace requires a monolithic wasm32 or wasm64 unknown-unknown build\n";
        return 2;
    }
    if ((!opts.wasm_split_plan.empty() && (!layered || opts.command != Options::Command::Build)) ||
        ((opts.apply_plan || opts.dry_run) && opts.wasm_split_plan.empty())) {
        std::cerr << "--wasm-split-plan requires a layered WASM build and is required by --apply-plan and --dry-run\n";
        return 2;
    }
    if (is_wasm && (opts.command == Options::Command::Run || opts.command == Options::Command::Test ||
                    opts.shared_library)) {
        std::cerr << "use keelc build with a WebAssembly target and run the output in a WebAssembly host\n";
        return 2;
    }
    if (layered && (opts.target_triple != wasm32_target_triple ||
        (opts.command != Options::Command::Build && opts.command != Options::Command::Check))) {
        std::cerr << "--wasm-chunks=layered requires wasm32-unknown-unknown and the check or build command\n";
        return 2;
    }
    if ((!opts.wasm_static_manifest.empty() && !layered) ||
        (!opts.wasm_base_url.empty() && opts.wasm_static_manifest.empty())) {
        std::cerr << "--wasm-static-manifest requires layered WASM and --wasm-base-url requires a manifest\n";
        return 2;
    }
    if (opts.command == Options::Command::Lsp) {
#if defined(_WIN32)
        const auto input_mode = _setmode(_fileno(stdin), _O_BINARY);
        const auto output_mode = _setmode(_fileno(stdout), _O_BINARY);
#endif
        SemanticQueryOptions query;
        query.config = semantic_config();
        query.target_triple = opts.target_triple;
        const auto result = LanguageServer(std::cin, std::cout, std::move(query)).run();
#if defined(_WIN32)
        if (input_mode != -1) _setmode(_fileno(stdin), input_mode);
        if (output_mode != -1) _setmode(_fileno(stdout), output_mode);
#endif
        return result;
    }
    const bool has_output = opts.output_specified || opts.output_path != "a.out";
    if (opts.command == Options::Command::Bindgen) {
        try {
            std::ifstream input(opts.input_path, std::ios::binary);
            if (!input) throw std::runtime_error("cannot open C header `" + opts.input_path + "`");
            std::ostringstream source;
            source << input.rdbuf();
            if (input.bad()) throw std::runtime_error("cannot read C header `" + opts.input_path + "`");
            const SourceFile header(opts.input_path, source.str());
            const auto bindings = CBindings(header).emit();
            if (has_output) write_interop_output(opts.output_path, bindings);
            else std::cout << bindings;
            return 0;
        } catch (const std::exception& error) {
            std::cerr << "error: " << error.what() << '\n';
            return 1;
        }
    }
    if (opts.command == Options::Command::EmitHeader && (!has_output || opts.input_path.empty())) {
        print_usage(std::cerr);
        return 2;
    }
    try {
        if (opts.command == Options::Command::Init) {
            init_project(opts);
            return 0;
        }
        const bool project_command = layered || opts.command == Options::Command::Build ||
            opts.command == Options::Command::Run || opts.command == Options::Command::Test;
        if (project_command && !overlay) {
            const bool directory = opts.input_path.empty() || fs::is_directory(opts.input_path);
            const auto input = opts.input_path.empty() ? fs::current_path() : fs::weakly_canonical(opts.input_path);
            auto root = directory ? input : fs::absolute(input).parent_path();
            for (;;) {
                if (fs::is_regular_file(root / "keel.mod")) {
                    if (directory) return execute_project(opts, root, wasm_chunks);
                    NativeProject project_native;
                    project_native.flags.insert(opts.define_opts.begin(), opts.define_opts.end());
                    const auto project_overlay = load_project_overlay(root, project_native.manifest, &project_native);
                    return execute_impl(opts, &project_overlay, wasm_chunks,
                                        {root.string(), project_native.manifest.has_dependency_alias("x")},
                                        {}, nullptr, &project_native);
                }
                if (root == root.parent_path()) break;
                root = root.parent_path();
            }
            if (directory) throw std::runtime_error("no keel.mod found");
        }
    } catch (const std::exception& error) {
        std::cerr << "error: " << error.what() << '\n';
        return 1;
    }
    if (!opts.wasm_split_plan.empty() && !split) {
        std::cerr << "WASM split plans require the Stage-1 frontend\n";
        return 2;
    }
    if (split && !stage1_kir.empty()) {
        try {
            return execute_wasm_stage1(opts, overlay, project, stage1_kir, split);
        } catch (const std::exception& error) {
            std::cerr << "error: " << error.what() << '\n';
            return 1;
        }
    }
    Options eff = opts;
    if (is_wasm && eff.command == Options::Command::Build && !eff.output_specified && eff.output_path == "a.out") {
        eff.output_path = "a.wasm";
    } else if (eff.command == Options::Command::Build && eff.shared_library && !eff.output_specified) {
        const auto stem = fs::path(eff.input_path).stem().string();
#if defined(_WIN32)
        eff.output_path = stem + ".dll";
#elif defined(__APPLE__)
        eff.output_path = "lib" + stem + ".dylib";
#else
        eff.output_path = "lib" + stem + ".so";
#endif
    }
    if (eff.command == Options::Command::Fmt) {
        std::error_code error;
        if (!std::filesystem::is_regular_file(eff.input_path, error)) {
            std::cerr << "error: cannot read source file `" << eff.input_path << "`\n";
            return 2;
        }
        std::ifstream ifs(eff.input_path, std::ios::binary);
        if (!ifs) { std::cerr << "error: cannot open `" << eff.input_path << "`\n"; return 2; }
        std::string orig;
        char bytes[8192];
        while (ifs.read(bytes, sizeof(bytes)) || ifs.gcount()) orig.append(bytes, ifs.gcount());
        if (!ifs.eof() || ifs.bad()) {
            std::cerr << "error: cannot read `" << eff.input_path << "`\n";
            return 2;
        }
        auto formatted = fmt_detail::format_source(eff.input_path, orig, std::cerr);
        if (!formatted) {
            return 2;
        }
        if (*formatted == orig) return 0;
        if (opts.fmt_check) return 1;
        std::ofstream ofs(eff.input_path, std::ios::binary);
        ofs << *formatted;
        ofs.close();
        if (!ofs) {
            std::cerr << "error: cannot write `" << eff.input_path << "`\n";
            return 2;
        }
        return 0;
    }
    SemanticQueryOptions query;
    query.config = semantic_config();
    if (is_wasm) {
        query.config.target_os = target.os;
        query.config.target_arch = target.arch;
        query.config.pointer_width = target.arch == "wasm32" ? 32 : 64;
    }
    query.target_triple = eff.target_triple;
    query.syntax_only = opts.syntax_only;
    query.dump_ast = opts.dump_ast;
    query.synthesize_tests = eff.command == Options::Command::Test ||
        (native && native->script && selected != build::kInvalidStep &&
         native->script->dag.steps()[selected].kind == build::StepKind::CompileTest);
    query.local_lints = eff.command == Options::Command::Lint || eff.command == Options::Command::Inspect;
    query.project = project;
    static SemanticQuerySession compiler;
    const auto [snapshot, analysis] = compiler.analyze(eff.input_path, std::move(query), {}, overlay);
    const auto& prog = analysis->program;
    DiagEngine diag = analysis->diagnostics;
    const SourceFile fallback_src(eff.input_path, "");
    const SourceFile& primary_src = prog.sources.empty() ? fallback_src : *prog.sources.front();
    const auto report_diagnostics = [&] {
        emit_diagnostics(prog, primary_src, diag, opts.json_diag, opts.json_diag ? std::cout : std::cerr);
    };

    if (opts.dump_ast) std::cout << analysis->parsed_ast;
    if (eff.command == Options::Command::Inspect) {
        const auto* sema = analysis->semantics ? &*analysis->semantics : nullptr;
        SemanticTooling(prog, sema, primary_src).inspect(std::cout, diag, snapshot->id);
        return diag.has_errors() ? 1 : 0;
    }
    if (!analysis->semantics || diag.has_errors()) {
        if (layered && !split && !opts.emit_bmeta && (!stage1_kir.empty() || std::ranges::any_of(prog.sources, [](const auto& source) {
                const auto directory = fs::path(source->path()).parent_path();
                return std::ranges::any_of(build::wasm_standard_packages, [&](std::string_view name) {
                    return needs_stage1_wasm_frontend(name) && directory == wasm_standard_source(name).parent_path();
                });
            }))) {
            try {
                return execute_wasm_stage1(opts, overlay, project, stage1_kir);
            } catch (const std::exception& error) {
                std::cerr << "error: " << error.what() << '\n';
                return 1;
            }
        }
        if (opts.json_diag || diag.has_errors()) report_diagnostics();
        return diag.has_errors() ? 1 : 0;
    }
    const auto& sema_res = *analysis->semantics;

    if (!diag.diagnostics().empty() && !opts.json_diag) report_diagnostics();

    if (layered && eff.command == Options::Command::Check && !opts.emit_bmeta) {
        try {
            WasmBaseInputs base(eff.target_triple);
            const auto plan = plan_wasm_chunks(prog, sema_res, base, opts);
            std::cout << plan.chunks.importmap_json();
            return 0;
        } catch (const std::exception& error) {
            std::cerr << "error: " << error.what() << '\n';
            return 1;
        }
    }

    if (eff.command == Options::Command::Doc) {
        const SemanticTooling tooling(prog, &sema_res, primary_src);
        try {
            if (has_output) {
                std::ostringstream docs;
                tooling.doc(docs, opts.json_diag);
                write_interop_output(opts.output_path, docs.str());
            } else {
                tooling.doc(std::cout, opts.json_diag);
            }
            return 0;
        } catch (const std::exception& error) {
            std::cerr << "error: " << error.what() << '\n';
            return 1;
        }
    }

    if (eff.command == Options::Command::EmitHeader || !eff.c_header_path.empty()) {
        try {
            const auto& path = eff.c_header_path.empty() ? eff.output_path : eff.c_header_path;
            write_interop_output(path, CHeader(sema_res.types).emit(prog, sema_res));
            if (eff.command == Options::Command::EmitHeader || !eff.shared_library) return 0;
        } catch (const std::exception& error) {
            std::cerr << "error: " << error.what() << '\n';
            return 1;
        }
    }

    if (opts.emit_bmeta) {
        if (const auto* summary = analysis->bmeta()) std::cout << summary->canonical_json;
    }

    // Native pointer lowering uses a private copy of the checked snapshot.
    std::optional<AstContext> native_ast;
    std::optional<sema::SemaResult> native_sema;
    for (sema::SemTypeId type = 0; type < sema_res.types.size(); ++type) {
        if (!sema_res.types.raw_pointer(type)) continue;
        native_ast.emplace(prog.ast);
        native_sema.emplace(sema_res);
        prepare_pointer_lowering(*native_ast, *native_sema);
        break;
    }
    ir::Lowerer lowerer(native_ast ? *native_ast : prog.ast, native_sema ? *native_sema : sema_res);
    auto ir_mod = lowerer.lower(prog.merged_file);
    for (auto& fn : ir_mod.functions) {
        const auto* symbol = sema_res.symbols.lookup_fn(fn.name);
        if (fn.from_metadata && symbol && symbol->extern_abi == "c") fn.from_metadata = false;
    }

    if (opts.dump_ir) {
        ir::dump_ir(ir_mod, std::cout);
    }

    // 3.5 TIR Static Analysis Gate (Last-Use, CFG, local sub_mgr escape E0240, mgr-graph)
    {
        ir::TirAnalyzer tir_analyzer(diag);
        auto tir_res = tir_analyzer.analyze(ir_mod);
        if (!opts.emit_mgr_graph.empty()) {
            if (opts.emit_mgr_graph == "json") std::cout << tir_res.mgr_graph.to_json();
            else if (opts.emit_mgr_graph == "dot") std::cout << tir_res.mgr_graph.to_dot();
            else std::cout << tir_res.mgr_graph.to_mermaid();
        }
        if (diag.has_errors()) {
            report_diagnostics();
            return 1;
        }
    }

    // 4. Static LLVM 23 + Embedded LLD 23 Backend
    codegen::LlvmBackend backend;
    std::vector<codegen::CoroFrameEvidence> coro_frames;
    codegen::CodegenOptions codegen_opts{.release_opt = opts.release_opt,
                                       .opt_level = opts.opt_level,
                                       .coro_mode = selected_coro_mode(),
                                       .shared_library = eff.shared_library,
                                       .target_triple = is_wasm ? eff.target_triple : std::string{},
                                       .wasm_debug = opts.wasm_debug};
    if (opts.release_symbols == build::ReleaseSymbols::LineTables)
        codegen_opts.release_symbols = codegen::CodegenOptions::ReleaseSymbols::LineTables;
    if (observe) codegen_opts.coro_frame_evidence = &coro_frames;
    if (opts.emit_llvm) {
        std::string llvm_ir;
        std::string err;
        if (!backend.emit_llvm_ir(ir_mod, llvm_ir, err, codegen_opts)) {
            std::cerr << "error[E0300]: " << err << "\n";
            return 1;
        }
        std::cout << llvm_ir;
    }

    if (opts.command == Options::Command::Check || opts.command == Options::Command::Lint) {
        if (opts.json_diag) report_diagnostics();
        return 0;
    }

    if (opts.wasm_trace) {
        try {
            build::WasmTraceSymbols trace;
            const auto root = wasm_project_root(opts.input_path, project);
            WasmBaseInputs base(eff.target_triple);
            const auto plan = plan_wasm_chunks(prog, sema_res, base, opts, &trace, root);
            populate_trace_layout(trace, plan.chunks);
            if (opts.target_triple == wasm32_target_triple && opts.extra_libs.empty()) {
                const ScratchDirectory baseline(fs::temp_directory_path(), "keel-wasm-trace-layout-");
                build_wasm_chunks(plan, ir_mod, sema_res, baseline.path, root, base, opts);
                measure_trace_layout(trace, plan.chunks, baseline.path);
            }
            std::map<std::pair<std::string, uint32_t>, const DeclNode*> declarations;
            for (const auto id : prog.merged_file.decls) {
                const auto& decl = prog.ast.decls.get(id.index);
                declarations.emplace(std::pair{decl.package_name, decl.span.offset}, &decl);
            }
            for (const auto& fn : ir_mod.functions) {
                if (fn.is_extern || fn.from_metadata) continue;
                auto package = fn.package_name.empty() ? trace.entry : fn.package_name;
                if (package == wasm_core_package) package = build::WasmChunkPlan::std_core;
                if (!plan.chunks.chunks.contains(package)) continue;
                build::WasmTraceFunction symbol{.name = fn.name, .package = std::move(package)};
                if (const auto* fn_symbol = sema_res.symbols.lookup_fn(fn.name)) {
                    symbol.is_pub = fn_symbol->is_pub;
                    symbol.no_suspend = (fn_symbol->effects & NoSuspend) != 0;
                    if (const auto decl = declarations.find({fn.package_name, fn_symbol->span.offset});
                        decl != declarations.end()) {
                        const auto& path = decl->second->source_path;
                        symbol.file = trace_source_path(path, root);
                        if (symbol.file.empty()) symbol.file = fs::path(path).filename().generic_string();
                        for (const auto& source : prog.sources) {
                            if (source->path() != path) continue;
                            symbol.line = source->line_col(decl->second->span.offset).line;
                            break;
                        }
                    }
                }
                trace.functions.push_back(std::move(symbol));
            }
            build_wasm_trace(ir_mod, trace, eff, codegen_opts);
            return 0;
        } catch (const std::exception& error) {
            std::cerr << "error: " << error.what() << '\n';
            return 1;
        }
    }

    if (layered) {
        try {
            if (eff.target_triple != wasm32_target_triple)
                throw std::runtime_error("layered linking requires wasm32-unknown-unknown");
            const auto root = project.root.empty() ? fs::current_path() : fs::path(project.root);
            WasmBaseInputs base(eff.target_triple);
            auto plan = plan_wasm_chunks(prog, sema_res, base, opts);
            const auto destination = has_output ? fs::path(eff.output_path) : root / "keel-out/wasm";
            if (split) apply_wasm_split_layout(plan.chunks, *split);
            build_wasm_chunks(plan, ir_mod, sema_res, destination, root, base, opts);
            return split ? finish_wasm_split(plan.chunks, destination, *split) : 0;
        } catch (const std::exception& error) {
            std::cerr << "error: " << error.what() << '\n';
            return 1;
        }
    }

    const bool launch = eff.command == Options::Command::Run || eff.command == Options::Command::Test;
    std::optional<ScratchDirectory> scratch;
    if (launch) {
        try {
            scratch.emplace(fs::current_path(), ".keel-run-");
        } catch (const std::exception& error) {
            std::cerr << "error: " << error.what() << '\n';
            return 1;
        }
    }
    const fs::path obj_path = launch ? scratch->path / "program.o" : fs::path(eff.output_path + ".stage0.o");
    std::string err;
    std::vector<std::string> archive_members;
    if (!is_wasm) {
        try {
            const NativeProject empty_project;
            const auto inputs = resolve_native_inputs(project.root, native ? *native : empty_project,
                prog.loaded_paths, eff.input_path, eff.target_triple, eff.command == Options::Command::Test,
                build::resolve_global_cache_root(), selected);
            if (eff.static_library) archive_members = inputs.objects;
            else {
                eff.extra_libs.insert(eff.extra_libs.begin(), inputs.objects.begin(), inputs.objects.end());
                eff.extra_libs.insert(eff.extra_libs.end(), inputs.libraries.begin(), inputs.libraries.end());
            }
        } catch (const std::exception& error) {
            std::cerr << "error: " << error.what() << '\n';
            return 1;
        }
    }
#if defined(__linux__)
    if (observe) eff.extra_libs.emplace_back("--build-id");
#endif
    if (is_wasm) codegen::append_wasm_runtime_libraries(eff.target_triple, eff.extra_libs);
    if (!backend.compile_object(ir_mod, obj_path.string(), err, codegen_opts)) {
        std::cerr << "error[E0301]: " << err << "\n";
        return 1;
    }

    std::string bin_path = eff.output_path;
    if (launch) {
#if defined(_WIN32)
        bin_path = (scratch->path / "program.exe").string();
#else
        bin_path = (scratch->path / "program").string();
#endif
    }

    if (std::ranges::any_of(ir_mod.functions, [](const auto& fn) {
            return fn.is_extern && (fn.name == "keel_backend_compile_kir" || fn.name == "keel_backend_link_kir");
        })) {
        for (auto& lib : codegen::LlvmBackend::bootstrap_link_libraries()) {
            if (std::ranges::find(eff.extra_libs, lib) == eff.extra_libs.end()) eff.extra_libs.push_back(std::move(lib));
        }
    }
    if (eff.static_library) archive_members.insert(archive_members.begin(), obj_path.string());
    const bool linked = eff.static_library ? codegen::LlvmBackend::archive_objects(archive_members, bin_path, err)
        : is_wasm
        ? codegen::LlvmBackend::link_wasm({obj_path.string()}, bin_path, err, codegen_opts, eff.extra_libs)
        : eff.shared_library
        ? codegen::LlvmBackend::link_shared_library(obj_path.string(), bin_path, err, eff.extra_libs)
        : codegen::LlvmBackend::link_executable(obj_path.string(), bin_path, err, eff.extra_libs, codegen_opts);
    std::error_code ec;
    fs::remove(obj_path, ec);
    if (!linked) {
        std::cerr << "error[E0302]: " << err << "\n";
        return 1;
    }
    if (observe) {
        try {
            eff.target_triple.clear();
            if (const auto status = finish_observed_build(eff, bin_path, project, overlay, coro_frames); status != 0)
                return status;
        } catch (const std::exception& error) {
            std::cerr << "error: " << error.what() << '\n';
            return 1;
        }
    }

    if (eff.command == Options::Command::Test) return run_test_program(eff, bin_path);
    if (launch) {
        const int rc = codegen::LlvmBackend::run_executable(bin_path, err);
        if (rc < 0 && !err.empty()) std::cerr << "error: " << err << '\n';
        return rc == 0 ? 0 : 1;
    }
    if (finish_script && native->script && selected != build::kInvalidStep && eff.command == Options::Command::Build) {
        try {
            native->script->finish(selected, bin_path);
        } catch (const std::exception& error) {
            std::cerr << "error: " << error.what() << '\n';
            return 1;
        }
    }
    return 0;
}

}  // namespace

int execute(const Options& opts) {
    return execute_impl(opts, nullptr);
}

namespace {

struct AnalysisWorkerSources;

struct HostProject {
    std::vector<ProjectInput> inputs;
    std::string root;
    std::string cwd;
    std::string output;
    ModuleLoader::Overlay overlay;
    NativeProject native;
    std::vector<std::string> loaded_paths;
    std::string native_link_args;
    int64_t library_output = 0;
    std::optional<WasmSplitBuild> wasm_split;
    bool x_dependency = false;
    AnalysisWorkerSources* analysis_sources = nullptr;
};

HostProject& host_project(int64_t handle) {
    return *reinterpret_cast<HostProject*>(static_cast<uintptr_t>(handle));
}

thread_local std::string host_project_error;
thread_local std::string* analysis_worker_document = nullptr;

struct FrontendCachePackage {
    std::string name;
    std::vector<std::string> files;
    std::string bmeta_digest;
    std::string semantic_fingerprint;
    std::vector<std::string> functions;
    bool has_main = false;
};

struct FrontendCacheEntry {
    std::string key;
    std::vector<std::pair<std::string, std::string>> files;
    std::vector<std::string> loaded;
    std::vector<FrontendCachePackage> packages;
    std::string kir_digest;
    std::string kir;
};

struct FrontendKirSegment {
    bool function = false;
    std::string name;
    std::vector<std::string> lines;
};

struct ParsedFrontendKir {
    std::vector<FrontendKirSegment> segments;
    std::unordered_map<std::string, size_t> blocks;
};

struct FrontendCacheSession {
    HostProject* project = nullptr;
    std::filesystem::path root;
    std::filesystem::path local_root;
    std::string options_key;
    std::string compiler_fingerprint;
    std::string all_key;
    std::vector<std::pair<std::string, std::string>> files;
    std::vector<std::filesystem::path> absolute_files;
    std::unordered_map<std::string, std::string> source_ids;
    std::unordered_map<std::string, std::string> source_paths;
    std::unordered_set<std::string> fingerprinted_sources;
    FrontendCacheEntry base;
    bool base_valid = false;
    bool cacheable = true;
    std::vector<FrontendCachePackage> pending_packages;
    int mode = 0;  // 0 = miss, 1 = whole-KIR hit, 2 = one-package patch
    std::string changed_file;
    std::string changed_absolute;
    std::string changed_package;
    uint64_t whole_hits = 0;
    uint64_t patch_hits = 0;
    uint64_t package_hits = 0;
    uint64_t package_misses = 0;
    uint64_t invalidations = 0;
};

thread_local std::unique_ptr<FrontendCacheSession> frontend_session;

std::string read_binary_file(const std::filesystem::path& path, uint64_t limit) {
    std::error_code error;
    const auto size = std::filesystem::file_size(path, error);
    if (error || size > limit) return {};
    std::ifstream input(path, std::ios::binary);
    if (!input) return {};
    std::string bytes(static_cast<size_t>(size), '\0');
    if (size != 0) input.read(bytes.data(), static_cast<std::streamsize>(size));
    if (!input && !input.eof()) return {};
    return bytes;
}

std::optional<std::string> hash_file_contents(const std::filesystem::path& path,
                                              std::string& error) {
    constexpr uint64_t kLimit = 512ull * 1024 * 1024;
    std::error_code status_error;
    const auto size = std::filesystem::file_size(path, status_error);
    if (status_error || size > kLimit) {
        error = "cannot size frontend source " + path.string();
        return std::nullopt;
    }
    std::ifstream input(path, std::ios::binary);
    if (!input) {
        error = "cannot open frontend source " + path.string();
        return std::nullopt;
    }
    std::string bytes(static_cast<size_t>(size), '\0');
    if (!bytes.empty()) input.read(bytes.data(), static_cast<std::streamsize>(bytes.size()));
    if ((!bytes.empty() && static_cast<size_t>(input.gcount()) != bytes.size()) ||
        input.peek() != std::ifstream::traits_type::eof() || input.bad()) {
        error = "cannot read frontend source " + path.string();
        return std::nullopt;
    }
    return build::blake3_hex(bytes);
}

bool set_process_env(const char* key, const char* value) {
#if defined(_WIN32)
    return _putenv_s(key, value ? value : "") == 0;
#else
    return (value ? ::setenv(key, value, 1) : ::unsetenv(key)) == 0;
#endif
}

class ScopedEnvironment {
public:
    ScopedEnvironment() = default;
    ScopedEnvironment(const ScopedEnvironment&) = delete;
    ScopedEnvironment& operator=(const ScopedEnvironment&) = delete;

    void set(const char* key, const char* value) {
        const char* previous = std::getenv(key);
        saved_.emplace_back(key, previous ? std::optional<std::string>(previous) : std::nullopt);
        if (!set_process_env(key, value))
            throw std::runtime_error(std::string("cannot set ") + key);
    }

    ~ScopedEnvironment() {
        for (auto it = saved_.rbegin(); it != saved_.rend(); ++it)
            (void)set_process_env(it->first, it->second ? it->second->c_str() : nullptr);
    }

private:
    std::vector<std::pair<const char*, std::optional<std::string>>> saved_;
};

class RedirectStdout {
public:
    explicit RedirectStdout(const char* path) {
        std::cout.flush();
        std::fflush(stdout);
        FILE* file = std::fopen(path, "wb");
        if (!file) throw std::runtime_error("cannot open process output");
#if defined(_WIN32)
        saved_ = _dup(_fileno(stdout));
        const bool ok = saved_ >= 0 && _dup2(_fileno(file), _fileno(stdout)) == 0 &&
            SetStdHandle(STD_OUTPUT_HANDLE, reinterpret_cast<HANDLE>(_get_osfhandle(_fileno(stdout))));
#else
        saved_ = ::dup(STDOUT_FILENO);
        if (saved_ >= 0) (void)::fcntl(saved_, F_SETFD, FD_CLOEXEC);
        const bool ok = saved_ >= 0 && ::dup2(fileno(file), STDOUT_FILENO) >= 0;
#endif
        std::fclose(file);
        if (!ok) {
            restore();
            throw std::runtime_error("cannot redirect process output");
        }
    }

    RedirectStdout(const RedirectStdout&) = delete;
    RedirectStdout& operator=(const RedirectStdout&) = delete;
    ~RedirectStdout() { restore(); }

private:
    void restore() {
        if (saved_ < 0) return;
#if defined(_WIN32)
        _dup2(saved_, _fileno(stdout));
        SetStdHandle(STD_OUTPUT_HANDLE, reinterpret_cast<HANDLE>(_get_osfhandle(_fileno(stdout))));
        _close(saved_);
#else
        ::dup2(saved_, STDOUT_FILENO);
        ::close(saved_);
#endif
    }

    int saved_ = -1;
};

int run_child(const std::string& executable, const std::vector<std::string>& arguments = {}) {
    std::vector<const char*> argv;
    for (const auto& argument : arguments) argv.push_back(argument.c_str());
    return static_cast<int>(keel_backend_run(executable.c_str(), argv.data(), argv.size()));
}

void set_test_environment(ScopedEnvironment& env, bool sim, const char* seed, bool shrink,
                          const char* track_alloc, bool quarantine) {
    if (sim) env.set("KEEL_SIM_ENABLED", "1");
    if (seed && *seed) env.set("KEEL_SIM_SEED", seed);
    if (shrink) env.set("KEEL_SIM_SHRINK", "1");
    if (track_alloc && *track_alloc) env.set("KEEL_TRACK_ALLOC", track_alloc);
    if (quarantine) env.set("KEEL_SANITIZE_QUARANTINE", "1");
}

void record_test_image(const std::string& executable) {
    const char* capture = std::getenv("KEEL_TEST_CAPTURE_IDS");
    if (!capture || !*capture) return;
    std::string error;
    if (const auto digest = hash_file_contents(executable, error)) {
        std::ofstream ids(capture, std::ios::app);
        ids << "blake3:" << *digest << '\n';
    }
}

int run_test_program(const Options& opts, const std::string& executable) {
    try {
        ScopedEnvironment env;
        const auto seed = opts.test_seed ? std::to_string(*opts.test_seed) : std::string{};
        set_test_environment(env, opts.test_sim, seed.c_str(), opts.test_shrink,
                             opts.track_alloc.c_str(), opts.sanitize_quarantine);
        record_test_image(executable);
        return run_child(executable) == 0 ? 0 : 1;
    } catch (const std::exception& error) {
        std::cerr << "error: " << error.what() << '\n';
        return 1;
    }
}

using BenchCounter = std::variant<uint64_t, int64_t>;
using BenchCounters = std::map<std::string, BenchCounter, std::less<>>;

BenchCounters read_bench_counters(const sema::Json& json) {
    BenchCounters result;
    const auto read = [&]<class T>(std::string_view name) {
        const auto value = json.at(name).number<T>();
        if (!value) throw std::runtime_error("missing or invalid counter " + std::string(name));
        result.emplace(name, *value);
    };
#define KEEL_READ_TOTAL(name) read.operator()<uint64_t>(#name);
    KEEL_PERF_TOTALS(KEEL_READ_TOTAL)
    KEEL_PERF_PEAKS(KEEL_READ_TOTAL)
#undef KEEL_READ_TOTAL
#define KEEL_READ_FINAL(name) read.operator()<int64_t>(#name);
    KEEL_PERF_FINAL_VALUES(KEEL_READ_FINAL)
#undef KEEL_READ_FINAL
    return result;
}

void write_bench_counter(std::ostream& out, const BenchCounter& counter) {
    std::visit([&](auto value) { out << value; }, counter);
}

void write_json_strings(std::ostream& out, const auto& values) {
    const char* separator = "";
    out << '[';
    for (const auto& value : values) {
        out << separator << doc_detail::json_quote(value);
        separator = ",";
    }
    out << ']';
}

int run_test_json(int argc, char** argv) {
    using doc_detail::json_quote;
    const auto now_ns = [] {
        return std::chrono::duration_cast<std::chrono::nanoseconds>(
            std::chrono::steady_clock::now().time_since_epoch()).count();
    };
    const auto start = now_ns();
    int status = 1;
    std::set<std::string> build_ids;
    std::vector<std::string> evidence;
    std::string output;
    std::string error;
    bool output_truncated = false;
    bool evidence_truncated = false;
    try {
        ScratchDirectory scratch(fs::temp_directory_path(), "keel-test-json-");
        const auto stdout_path = (scratch.path / "stdout").string();
        const auto ids_path = (scratch.path / "build-ids").string();
        const auto evidence_path = (scratch.path / "evidence.jsonl").string();
        std::vector<std::string> forwarded{"test"};
        bool options = true;
        for (int i = 2; i < argc; ++i) {
            const std::string_view arg = argv[i];
            if (arg == "--") options = false;
            if (!options || arg != "--json") forwarded.emplace_back(arg);
        }
        ScopedEnvironment env;
        env.set("KEEL_TEST_CAPTURE_IDS", ids_path.c_str());
        env.set("KEEL_TEST_JSON", "1");
        env.set("KEEL_TEST_EVIDENCE_OUT", evidence_path.c_str());
        {
            RedirectStdout redirect(stdout_path.c_str());
            status = run_child(dispatch_executable_path(argc, argv), forwarded);
        }
        std::ifstream ids(ids_path);
        for (std::string id; std::getline(ids, id);) build_ids.insert(std::move(id));
        constexpr std::size_t output_limit = 1024 * 1024;
        if (fs::is_regular_file(evidence_path)) {
            std::ifstream records(evidence_path, std::ios::binary);
            if (!records) throw std::runtime_error("cannot open test evidence");
            std::string line;
            const auto keep_record = [&] {
                if (!std::holds_alternative<sema::Json::Object>(sema::JsonReader(line).read().value))
                    throw std::runtime_error("invalid test evidence record");
                evidence.push_back(std::move(line));
                line.clear();
            };
            for (std::size_t consumed = 0; consumed < output_limit; ++consumed) {
                const auto byte = records.get();
                if (byte == std::ifstream::traits_type::eof()) break;
                if (byte == '\n') keep_record();
                else line.push_back(static_cast<char>(byte));
            }
            evidence_truncated = records.peek() != std::ifstream::traits_type::eof();
            if (records.bad()) throw std::runtime_error("cannot read test evidence");
            // At EOF a final JSON object can omit its newline. At the byte
            // limit only newline-terminated records are known to be complete.
            if (!evidence_truncated && !line.empty()) keep_record();
        }
        std::ifstream test_output(stdout_path, std::ios::binary);
        output.resize(output_limit);
        test_output.read(output.data(), output_limit);
        output.resize(static_cast<std::size_t>(test_output.gcount()));
        output_truncated = test_output.peek() != std::ifstream::traits_type::eof();
    } catch (const std::exception& failure) {
        error = failure.what();
        status = 1;
    }
    std::vector<std::string> missing;
    if (build_ids.empty()) missing.emplace_back("test_build_id");
    if (output_truncated) missing.emplace_back("test_stdout_tail");
    if (evidence_truncated) missing.emplace_back("test_evidence_truncated");
    if (!error.empty()) missing.emplace_back("test_execution");
    auto& out = std::cout;
    out << "{\"schema_version\":1,\"build_id\":"
        << (build_ids.size() == 1 ? json_quote(*build_ids.begin()) : "null")
        << ",\"status\":" << json_quote(missing.empty() ? "ok" : "partial")
        << ",\"coverage\":{\"window\":{\"start_mono_ns\":" << start << ",\"end_mono_ns\":" << now_ns()
        << "},\"dropped\":" << (static_cast<int>(output_truncated) + static_cast<int>(evidence_truncated))
        << ",\"missing\":";
    write_json_strings(out, missing);
    out << "},\"data\":{\"exit_code\":" << status << ",\"build_ids\":";
    write_json_strings(out, build_ids);
    out << ",\"output\":" << json_quote(output);
    if (!evidence.empty()) {
        out << ",\"evidence\":[";
        for (size_t i = 0; i < evidence.size(); ++i) out << (i ? "," : "") << evidence[i];
        out << ']';
    }
    if (!error.empty()) out << ",\"reason\":" << json_quote(error);
    out << "}}\n";
    return status;
}

struct BenchResult {
    std::string build_id;
    std::string fixture_digest;
    std::string optimization;
    std::string target = std::string(native_target_arch) + "-" + std::string(native_target_os);
    std::string coro_mode;
    std::vector<uint64_t> latency;
    std::vector<std::string> missing;
    std::size_t logical_samples = 0;
    BenchCounters counters;
    std::set<std::string> varying;
    std::vector<uint64_t> instructions;
    std::string pmu_reason;
    std::string baseline_diff = "{\"status\":\"not_requested\"}";
    int64_t start_ns = 0, end_ns = 0;
    int exit_code = 0;
};

std::string compare_bench_baseline(const Options& opts, BenchResult& result) {
    const auto text = read_binary_file(opts.bench_baseline, 1024 * 1024);
    const auto baseline = sema::JsonReader(text).read();
    const auto& metadata = baseline.at("data");
    const bool envelope = std::holds_alternative<sema::Json::Object>(metadata.value);
    const auto& limits = envelope ? metadata.at("logical_counters") : baseline.at("logical_counters");
    const auto* fields = std::get_if<sema::Json::Object>(&limits.value);
    if (!fields || fields->empty()) throw std::runtime_error("baseline requires a logical_counters object");
    if (envelope && (baseline.at("schema_version").number<int>() != 1 ||
                     metadata.at("fixture_digest").text() != result.fixture_digest ||
                     metadata.at("optimization").text() != result.optimization ||
                     metadata.at("target").text() != result.target ||
                     metadata.at("coro_mode").text() != result.coro_mode))
        throw std::runtime_error("baseline fixture or execution mode differs");
    if (result.logical_samples != opts.bench_iterations || !result.varying.empty())
        throw std::runtime_error("baseline comparison requires complete, stable logical counters");

    std::ostringstream differences;
    const char* separator = "";
    bool regressed = false;
    for (const auto& [name, limit] : *fields) {
        const auto actual = result.counters.find(name);
        if (actual == result.counters.end()) throw std::runtime_error("unknown baseline counter " + name);
        const auto expected = std::visit([&](auto value) -> BenchCounter {
            const auto parsed = limit.number<decltype(value)>();
            if (!parsed) throw std::runtime_error("invalid baseline limit for " + name);
            return *parsed;
        }, actual->second);
        if (actual->second == expected) continue;
        const bool exceeds = actual->second > expected;
        regressed |= exceeds;
        differences << separator << doc_detail::json_quote(name) << ":{\"baseline\":";
        write_bench_counter(differences, expected);
        differences << ",\"actual\":";
        write_bench_counter(differences, actual->second);
        differences << ",\"regression\":" << (exceeds ? "true" : "false") << '}';
        separator = ",";
    }
    if (regressed) result.exit_code = 1;
    return "{\"status\":\"" + std::string(regressed ? "regressed" : "passed") +
        "\",\"differences\":{" + differences.str() + "}}";
}

void print_bench_json(const Options& opts, const BenchResult& result, uint64_t start, uint64_t end) {
    using doc_detail::json_quote;
    const char* status = result.latency.empty() ? "unavailable" : result.missing.empty() ? "ok" : "partial";
    auto& out = std::cout;
    out << "{\"schema_version\":1,\"build_id\":" << (result.build_id.empty() ? "null" : json_quote(result.build_id))
        << ",\"status\":" << json_quote(status)
        << ",\"coverage\":{\"window\":{\"start_mono_ns\":" << start << ",\"end_mono_ns\":" << end
        << "},\"dropped\":" << (result.latency.size() - result.logical_samples) << ",\"missing\":";
    write_json_strings(out, result.missing);
    out << "},\"data\":{\"fixture\":" << json_quote(opts.input_path)
        << ",\"fixture_digest\":" << json_quote(result.fixture_digest)
        << ",\"target\":" << json_quote(result.target)
        << ",\"optimization\":" << json_quote(result.optimization)
        << ",\"coro_mode\":" << json_quote(result.coro_mode)
        << ",\"iterations\":" << opts.bench_iterations << ",\"warmup\":" << opts.bench_warmup
        << ",\"counter_coverage\":{\"string_cstr_ptr_boundary\":\"untracked\","
           "\"bytes_handle_boundary\":\"untracked\",\"evacuation\":\"runtime_german_string_and_bytes\","
           "\"stackless_frame_bytes_peak\":\"largest_frame_allocation\","
           "\"heap_alloc_total\":\"runtime_audit_allocation_attempts\","
           "\"aggregation\":\"maximum_per_process\",\"samples\":" << result.logical_samples
        << ",\"varying_counters\":";
    write_json_strings(out, result.varying);
    out << ",\"pmu\":";
    if (!opts.bench_pmu) {
        out << "{\"status\":\"not_requested\"}";
    } else if (result.instructions.empty()) {
        out << "{\"status\":\"unavailable\",\"reason\":"
            << json_quote(result.pmu_reason.empty() ? "no hardware counter samples" : result.pmu_reason) << '}';
    } else {
        out << "{\"status\":\"" << (result.instructions.size() == opts.bench_iterations ? "ok" : "partial")
            << "\",\"scope\":\"main_thread_user_space\",\"window\":\"runtime_initialization_to_exit\","
               "\"instructions_retired\":[";
        const char* separator = "";
        for (const auto sample : result.instructions) {
            out << separator << sample;
            separator = ",";
        }
        out << ']';
        if (!result.pmu_reason.empty()) out << ",\"reason\":" << json_quote(result.pmu_reason);
        out << '}';
    }
    out << "},\"logical_counters\":";
    if (result.counters.empty()) out << "null";
    else {
        out << '{';
        const char* separator = "";
        for (const auto& [name, value] : result.counters) {
            out << separator << json_quote(name) << ':';
            write_bench_counter(out, value);
            separator = ",";
        }
        out << '}';
    }
    out << ",\"latency_ns\":";
    const auto n = result.latency.size();
    if (n == 0) out << "null";
    else out << "{\"scope\":\"process_wall_time\",\"samples\":" << n
             << ",\"p50_ns\":" << result.latency[n - n / 2 - 1]
             << ",\"p99_ns\":" << result.latency[n - n / 100 - 1]
             << ",\"p999_ns\":" << result.latency[n - n / 1000 - 1] << '}';
    out << ",\"baseline_diff\":" << result.baseline_diff << "}}\n";
}

BenchResult collect_bench(const Options& opts, const std::string& compiler) {
#if defined(_WIN32)
    constexpr auto program_name = "program.exe";
    constexpr auto discard = "NUL";
#else
    constexpr auto program_name = "program";
    constexpr auto discard = "/dev/null";
#endif
    using Clock = std::chrono::steady_clock;
    using std::chrono::nanoseconds;
    const auto mono_ns = [](Clock::time_point point) {
        return std::chrono::duration_cast<nanoseconds>(point.time_since_epoch()).count();
    };
    BenchResult result;
    const int level = opts.opt_level < 0 ? 3 : opts.opt_level;
    result.optimization = build_opt_name(level);
    result.coro_mode = level == 0 ? "stackful" : "stackless";
    if (selected_coro_mode() == codegen::CoroMode::Stackful) result.coro_mode = "stackful";
    if (selected_coro_mode() == codegen::CoroMode::Stackless) result.coro_mode = "stackless";
    auto start = Clock::now();
    try {
        const auto fixture = fs::absolute(opts.input_path);
        if (!fs::is_regular_file(fixture)) throw std::runtime_error("benchmark fixture must be a source file");
        std::string hash_error;
        const auto fingerprint = hash_file_contents(fixture, hash_error);
        if (!fingerprint) throw std::runtime_error(hash_error);
        result.fixture_digest = *fingerprint;
        ScratchDirectory scratch(fs::temp_directory_path(), "keel-bench-");
        const auto program = (scratch.path / program_name).string();
        const auto counters = (scratch.path / "counters.json").string();
        const auto compile_output = (scratch.path / "compile.out").string();
        std::vector<std::string> args{"build", fixture.string(), result.optimization, "-o", program};
#if defined(__linux__)
        args.push_back("--link-lib=--build-id");
#endif
        ScopedEnvironment env;
        env.set("KEEL_BENCH_COUNTERS_OUT", nullptr);
        env.set("KEEL_BENCH_PMU", nullptr);
        env.set("KEEL_BENCH_BUILD", "1");
        int compile_status;
        {
            RedirectStdout redirect(compile_output.c_str());
            compile_status = run_child(compiler, args);
        }
        if (compile_status != 0) {
            std::cerr << read_binary_file(compile_output, 1024 * 1024);
            throw std::runtime_error("benchmark compilation failed");
        }
        env.set("KEEL_BENCH_BUILD", nullptr);
        RedirectStdout redirect(discard);
        for (uint64_t i = 0; i < opts.bench_warmup; ++i) {
            if (run_child(program) != 0) throw std::runtime_error("benchmark warmup failed");
        }
        env.set("KEEL_BENCH_COUNTERS_OUT", counters.c_str());
        env.set("KEEL_BENCH_PMU", opts.bench_pmu ? "1" : nullptr);
        start = Clock::now();
        for (uint64_t i = 0; i < opts.bench_iterations; ++i) {
            fs::remove(counters);
            const auto before = Clock::now();
            const auto rc = run_child(program);
            const auto elapsed = mono_ns(Clock::now()) - mono_ns(before);
            if (rc != 0) throw std::runtime_error("benchmark iteration exited with status " + std::to_string(rc));
            result.latency.push_back(static_cast<uint64_t>(elapsed));
            try {
                const auto snapshot = read_binary_file(counters, 64 * 1024);
                const auto json = sema::JsonReader(snapshot).read();
                auto sample = read_bench_counters(json.at("logical_counters"));
                if (result.logical_samples++ == 0) result.counters = std::move(sample);
                else {
                    for (const auto& [name, value] : sample) {
                        auto& maximum = result.counters.at(name);
                        if (maximum != value) result.varying.insert(name);
                        maximum = std::max(maximum, value);
                    }
                }
                if (result.build_id.empty()) result.build_id = json.at("build_id").text();
                const auto& pmu = json.at("pmu");
                if (const auto count = pmu.at("instructions_retired").number<uint64_t>())
                    result.instructions.push_back(*count);
                else if (opts.bench_pmu)
                    result.pmu_reason = pmu.at("reason").text("runtime did not report a hardware counter");
            } catch (const std::runtime_error&) {
                // Each iteration has its own complete sidecar or a coverage gap.
            }
        }
        if (result.build_id.empty()) {
            if (const auto digest = hash_file_contents(program, hash_error))
                result.build_id = "blake3:" + *digest;
        }
    } catch (const std::exception& error) {
        std::cerr << "error: " << error.what() << '\n';
        result.missing.emplace_back("benchmark_execution");
        result.exit_code = 1;
    }
    result.start_ns = mono_ns(start);
    result.end_ns = mono_ns(Clock::now());
    std::ranges::sort(result.latency);
    if (result.logical_samples != opts.bench_iterations) {
        result.missing.emplace_back("logical_counters");
        result.exit_code = 1;
    }
    if (!result.varying.empty()) result.missing.emplace_back("stable_logical_counters");
    if (opts.bench_pmu && result.instructions.size() != opts.bench_iterations) result.missing.emplace_back("pmu");
    if (!opts.bench_baseline.empty()) {
        try {
            result.baseline_diff = compare_bench_baseline(opts, result);
        } catch (const std::runtime_error& error) {
            result.baseline_diff = "{\"status\":\"unavailable\",\"reason\":" + doc_detail::json_quote(error.what()) + "}";
            result.missing.emplace_back("baseline_comparison");
            result.exit_code = 1;
        }
    }
    return result;
}

int run_bench(const Options& opts, const std::string& compiler) {
    const auto result = collect_bench(opts, compiler);
    if (opts.json_diag) {
        print_bench_json(opts, result, result.start_ns, result.end_ns);
    } else {
        std::cout << "bench " << opts.input_path << " (" << result.optimization << ", "
                  << result.logical_samples << "/" << opts.bench_iterations << " counter samples)\n";
        for (const auto& [name, value] : result.counters) {
            std::cout << "  " << name << " = ";
            write_bench_counter(std::cout, value);
            std::cout << '\n';
        }
        if (!result.latency.empty())
            std::cout << "  p50 process latency = " << result.latency[(result.latency.size() - 1) / 2] << " ns\n";
        if (!opts.bench_baseline.empty()) std::cout << "  baseline " << result.baseline_diff << '\n';
        if (opts.bench_pmu && !result.pmu_reason.empty()) std::cout << "  PMU " << result.pmu_reason << '\n';
    }
    return result.exit_code;
}

int run_profile(const Options& opts, const std::string& compiler) {
#define KEEL_PROFILE_METRIC(name) #name,
    constexpr std::string_view metrics[]{KEEL_PERF_TOTALS(KEEL_PROFILE_METRIC) KEEL_PERF_PEAKS(KEEL_PROFILE_METRIC)
        KEEL_PERF_FINAL_VALUES(KEEL_PROFILE_METRIC)};
#undef KEEL_PROFILE_METRIC
    const auto& metric = opts.profile_metric;
    if (std::ranges::find(metrics, metric) == std::end(metrics)) {
        std::cerr << "unknown profile metric: " << metric << '\n';
        return 2;
    }
    const auto result = collect_bench(opts, compiler);
    const auto measurement = result.counters.find(metric);
    const bool available = measurement != result.counters.end();
    const auto missing = available ? "site_attribution" : "logical_counter";
    if (!opts.json_diag) {
        std::cout << metric << ' ';
        if (available) write_bench_counter(std::cout, measurement->second);
        else std::cout << "unavailable";
        std::cout << '\n';
        return result.exit_code;
    }
    using doc_detail::json_quote;
    auto& out = std::cout;
    out << "{\"schema_version\":1,\"build_id\":" << json_quote(result.build_id)
        << ",\"status\":\"" << (available ? "partial" : "unavailable") << "\",\"metric\":" << json_quote(metric)
        << ",\"coverage\":{\"window\":{\"start_mono_ns\":" << result.start_ns << ",\"end_mono_ns\":" << result.end_ns
        << "},\"dropped\":0,\"missing\":[" << json_quote(missing) << "]},\"hot_sites\":[],\"data\":{\"value\":";
    if (available) write_bench_counter(out, measurement->second);
    else out << "null";
    out << ",\"fixture_digest\":" << json_quote(result.fixture_digest) << ",\"target\":" << json_quote(result.target)
        << ",\"optimization\":" << json_quote(result.optimization) << ",\"coro_mode\":" << json_quote(result.coro_mode) << "}}\n";
    return result.exit_code;
}

uint64_t current_process_id() {
#if defined(_WIN32)
    return static_cast<uint64_t>(GetCurrentProcessId());
#else
    return static_cast<uint64_t>(::getpid());
#endif
}

std::string random_hex_suffix() {
    static thread_local std::mt19937_64 generator([] {
        std::random_device device;
        return std::mt19937_64{device() ^ static_cast<uint64_t>(current_process_id())};
    }());
    static std::atomic<uint64_t> counter{0};
    const auto sequence = counter.fetch_add(1, std::memory_order_relaxed);
    std::ostringstream out;
    out << std::hex << generator() << generator() << sequence;
    return out.str();
}

bool write_atomic(const std::filesystem::path& path, std::string_view bytes) {
    std::error_code error;
    if (std::filesystem::is_regular_file(path, error) &&
        std::filesystem::file_size(path, error) == bytes.size()) {
        const auto existing = read_binary_file(path, bytes.size());
        if (existing == bytes) return true;
    }
    error.clear();
    if (!path.parent_path().empty()) {
        std::filesystem::create_directories(path.parent_path(), error);
        if (error) return false;
    }
    const auto temporary = path.string() + ".tmp." +
        std::to_string(current_process_id()) + "." + random_hex_suffix();
    {
        std::ofstream output(temporary, std::ios::binary | std::ios::trunc);
        if (!output) return false;
        output.write(bytes.data(), static_cast<std::streamsize>(bytes.size()));
        output.flush();
        if (!output.good()) {
            output.close();
            std::filesystem::remove(temporary, error);
            return false;
        }
        output.close();
        if (!output) {
            std::filesystem::remove(temporary, error);
            return false;
        }
    }
#if defined(_WIN32)
    std::filesystem::remove(path, error);
    error.clear();
#endif
    std::filesystem::rename(temporary, path, error);
    if (error) {
        std::filesystem::remove(temporary, error);
        return false;
    }
    return true;
}

void render_json_string(std::string& out, std::string_view text) {
    out.push_back('"');
    for (const char raw : text) {
        const auto ch = static_cast<unsigned char>(raw);
        switch (ch) {
            case '"': out += "\\\""; break;
            case '\\': out += "\\\\"; break;
            case '\b': out += "\\b"; break;
            case '\f': out += "\\f"; break;
            case '\n': out += "\\n"; break;
            case '\r': out += "\\r"; break;
            case '\t': out += "\\t"; break;
            default:
                if (ch < 0x20) {
                    static constexpr char kHex[] = "0123456789abcdef";
                    out += "\\u00";
                    out.push_back(kHex[ch >> 4]);
                    out.push_back(kHex[ch & 0x0F]);
                } else {
                    out.push_back(static_cast<char>(ch));
                }
        }
    }
    out.push_back('"');
}

std::string render_frontend_manifest(const FrontendCacheEntry& entry) {
    std::string out = "{\"format\":\"keel.frontend.v1\",\"key\":";
    render_json_string(out, entry.key);
    out += ",\"kir\":";
    render_json_string(out, entry.kir_digest);
    out += ",\"loaded\":[";
    bool first = true;
    for (const auto& id : entry.loaded) {
        if (!first) out.push_back(',');
        first = false;
        render_json_string(out, id);
    }
    out += "]";
    out += ",\"files\":[";
    first = true;
    for (const auto& [path, digest] : entry.files) {
        if (!first) out.push_back(',');
        first = false;
        out += "{\"path\":";
        render_json_string(out, path);
        out += ",\"digest\":";
        render_json_string(out, digest);
        out.push_back('}');
    }
    out += "],\"packages\":[";
    first = true;
    for (const auto& package : entry.packages) {
        if (!first) out.push_back(',');
        first = false;
        out += "{\"name\":";
        render_json_string(out, package.name);
        out += ",\"files\":[";
        bool first_file = true;
        for (const auto& file : package.files) {
            if (!first_file) out.push_back(',');
            first_file = false;
            render_json_string(out, file);
        }
        out += "],\"bmeta\":";
        render_json_string(out, package.bmeta_digest);
        out += ",\"semantic\":";
        render_json_string(out, package.semantic_fingerprint);
        out += ",\"functions\":[";
        bool first_function = true;
        for (const auto& function : package.functions) {
            if (!first_function) out.push_back(',');
            first_function = false;
            render_json_string(out, function);
        }
        out += "],\"main\":";
        out += package.has_main ? "1" : "0";
        out.push_back('}');
    }
    out += "]}";
    return out;
}

std::vector<std::string> json_strings(const sema::Json& value) {
    std::vector<std::string> out;
    for (const auto& item : value.items()) out.push_back(item.text());
    return out;
}

bool parse_frontend_manifest(std::string_view bytes, FrontendCacheEntry& entry, std::string& error) {
    try {
        const auto root = sema::JsonReader(bytes).read();
        if (root.at("format").text() != "keel.frontend.v1") {
            error = "unsupported frontend cache manifest";
            return false;
        }
        entry.key = root.at("key").text();
        entry.kir_digest = root.at("kir").text();
        entry.loaded = json_strings(root.at("loaded"));
        if (entry.loaded.empty()) return false;
        for (const auto& item : root.at("files").items())
            entry.files.emplace_back(item.at("path").text(), item.at("digest").text());
        for (const auto& item : root.at("packages").items()) {
            FrontendCachePackage package;
            package.name = item.at("name").text();
            package.files = json_strings(item.at("files"));
            package.bmeta_digest = item.at("bmeta").text();
            package.semantic_fingerprint = item.at("semantic").text();
            package.functions = json_strings(item.at("functions"));
            const auto main_value = item.at("main").number<int64_t>();
            package.has_main = main_value && *main_value != 0;
            entry.packages.push_back(std::move(package));
        }
        return true;
    } catch (const std::exception& ex) {
        error = ex.what();
        return false;
    }
}

std::filesystem::path frontend_root() {
    if (const auto* cache = std::getenv("KEEL_CACHE_DIR"); cache && *cache)
        return std::filesystem::path(cache).lexically_normal();
    return build::resolve_global_cache_root();
}

std::filesystem::path frontend_entry_path(const std::filesystem::path& root,
                                          std::string_view key) {
    return root / "frontend-v1" / "entries" / std::string(key.substr(0, 2)) /
        (std::string(key) + ".json");
}

std::filesystem::path frontend_blob_path(const std::filesystem::path& root,
                                         std::string_view kind, std::string_view digest,
                                         std::string_view extension) {
    return root / "frontend-v1" / std::string(kind) / std::string(digest.substr(0, 2)) /
        (std::string(digest) + std::string(extension));
}

bool load_frontend_entry(const std::filesystem::path& root, const std::string& key,
                         FrontendCacheEntry& entry) {
    std::string error;
    const auto manifest = read_binary_file(frontend_entry_path(root, key), 128ull * 1024 * 1024);
    if (manifest.empty() || !parse_frontend_manifest(manifest, entry, error)) return false;
    if (entry.key != key || entry.kir_digest.size() != 64) return false;
    entry.kir = read_binary_file(
        frontend_blob_path(root, "kir", entry.kir_digest, ".kir"), 512ull * 1024 * 1024);
    return !entry.kir.empty() && build::blake3_hex(entry.kir) == entry.kir_digest;
}

bool store_frontend_entry(const std::filesystem::path& root, FrontendCacheEntry& entry) {
    if (entry.key.size() != 64) return false;
    entry.kir_digest = build::blake3_hex(entry.kir);
    if (!write_atomic(frontend_blob_path(root, "kir", entry.kir_digest, ".kir"), entry.kir))
        return false;
    return write_atomic(frontend_entry_path(root, entry.key), render_frontend_manifest(entry));
}

bool is_frontend_source_file(const std::filesystem::path& path) {
    const auto name = path.filename().string();
    if (name == "keel.mod" || name == "build.keel") return true;
    const auto extension = path.extension().string();
    return extension == ".keel" || extension == ".bmeta";
}

bool is_import_identifier(std::string_view name) {
    constexpr std::string_view identifier_chars =
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz_0123456789";
    return !name.empty() && !(name.front() >= '0' && name.front() <= '9') &&
        name.find_first_not_of(identifier_chars) == std::string_view::npos;
}

struct FrontendSourceFile {
    std::string relative;
    std::filesystem::path absolute;
    bool aliased;
};

struct FrontendSourceTree {
    std::vector<FrontendSourceFile> files;
    std::vector<std::pair<std::string, std::string>> links;
};

// Walk physical directories while retaining the lexical import paths. Only
// resolve actual links, and check cycles on the current branch so sibling
// aliases of one directory remain distinct inputs.
bool collect_frontend_tree(const std::filesystem::path& root, bool bundled,
                           FrontendSourceTree& tree) {
    std::vector<std::filesystem::path> ancestors;
    std::error_code error;
    const auto walk = [&](const auto& self, const std::filesystem::path& directory,
                          const std::filesystem::path& prefix, bool aliased) -> bool {
        ancestors.push_back(directory);
        std::filesystem::directory_iterator entry(directory, error), end;
        for (; !error && entry != end; entry.increment(error)) {
            const auto& path = entry->path();
            const auto status = entry->symlink_status(error);
            if (error) return false;
            const bool link = std::filesystem::is_symlink(status);
            const auto target_status = link ? entry->status(error) : status;
            if (error == std::errc::no_such_file_or_directory ||
                error == std::errc::too_many_symbolic_link_levels) {
                error.clear();
                continue;
            }
            if (error) return false;

            const auto name = path.filename();
            const bool is_directory = std::filesystem::is_directory(target_status);
            if (is_directory) {
                if (bundled ? !is_import_identifier(name.string())
                            : (name == ".git" || name == ".keel-cache" || name == "keel-out")) {
                    continue;
                }
            } else {
                if (!std::filesystem::is_regular_file(target_status)) continue;
                if (bundled ? (path.extension() != ".keel" && path.extension() != ".bmeta")
                            : !is_frontend_source_file(path)) {
                    continue;
                }
            }

            const auto relative = prefix / name;
            auto target = link ? std::filesystem::canonical(path, error) : path;
            if (error) return false;
            if (link) {
                // Keep links inside a root portable across worktrees. External
                // targets keep their absolute identity, including on retargets
                // that leave the mounted files byte-identical.
                const auto local_target = target.lexically_relative(root);
                const auto& identity = !local_target.empty() && *local_target.begin() != ".."
                    ? local_target : target;
                auto label = relative.generic_string();
                label.push_back('\0');
                label += "target";
                tree.links.emplace_back(std::move(label), build::blake3_hex(identity.generic_string()));
            }
            if (!is_directory) {
                tree.files.push_back({relative.generic_string(), std::move(target), aliased || link});
            } else if ((!link || std::ranges::find(ancestors, target) == ancestors.end()) &&
                       !self(self, target, relative, aliased || link)) {
                return false;
            }
        }
        ancestors.pop_back();
        return !error;
    };
    return walk(walk, root, {}, false);
}

// Stage-1 replaces the dots between import identifiers with path separators.
// An ancestor directory named std or x can be an unrelated system directory.
// Probe its immediate entries before walking it for importable paths.
bool has_bundled_import_candidates(const std::filesystem::path& root) {
    std::error_code error;
    std::filesystem::directory_iterator entry(root, error), end;
    for (; !error && entry != end; entry.increment(error)) {
        const auto extension = entry->path().extension();
        if (extension == ".keel" || extension == ".bmeta") return true;
        if (is_import_identifier(entry->path().filename().string()) &&
            entry->is_directory(error)) {
            return true;
        }
    }
    // If the probe could not classify the directory, use the full scan.
    return bool(error);
}

std::vector<std::filesystem::path> bundled_source_roots(
    const std::filesystem::path& project_root, const char* directory) {
    std::vector<std::filesystem::path> roots;
    const bool extension_root = std::string_view(directory) == "x";
    const auto add_root = [&](const std::filesystem::path& candidate) {
        std::error_code error;
        if (!std::filesystem::is_directory(candidate, error)) return;
        auto canonical = std::filesystem::weakly_canonical(candidate, error);
        if (error) canonical = candidate.lexically_normal();
        if (std::ranges::find(roots, canonical) != roots.end()) return;
        roots.push_back(std::move(canonical));
    };
    std::string installed = keel_backend_installed_root();
    if (installed.empty()) installed = keel_backend_source_root();
    if (!installed.empty()) add_root(std::filesystem::path(installed) / directory);
    const std::string source_root = keel_backend_source_root();
    if (!source_root.empty()) add_root(std::filesystem::path(source_root) / directory);
    add_root(project_root / directory);
    auto ancestor = project_root.parent_path();
    while (!ancestor.empty()) {
        const auto candidate = ancestor / directory;
        std::error_code error;
        if (std::filesystem::is_directory(candidate, error) && has_bundled_import_candidates(candidate))
            add_root(candidate);
        const auto parent = ancestor.parent_path();
        if (parent.empty() || parent == ancestor) break;
        ancestor = parent;
    }
    if (!extension_root) {
        std::error_code error;
        auto working = std::filesystem::current_path(error);
        if (!error) add_root(working / directory);
    }
    return roots;
}

// Aliased sources, bundled packages and dependency overlays are part of the
// options key. A change to any of these inputs also invalidates the patch base.
std::string fingerprint_frontend_inputs(FrontendCacheSession& session) {
    const auto& project = *session.project;
    std::vector<std::pair<std::string, std::string>> entries;
    std::string error;
    const auto record_source = [&](std::string path, std::string id) {
        session.source_ids.try_emplace(path, id);
        session.source_paths.try_emplace(std::move(id), std::move(path));
    };
    const auto hash_tree = [&](const FrontendSourceTree& tree, const std::string& prefix,
                               bool bundled) {
        for (const auto& [label, digest] : tree.links) entries.emplace_back(prefix + label, digest);
        for (const auto& source : tree.files) {
            const auto digest = hash_file_contents(source.absolute, error);
            if (!digest) return false;
            session.fingerprinted_sources.insert(source.absolute.generic_string());
            if (bundled || source.aliased) {
                entries.emplace_back(prefix + source.relative, *digest);
                record_source(source.absolute.generic_string(), prefix + source.relative);
            } else {
                session.files.emplace_back(source.relative, *digest);
                session.absolute_files.push_back(source.absolute);
                record_source(source.absolute.generic_string(), source.relative);
            }
        }
        return true;
    };

    FrontendSourceTree project_tree;
    if (!collect_frontend_tree(project.root, false, project_tree)) return {};
    std::ranges::sort(project_tree.files, {}, &FrontendSourceFile::relative);
    if (!hash_tree(project_tree, "@project/", false) || session.files.empty()) return {};

    for (const auto& [directory, label] : {std::pair{"std", "@stdlib"}, std::pair{"x", "@x"}}) {
        size_t contributing_roots = 0;
        for (const auto& root : bundled_source_roots(project.root, directory)) {
            FrontendSourceTree tree;
            if (!collect_frontend_tree(root, true, tree)) return {};
            if (tree.files.empty() && tree.links.empty()) continue;
            auto prefix = std::string(label);
            if (contributing_roots != 0) prefix += "-" + std::to_string(contributing_roots);
            ++contributing_roots;
            if (!hash_tree(tree, prefix + "/", true)) return {};
        }
    }
    for (const auto& [path, content] : project.overlay) {
        std::error_code relative_error;
        const auto relative = std::filesystem::relative(path, project.root, relative_error);
        std::string label = relative_error
            ? std::string(path)
            : "@overlay/" + relative.generic_string();
        entries.emplace_back(label, build::blake3_hex(content));
        record_source(fs::path(path).generic_string(), label);
    }
    std::ranges::sort(entries, {}, &std::pair<std::string, std::string>::first);
    std::string material = "keel.frontend.deps.v1\n";
    for (const auto& [label, digest] : entries) {
        material += label;
        material.push_back('\0');
        material += digest;
        material.push_back('\0');
    }
    return build::blake3_hex(material);
}

std::string executable_fingerprint() {
    static const std::string digest = [] {
        const auto path = current_executable_path(nullptr);
        const auto bytes = read_binary_file(path, 256ull * 1024 * 1024);
        if (bytes.empty()) return std::string{};
        // The compiler binary is the largest single input to the cache key and
        // hashing it serially costs tens of milliseconds on every build. Split
        // it into fixed chunks, hash them in parallel, then hash the ordered
        // chunk digests. The result is a full content digest and is stable
        // across runs and thread counts.
        constexpr size_t kChunk = 1u << 22;
        const auto chunks = (bytes.size() + kChunk - 1) / kChunk;
        std::vector<std::string> parts(chunks);
        std::vector<std::thread> workers;
        workers.reserve(chunks);
        for (size_t index = 0; index < chunks; ++index) {
            workers.emplace_back([&, index] {
                const auto begin = index * kChunk;
                parts[index] = build::blake3_hex(
                    std::string_view(bytes).substr(begin, std::min(kChunk, bytes.size() - begin)));
            });
        }
        for (auto& worker : workers) worker.join();
        std::string material = "keel.compiler.v1\n" + std::to_string(bytes.size()) + "\n";
        for (const auto& part : parts) material += part;
        return build::blake3_hex(material);
    }();
    return digest;
}

std::string compose_frontend_key(std::string_view compiler, std::string_view options,
                                 const std::vector<std::pair<std::string, std::string>>& files) {
    std::string material = "keel.frontend.entry.v1\ncompiler=";
    material += compiler;
    material += "\noptions=";
    material += options;
    material += "\n";
    for (const auto& [path, digest] : files) {
        material += path;
        material.push_back('\0');
        material += digest;
        material.push_back('\0');
    }
    return build::blake3_hex(material);
}

std::vector<std::string> split_lines(std::string_view text) {
    std::vector<std::string> lines;
    size_t start = 0;
    while (start < text.size()) {
        const auto end = text.find('\n', start);
        if (end == std::string_view::npos) {
            lines.emplace_back(text.substr(start));
            break;
        }
        auto line = text.substr(start, end - start);
        if (!line.empty() && line.back() == '\r') line.remove_suffix(1);
        lines.emplace_back(line);
        start = end + 1;
    }
    return lines;
}

bool parse_frontend_kir(std::string_view text, ParsedFrontendKir& parsed, std::string& error) {
    const auto lines = split_lines(text);
    for (size_t i = 0; i < lines.size();) {
        if (!lines[i].starts_with("FN ")) {
            parsed.segments.push_back({false, {}, {lines[i]}});
            ++i;
            continue;
        }
        FrontendKirSegment segment;
        segment.function = true;
        const auto name_end = lines[i].find_first_of(" \t", 3);
        segment.name = lines[i].substr(3, name_end == std::string::npos ? std::string::npos : name_end - 3);
        if (segment.name.empty()) {
            error = "KIR function has an empty name";
            return false;
        }
        while (i < lines.size()) {
            segment.lines.push_back(lines[i]);
            const bool end = lines[i] == "ENDFN";
            ++i;
            if (end) break;
        }
        if (segment.lines.empty() || segment.lines.back() != "ENDFN") {
            error = "unterminated KIR function `" + segment.name + "`";
            return false;
        }
        if (!parsed.blocks.emplace(segment.name, parsed.segments.size()).second) {
            error = "duplicate KIR function `" + segment.name + "`";
            return false;
        }
        parsed.segments.push_back(std::move(segment));
    }
    return true;
}

std::string render_frontend_kir(const ParsedFrontendKir& parsed) {
    std::string out;
    size_t size = 0;
    for (const auto& segment : parsed.segments) {
        for (const auto& line : segment.lines) size += line.size() + 1;
    }
    out.reserve(size);
    for (const auto& segment : parsed.segments) {
        for (const auto& line : segment.lines) {
            out += line;
            out.push_back('\n');
        }
    }
    return out;
}

// KIR renames compiler-generated locals (`$closure.N`, `$tmp.N`). The ids come
// from program-global counters, so a single-package compile numbers them
// differently from a whole-program compile. Any injective renaming is
// semantically identical, but remapping onto the cached ids keeps patched KIR
// byte-identical to a clean build.
template <typename Callback>
void for_each_generated_token(std::string_view text, std::string_view prefix,
                              Callback&& callback) {
    size_t position = 0;
    bool quoted = false;
    while (position < text.size()) {
        if (quoted) {
            if (text[position] == '\\' && position + 1 < text.size()) {
                position += 2;
                continue;
            }
            if (text[position] == '"') quoted = false;
            ++position;
            continue;
        }
        if (text[position] == '"') {
            quoted = true;
            ++position;
            continue;
        }
        if (text.substr(position, prefix.size()) != prefix) {
            ++position;
            continue;
        }
        size_t end = position + prefix.size();
        while (end < text.size() && text[end] >= '0' && text[end] <= '9') ++end;
        if (end > position + prefix.size()) callback(position, end);
        position = end;
    }
}

bool text_has_generated_token(std::string_view text, std::string_view prefix) {
    bool found = false;
    for_each_generated_token(text, prefix, [&](size_t, size_t) { found = true; });
    return found;
}

std::vector<std::string> collected_generated_tokens(const std::vector<std::string>& lines,
                                                    std::string_view prefix) {
    std::vector<std::string> tokens;
    std::unordered_set<std::string> seen;
    for (const auto& line : lines) {
        for_each_generated_token(line, prefix, [&](size_t begin, size_t end) {
            if (seen.insert(line.substr(begin, end - begin)).second)
                tokens.push_back(line.substr(begin, end - begin));
        });
    }
    return tokens;
}

std::string replace_generated_tokens(
    std::string_view text, std::string_view prefix,
    const std::unordered_map<std::string, std::string>& mapping) {
    std::string out;
    size_t copied = 0;
    for_each_generated_token(text, prefix, [&](size_t begin, size_t end) {
        out.append(text.substr(copied, begin - copied));
        const std::string token(text.substr(begin, end - begin));
        const auto found = mapping.find(token);
        out += found == mapping.end() ? token : found->second;
        copied = end;
    });
    out.append(text.substr(copied));
    return out;
}

std::string replace_closure_tokens(
    std::string_view text, const std::unordered_map<std::string, std::string>& mapping) {
    return replace_generated_tokens(text, "$closure.", mapping);
}

// Positional mapping is only applied when the counts match: that guarantees the
// rename is injective. A body edit that changes the temporary count keeps the
// single-package ids, which are still unique inside the function.
std::unordered_map<std::string, std::string> temporary_mapping(
    const std::vector<std::string>& base_lines, const std::vector<std::string>& new_lines) {
    std::unordered_map<std::string, std::string> mapping;
    const auto base = collected_generated_tokens(base_lines, "$tmp.");
    const auto fresh = collected_generated_tokens(new_lines, "$tmp.");
    if (base.size() != fresh.size()) return mapping;
    for (size_t i = 0; i < fresh.size(); ++i) mapping.emplace(fresh[i], base[i]);
    return mapping;
}

bool frontend_debug_enabled() {
    static const bool enabled = [] {
        const auto* value = std::getenv("KEEL_DEBUG_FRONTEND");
        return value && *value && std::string_view(value) != "0";
    }();
    return enabled;
}

void frontend_debug(std::string_view message) {
    if (frontend_debug_enabled()) std::cerr << "[frontend-cache] " << message << '\n';
}

bool patch_frontend_kir(std::string_view base_kir, std::string_view new_kir,
                        const FrontendCacheEntry& base_entry,
                        const FrontendCachePackage& changed_package,
                        std::string& output, std::string& error) {
    ParsedFrontendKir base;
    ParsedFrontendKir changed;
    if (!parse_frontend_kir(base_kir, base, error) ||
        !parse_frontend_kir(new_kir, changed, error)) {
        return false;
    }

    // `$trap.N` helpers are numbered per compilation just like closures, but
    // their companion `__keel_trap_env_N` symbols carry no package marker in
    // the call sites. Until the splice can remap the whole trap pair, a patch
    // must never guess: reject it so the driver performs a full rebuild.
    for (const auto& segment : changed.segments) {
        if (segment.function && segment.name.starts_with('$') &&
            !segment.name.starts_with("$closure.")) {
            error = "patch mode cannot remap generated function `" + segment.name + "`";
            return false;
        }
        for (const auto& line : segment.lines) {
            if (text_has_generated_token(line, "$trap.")) {
                error = "patch mode cannot remap generated trap helpers";
                return false;
            }
        }
    }

    std::unordered_map<std::string, std::string> function_package;
    std::unordered_set<std::string> old_changed_functions;
    for (const auto& package : base_entry.packages) {
        for (const auto& function : package.functions) {
            function_package.emplace(function, package.name);
            if (package.name == changed_package.name) old_changed_functions.insert(function);
        }
    }
    for (const auto& function : old_changed_functions) {
        if (!base.blocks.contains(function)) {
            error = "cached changed-package function `" + function + "` is missing from base KIR";
            return false;
        }
    }

    for (const auto& function : old_changed_functions) {
        if (!changed.blocks.contains(function)) {
            error = "changed package no longer defines `" + function + "`";
            return false;
        }
    }

    if (old_changed_functions.empty() && changed.segments.empty()) {
        error = "changed package produced no KIR";
        return false;
    }

    // Every non-function directive emitted by the single-package compile must
    // already exist verbatim in the cached whole-program KIR. Otherwise a
    // private aggregate/layout change would leave stale declarations behind.
    std::unordered_map<std::string, int64_t> base_directives;
    std::unordered_set<std::string> base_function_names;
    for (const auto& segment : base.segments) {
        if (segment.function) {
            base_function_names.insert(segment.name);
            continue;
        }
        for (const auto& line : segment.lines) ++base_directives[line];
    }
    std::unordered_map<std::string, int64_t> new_directives;
    for (const auto& segment : changed.segments) {
        if (segment.function) continue;
        for (const auto& line : segment.lines) {
            const auto& count = ++new_directives[line];
            if (line == "KIR 2") continue;
            const auto found = base_directives.find(line);
            if (found != base_directives.end() && found->second >= count) continue;
            // Metadata turns every imported function definition into an extern
            // declaration (`EXT name ret params`), which omits parameter names
            // and so never matches the cached `FN` header textually. Accept it
            // when the cached KIR defines a function with that name.
            if (line.starts_with("EXT ")) {
                const auto space = line.find(' ', 4);
                const auto name = line.substr(
                    4, space == std::string::npos ? std::string::npos : space - 4);
                if (base_function_names.contains(name)) continue;
            }
            error = "patched KIR introduced new directive `" + line + "`";
            return false;
        }
    }

    // Any function the single-package compile emits that the cached KIR has
    // never seen means a new monomorphization or generated helper appeared.
    for (const auto& segment : changed.segments) {
        if (!segment.function || segment.name.starts_with("$closure.")) continue;
        const auto found = base.blocks.find(segment.name);
        if (found == base.blocks.end()) {
            error = "single-package KIR introduced new function `" + segment.name + "`";
            return false;
        }
        // The declaration line carries the signature. Any drift there would
        // desynchronize callers cached in other packages.
        if (base.segments[found->second].lines.front() != segment.lines.front()) {
            error = "signature drift for function `" + segment.name + "`";
            return false;
        }
    }

    std::unordered_map<std::string, std::unordered_set<std::string>> closure_references;
    for (const auto& segment : base.segments) {
        if (!segment.function || segment.name.starts_with("$closure.")) continue;
        const auto package = function_package.find(segment.name);
        if (package == function_package.end()) continue;
        for (const auto& line : segment.lines) {
            for_each_generated_token(line, "$closure.", [&](size_t begin, size_t end) {
                closure_references[std::string(line.substr(begin, end - begin))].insert(package->second);
            });
        }
    }

    std::vector<std::string> old_changed_closures;
    for (const auto& [closure, packages] : closure_references) {
        if (!base.blocks.contains(closure)) continue;
        if (packages.contains(changed_package.name) && packages.size() != 1) {
            error = "closure `" + closure + "` is shared across packages";
            return false;
        }
        if (packages.size() == 1 && packages.contains(changed_package.name))
            old_changed_closures.push_back(closure);
    }
    std::ranges::sort(old_changed_closures, [](const auto& lhs, const auto& rhs) {
        uint64_t left = 0;
        uint64_t right = 0;
        const auto parse = [](const std::string& token, uint64_t& out) {
            const auto digits = token.substr(9);
            const auto result = std::from_chars(
                digits.data(), digits.data() + digits.size(), out);
            return result.ec == std::errc{};
        };
        if (!parse(lhs, left) || !parse(rhs, right)) return lhs < rhs;
        return left < right;
    });

    // Collect the closures the changed package emits, in KIR (= parse) order so
    // the ids line up with the cached block. Nested closures are followed
    // through their own bodies.
    std::vector<std::string> new_closures;
    std::unordered_set<std::string> seen_closures;
    const auto collect_closures = [&](const std::vector<std::string>& lines) {
        for (const auto& line : lines) {
            for_each_generated_token(line, "$closure.", [&](size_t begin, size_t end) {
                const std::string token(line.substr(begin, end - begin));
                if (seen_closures.insert(token).second) new_closures.push_back(token);
            });
        }
    };
    for (const auto& segment : changed.segments) {
        if (!segment.function || segment.name.starts_with("$closure.")) continue;
        if (!old_changed_functions.contains(segment.name)) continue;
        collect_closures(segment.lines);
    }
    for (size_t next = 0; next < new_closures.size(); ++next) {
        const auto found = changed.blocks.find(new_closures[next]);
        if (found == changed.blocks.end()) {
            error = "new KIR is missing closure `" + new_closures[next] + "`";
            return false;
        }
        collect_closures(changed.segments[found->second].lines);
    }
    if (old_changed_closures.size() != new_closures.size()) {
        error = "changed package closure count differs from the cached KIR";
        return false;
    }

    // Reuse the cached closure ids in order so an unchanged closure layout
    // reproduces the exact KIR a clean build would emit.
    std::unordered_map<std::string, std::string> closure_mapping;
    for (size_t i = 0; i < new_closures.size(); ++i)
        closure_mapping.emplace(new_closures[i], old_changed_closures[i]);

    ParsedFrontendKir result;
    result.segments.reserve(base.segments.size() + new_closures.size());
    std::unordered_set<std::string> old_closure_set(
        old_changed_closures.begin(), old_changed_closures.end());
    const auto remap_segment = [&](const FrontendKirSegment& cached,
                                   const FrontendKirSegment& fresh) {
        const auto temps = temporary_mapping(cached.lines, fresh.lines);
        FrontendKirSegment replacement;
        replacement.function = true;
        replacement.name = cached.name;
        replacement.lines.reserve(fresh.lines.size());
        for (const auto& line : fresh.lines) {
            auto text = replace_closure_tokens(line, closure_mapping);
            if (!temps.empty()) text = replace_generated_tokens(text, "$tmp.", temps);
            replacement.lines.push_back(std::move(text));
        }
        return replacement;
    };
    bool inserted_closures = false;
    for (const auto& segment : base.segments) {
        if (!segment.function) {
            result.segments.push_back(segment);
            continue;
        }
        if (old_changed_functions.contains(segment.name)) {
            const auto found = changed.blocks.find(segment.name);
            if (found == changed.blocks.end()) {
                error = "new KIR is missing function `" + segment.name + "`";
                return false;
            }
            result.segments.push_back(remap_segment(segment, changed.segments[found->second]));
            continue;
        }
        if (old_closure_set.contains(segment.name)) {
            if (!inserted_closures) {
                for (const auto& closure : new_closures) {
                    const auto found = changed.blocks.find(closure);
                    if (found == changed.blocks.end()) {
                        error = "new KIR is missing closure `" + closure + "`";
                        return false;
                    }
                    const auto cached = base.blocks.find(closure_mapping.at(closure));
                    if (cached == base.blocks.end()) {
                        error = "cached closure `" + closure_mapping.at(closure) + "` is missing";
                        return false;
                    }
                    result.segments.push_back(
                        remap_segment(base.segments[cached->second],
                                      changed.segments[found->second]));
                }
                inserted_closures = true;
            }
            continue;
        }
        result.segments.push_back(segment);
    }
    if (!new_closures.empty() && !inserted_closures) {
        error = "cached changed-package closures were not found in base KIR";
        return false;
    }
    output = render_frontend_kir(result);
    return true;
}

std::string normalize_frontend_path(std::string_view path) {
    auto normalized =
        std::filesystem::path(std::string(path)).lexically_normal().generic_string();
    while (normalized.starts_with("./")) normalized.erase(0, 2);
    if (normalized == ".") normalized.clear();
    return normalized;
}

// Package file lists originate in Stage-1's loader display paths, which may be
// relative to the import root rather than the project root. Resolve them to the
// manifest's canonical project-relative spelling at store time, then compare
// exactly. Ambiguous suffixes are deliberately left unmatched: a cache miss is
// safe, while patching the wrong package is not.
std::string canonical_package_file(const FrontendCacheSession& session,
                                   std::string_view file) {
    auto normalized = normalize_frontend_path(file);
    if (normalized.empty()) return {};
    std::error_code error;
    std::filesystem::path candidate(normalized);
    if (!candidate.is_absolute()) candidate = session.project->root / candidate;
    const auto canonical = std::filesystem::weakly_canonical(candidate, error);
    if (!error && std::filesystem::is_regular_file(canonical, error)) {
        auto relative = std::filesystem::relative(canonical, session.project->root, error);
        if (!error) return normalize_frontend_path(relative.generic_string());
    }
    std::vector<std::string> matches;
    for (size_t i = 0; i < session.absolute_files.size(); ++i) {
        const auto absolute = session.absolute_files[i].lexically_normal().generic_string();
        if (absolute.size() <= normalized.size() ||
            !absolute.ends_with(normalized) ||
            absolute[absolute.size() - normalized.size() - 1] != '/') {
            continue;
        }
        matches.push_back(session.files[i].first);
    }
    if (matches.size() == 1) return matches.front();
    return normalized;
}

bool frontend_path_matches(std::string_view lhs, std::string_view rhs) {
    return normalize_frontend_path(lhs) == normalize_frontend_path(rhs);
}

const FrontendCachePackage* package_for_file(const FrontendCacheEntry& entry,
                                             std::string_view relative) {
    for (const auto& package : entry.packages) {
        for (const auto& file : package.files) {
            if (frontend_path_matches(file, relative)) return &package;
        }
    }
    return nullptr;
}

bool store_frontend_bmeta(const std::filesystem::path& root, std::string_view json,
                          FrontendCachePackage& package, std::string& error) {
    build::HostBmeta meta;
    if (!build::parse_bmeta_json(json, meta, error)) return false;
    if (meta.pkg_name.empty()) {
        error = "package metadata is missing a package name";
        return false;
    }
    std::string encoded;
    if (!build::encode_bmeta_bin(meta, encoded, error)) return false;
    package.bmeta_digest = build::blake3_hex(encoded);
    package.semantic_fingerprint = meta.semantic_fingerprint;
    return write_atomic(
        frontend_blob_path(root, "bmeta", package.bmeta_digest, ".bmeta"), encoded);
}

bool read_frontend_bmeta(const std::filesystem::path& root, std::string_view digest,
                         std::string& json) {
    if (digest.size() != 64) return false;
    const auto bytes =
        read_binary_file(frontend_blob_path(root, "bmeta", digest, ".bmeta"), 64ull * 1024 * 1024);
    if (bytes.empty() || build::blake3_hex(bytes) != digest) return false;
    build::HostBmeta meta;
    std::string error;
    if (!build::decode_bmeta(bytes, meta, nullptr, error)) return false;
    json = meta.json_payload.empty() ? build::render_bmeta_json(meta) : meta.json_payload;
    return true;
}

std::string frontend_state_key(const FrontendCacheSession& session) {
    return build::blake3_hex(session.compiler_fingerprint + "\n" + session.options_key);
}

// One anchor per (compiler, options) pair: a `--release` build in the same
// worktree must not clobber the Debug entry a leaf edit wants to patch.
std::filesystem::path frontend_state_path(const FrontendCacheSession& session) {
    return session.local_root / ("frontend-entry-" + frontend_state_key(session).substr(0, 16) + ".v1");
}

void write_frontend_state(const FrontendCacheSession& session) {
    const auto text = frontend_state_key(session) + "\n" + session.all_key + "\n";
    (void)write_atomic(frontend_state_path(session), text);
}

bool read_frontend_state(const FrontendCacheSession& session, std::string& key) {
    const auto text = read_binary_file(frontend_state_path(session), 1024 * 1024);
    if (text.empty()) return false;
    std::istringstream input(text);
    std::string stored;
    if (!std::getline(input, stored) || !std::getline(input, key)) return false;
    return stored == frontend_state_key(session) && key.size() == 64;
}

std::string source_path_relative(const FrontendCacheSession& session, std::string_view path) {
    if (path.empty()) return {};
    std::error_code error;
    const std::filesystem::path input(path);
    const auto absolute = input.is_absolute() ? input : session.project->root / input;
    auto relative = std::filesystem::relative(
        std::filesystem::weakly_canonical(absolute, error), session.project->root, error);
    if (error) relative = input.lexically_normal();
    return relative.generic_string();
}

bool begin_frontend_cache(int64_t handle, std::string_view options_key) {
    frontend_session.reset();
    if (!handle) return false;
    if (const auto* enabled = std::getenv("KEEL_FRONTEND_CACHE");
        enabled && (std::string_view(enabled) == "0" || std::string_view(enabled) == "false")) {
        return false;
    }
    auto* project = &host_project(handle);
    if (project->root.empty()) return false;

    auto session = std::make_unique<FrontendCacheSession>();
    session->project = project;
    session->root = frontend_root();
    session->local_root = std::filesystem::path(project->root) / ".keel-cache";
    session->options_key = std::string(options_key);
    const auto started = std::chrono::steady_clock::now();
    const auto open_ms = [&](const char* label) {
        if (!frontend_debug_enabled()) return;
        const auto now = std::chrono::steady_clock::now();
        frontend_debug(std::string("open ") + label + ": " +
            std::to_string(std::chrono::duration_cast<std::chrono::milliseconds>(now - started).count()) +
            " ms");
    };
    session->compiler_fingerprint = executable_fingerprint();
    if (session->compiler_fingerprint.empty()) return false;
    open_ms("compiler");

    const auto dependency = fingerprint_frontend_inputs(*session);
    if (dependency.empty()) return false;
    session->options_key += "\ndeps=" + dependency;
    open_ms("hash-sources");
    session->all_key = compose_frontend_key(
        session->compiler_fingerprint, session->options_key, session->files);

    if (load_frontend_entry(session->root, session->all_key, session->base)) {
        open_ms("load-entry");
        session->base_valid = true;
        session->mode = 1;
        ++session->whole_hits;
        for (const auto& id : session->base.loaded) {
            const auto found = session->source_paths.find(id);
            if (found == session->source_paths.end()) {
                project->loaded_paths.clear();
                return false;
            }
            project->loaded_paths.push_back(found->second);
        }
        frontend_debug("whole-program frontend cache hit");
        frontend_session = std::move(session);
        return true;
    }

    std::string previous_key;
    if (!read_frontend_state(*session, previous_key)) {
        frontend_debug("no reusable local frontend state");
    } else if (previous_key == session->all_key) {
        frontend_debug("local state points at the current key");
    } else if (!load_frontend_entry(session->root, previous_key, session->base)) {
        frontend_debug("previous frontend entry is missing or corrupt");
    } else {
        std::unordered_map<std::string, std::string> previous;
        std::unordered_map<std::string, std::string> current;
        for (const auto& [path, digest] : session->base.files) previous.emplace(path, digest);
        for (const auto& [path, digest] : session->files) current.emplace(path, digest);
        if (previous.size() == current.size()) {
            std::string changed;
            bool compatible = true;
            for (const auto& [path, digest] : current) {
                const auto found = previous.find(path);
                if (found == previous.end()) {
                    compatible = false;
                    break;
                }
                if (found->second != digest) {
                    if (!changed.empty()) {
                        compatible = false;
                        break;
                    }
                    changed = path;
                }
            }
            if (compatible && !changed.empty()) {
                if (const auto* package = package_for_file(session->base, changed)) {
                    session->base_valid = true;
                    session->mode = 2;
                    session->changed_file = changed;
                    session->changed_package = package->name;
                    for (size_t i = 0; i < session->files.size(); ++i) {
                        if (session->files[i].first == changed) {
                            session->changed_absolute =
                                session->absolute_files[i].generic_string();
                            break;
                        }
                    }
                    session->package_hits =
                        session->base.packages.size() - 1;
                    session->package_misses = 1;
                    if (session->changed_absolute.empty()) {
                        frontend_debug("changed file has no absolute path");
                        session->mode = 0;
                        session->base_valid = false;
                    } else {
                        frontend_debug("one-package patch candidate: " + package->name);
                    }
                } else {
                    frontend_debug("changed file is not part of a cached package");
                }
            }
            if (!compatible || changed.empty()) {
                frontend_debug("previous entry does not describe a single-file edit");
            }
        } else {
            frontend_debug("previous entry has a different file set");
        }
    }
    frontend_session = std::move(session);
    return true;
}

// Builds the KBM2 blob for one package from the exact interface summary
// stage-1 already rendered. Doing the envelope framing and encoding here keeps
// the (expensive) JSON string work out of the self-hosted frontend.
bool store_frontend_package(const char* name, const char* files_json,
                           const char* functions_json, int64_t has_main,
                           std::string_view body) {
    if (!frontend_session || !frontend_session->cacheable || !name || !files_json || !functions_json)
        return false;
    FrontendCachePackage package;
    package.name = name;
    if (package.name.empty()) return false;
    try {
        std::unordered_set<std::string> seen_files;
        for (const auto& item : sema::JsonReader(files_json).read().items()) {
            auto file = canonical_package_file(*frontend_session, item.text());
            if (!file.empty() && seen_files.insert(file).second)
                package.files.push_back(std::move(file));
        }
        for (const auto& item : sema::JsonReader(functions_json).read().items())
            package.functions.push_back(item.text());
    } catch (const std::exception&) {
        return false;
    }
    package.has_main = has_main != 0;
    const auto fingerprint = build::blake3_hex(body);
    std::string envelope = "{\"version\":1,\"fingerprint\":";
    render_json_string(envelope, fingerprint);
    envelope += ",\"semantic_fingerprint\":";
    render_json_string(envelope, fingerprint);
    envelope += ",\"summary\":";
    envelope += body;
    envelope.push_back('}');
    std::string error;
    if (!store_frontend_bmeta(frontend_session->root, envelope, package, error)) {
        frontend_debug("store package " + package.name + ": " + error);
        return false;
    }
    frontend_session->pending_packages.push_back(std::move(package));
    return true;
}

bool store_frontend_session(std::string_view kir) {
    if (!frontend_session || !frontend_session->cacheable || frontend_session->mode == 1) return false;
    const auto started = std::chrono::steady_clock::now();
    const auto elapsed_ms = [&](const char* label) {
        if (!frontend_debug_enabled()) return;
        const auto now = std::chrono::steady_clock::now();
        frontend_debug(std::string("store ") + label + ": " +
            std::to_string(std::chrono::duration_cast<std::chrono::milliseconds>(now - started).count()) +
            " ms");
    };
    FrontendCacheEntry entry;
    for (const auto& path : frontend_session->project->loaded_paths) {
        const auto found = frontend_session->source_ids.find(path);
        if (found == frontend_session->source_ids.end()) return false;
        entry.loaded.push_back(found->second);
    }
    entry.packages = std::move(frontend_session->pending_packages);
    frontend_session->pending_packages.clear();
    if (entry.packages.empty()) return false;
    elapsed_ms("bmeta");
    ParsedFrontendKir parsed;
    std::string error;
    if (!parse_frontend_kir(kir, parsed, error)) return false;
    for (auto& package : entry.packages) {
        std::erase_if(package.functions, [&](const auto& function) {
            return !parsed.blocks.contains(function);
        });
    }
    entry.key = frontend_session->all_key;
    entry.files = frontend_session->files;
    entry.kir = std::string(kir);
    if (!store_frontend_entry(frontend_session->root, entry)) return false;
    elapsed_ms("entry");
    frontend_session->base = std::move(entry);
    frontend_session->base_valid = true;
    frontend_session->mode = 1;
    write_frontend_state(*frontend_session);
    return true;
}

bool patch_frontend_session(std::string_view kir, std::string_view bmeta_json) {
    if (!frontend_session || frontend_session->mode != 2 || !frontend_session->base_valid)
        return false;
    auto& session = *frontend_session;
    // A one-package patch can omit imports represented by cached metadata.
    // Resolve the full import graph again whenever it can affect native linkage.
    const auto native_path = [&](const std::string& path) {
        return native_dependency_path(session.project->native, path);
    };
    if (std::ranges::any_of(session.project->loaded_paths, native_path) ||
        std::ranges::any_of(session.base.loaded, [&](const auto& id) {
            const auto path = session.source_paths.find(id);
            return path == session.source_paths.end() || native_path(path->second);
        })) return false;
    if (!session.cacheable) {
        ++session.invalidations;
        return false;
    }
    const auto started = std::chrono::steady_clock::now();
    size_t slice_mark = 0;
    const auto slice_ms = [&](const char* label) {
        if (!frontend_debug_enabled()) return;
        const auto now = std::chrono::steady_clock::now();
        frontend_debug(std::string("patch ") + label + ": " +
            std::to_string(std::chrono::duration_cast<std::chrono::milliseconds>(now - started).count() -
                           slice_mark) +
            " ms");
        slice_mark = static_cast<size_t>(
            std::chrono::duration_cast<std::chrono::milliseconds>(now - started).count());
    };
    const auto* package = package_for_file(session.base, session.changed_file);
    if (!package) {
        frontend_debug("patch: changed file does not map to a cached package");
        ++session.invalidations;
        return false;
    }
    const std::string changed_package_name = package->name;

    build::HostBmeta updated;
    std::string error;
    if (!build::parse_bmeta_json(bmeta_json, updated, error) ||
        updated.semantic_fingerprint != package->semantic_fingerprint) {
        frontend_debug("patch: changed package exports changed, rebuilding");
        ++session.invalidations;
        return false;
    }

    std::string patched;
    if (!patch_frontend_kir(session.base.kir, kir, session.base, *package, patched, error)) {
        frontend_debug("patch: " + error);
        ++session.invalidations;
        return false;
    }
    slice_ms("splice");

    // The base entry is replaced unconditionally once the splice succeeds, so
    // move the (large) cached KIR instead of copying it.
    FrontendCacheEntry entry = std::move(session.base);
    session.base_valid = false;
    entry.key = session.all_key;
    entry.files = session.files;
    entry.kir = std::move(patched);
    for (auto& candidate : entry.packages) {
        if (candidate.name != changed_package_name) continue;
        if (!store_frontend_bmeta(session.root, bmeta_json, candidate, error)) {
            frontend_debug("patch: failed to store package metadata");
            ++session.invalidations;
            return false;
        }
    }
    slice_ms("bmeta");
    if (!store_frontend_entry(session.root, entry)) {
        frontend_debug("patch: failed to store patched entry");
        ++session.invalidations;
        return false;
    }
    slice_ms("store");
    session.base = std::move(entry);
    session.base_valid = true;
    session.mode = 1;
    ++session.patch_hits;
    write_frontend_state(session);
    return true;
}

}  // namespace

// Stage-1 registers its analyzer before parsing command-line options. Hand
// the existing parser its normal argv while preserving the runtime environment
// for the compiler and its launched program.
void prepare_stage1_cli() {
    std::vector<std::string> args;
#if defined(_WIN32)
    for (int i = 0; i < __argc; ++i) args.emplace_back(__argv[i]);
#elif defined(__APPLE__)
    const auto argc = *_NSGetArgc();
    auto** argv = *_NSGetArgv();
    for (int i = 0; i < argc; ++i) args.emplace_back(argv[i]);
#elif defined(__linux__)
    std::ifstream input("/proc/self/cmdline", std::ios::binary);
    for (std::string arg; std::getline(input, arg, '\0');) args.push_back(std::move(arg));
#endif
    if (args.size() < 3 || (args[1] != "run" && args[1] != "test")) return;
    const auto separator = std::find(args.begin() + 2, args.end(), "--");
    bool quarantine = false;
    const auto last = std::remove_if(args.begin() + 2, separator, [&](const std::string& arg) {
        if (args[1] == "test" && arg == "--sanitize=mem,quarantine") {
            quarantine = true;
            return true;
        }
        return arg == "--sanitize=mem";
    });
    if (last == separator) return;
    args.erase(last, separator);
    if (!enable_memory_sanitizer()) {
        std::cerr << "error: cannot set KEEL_SANITIZE_MEM\n";
        std::exit(2);
    }
    if (quarantine && !set_process_env("KEEL_SANITIZE_QUARANTINE", "1")) {
        std::cerr << "error: cannot set KEEL_SANITIZE_QUARANTINE\n";
        std::exit(2);
    }
    const auto executable = current_executable_path(args.front().c_str());
#if defined(_WIN32)
    std::vector<const char*> argv;
    for (const auto& arg : args) argv.push_back(arg.c_str());
    argv.push_back(nullptr);
    _execv(executable.c_str(), argv.data());
#else
    std::vector<char*> forwarded;
    for (auto& arg : args) forwarded.push_back(arg.data());
    forwarded.push_back(nullptr);
    ::execv(executable.c_str(), forwarded.data());
#endif
    std::cerr << "error: cannot restart compiler with memory sanitizer enabled: "
              << std::strerror(errno) << '\n';
    std::exit(2);
}

extern "C" int64_t keel_host_dispatch_tool(int argc, char** argv) {
    if (argc < 2) return 2;
    const std::string_view command = argv[1];
    try {
        if (command == "check" && !has_cli_option(argc, argv, "--ci-governance"))
            return run_check_cli(argc, argv, current_executable_path(argc > 0 ? argv[0] : nullptr));
        return run_cli(argc, argv);
    } catch (const std::exception& error) {
        std::cerr << "error: " << error.what() << '\n';
        return 1;
    }
}

extern "C" int64_t keel_host_valid_test_seed(const char* seed) {
    return seed && build::parse_cli_uint(seed).has_value();
}

namespace {
thread_local std::optional<build::BuildTimingsReport> build_timings;
}

extern "C" void keel_host_begin_build_timings() {
    build_timings.emplace();
}

extern "C" void keel_host_build_timing_span(int64_t phase, int64_t start_ns, int64_t elapsed_ns) {
    if (!build_timings) return;
    const auto start = static_cast<uint64_t>(start_ns / 1000);
    const auto elapsed = static_cast<uint64_t>(elapsed_ns / 1000);
    using build::BuildPhase;
    switch (phase) {
    case 1: build_timings->record_activity("project", "resolve", start, elapsed); break;
    case 2: build_timings->record_span(BuildPhase::Parse, "load and lex", start, elapsed); break;
    case 3: build_timings->record_span(BuildPhase::Parse, "parse and collect", start, elapsed); break;
    case 4: build_timings->record_span(BuildPhase::Sema, "comptime", start, elapsed); break;
    case 5: build_timings->record_span(BuildPhase::Sema, "sema and KIR emission", start, elapsed); break;
    case 6: build_timings->record_activity("backend", "compile and link", start, elapsed); break;
    }
}

extern "C" int64_t keel_host_finish_build_timings(const char* chrome, int64_t format, int64_t wall,
    int64_t deserialize, int64_t lower, int64_t codegen, int64_t link, int64_t hits, int64_t misses) {
    auto report = std::move(*build_timings);
    build_timings.reset();
    using build::BuildPhase;
    report.record_phase(BuildPhase::KirDeserialize, deserialize);
    report.record_phase(BuildPhase::LlvmLower, lower);
    report.record_phase(BuildPhase::LlvmCodegen, codegen);
    report.record_phase(BuildPhase::LldLink, link);
    report.record_cgus(hits, misses);
    report.finish_at(wall);
    if (format == 1) std::cerr << report.to_human();
    if (format == 2) std::cout << report.to_json();
    if (*chrome && !write_atomic(chrome, report.to_chrome_trace_json())) {
        std::cerr << "error: cannot write build timings trace `" << chrome << "`\n";
        return 1;
    }
    return 0;
}

extern "C" int64_t keel_host_link_release_kir(const char* kir, const char* output, const char* object,
                                              int64_t opt_level, int64_t self_link, const char* libraries,
                                              int64_t verify, int64_t retain) {
    return keel_backend_link_kir_with_symbols(kir, output, object, opt_level, self_link, libraries,
                                              verify, retain, KEEL_RELEASE_SYMBOLS_LINE_TABLES);
}

extern "C" int64_t keel_host_run_test(const char* executable, const char* cwd,
                                       int64_t sim, const char* seed, int64_t shrink,
                                       const char* track_alloc, int64_t quarantine) {
    try {
        ScopedEnvironment env;
        set_test_environment(env, sim != 0, seed, shrink != 0, track_alloc, quarantine != 0);
        const auto path = fs::absolute(executable).string();
        record_test_image(path);
        struct RestoreDirectory {
            fs::path path;
            ~RestoreDirectory() {
                std::error_code error;
                if (!path.empty()) fs::current_path(path, error);
            }
        } restore;
        if (cwd && *cwd) {
            restore.path = fs::current_path();
            fs::current_path(cwd);
        }
        return run_child(path);
    } catch (const std::exception& error) {
        std::cerr << "error: " << error.what() << '\n';
        return 1;
    }
}

// The Stage-1 metadata CLI writes its header to stdout. A regular .bmeta
// destination can also carry an adjacent executable comptime payload.
extern "C" const char* keel_host_bmeta_companion_path() {
    thread_local std::string result;
    result.clear();
    std::filesystem::path path;
#if defined(_WIN32)
    wchar_t buffer[32768];
    const auto length = GetFinalPathNameByHandleW(GetStdHandle(STD_OUTPUT_HANDLE),
                                                 buffer, std::size(buffer), FILE_NAME_NORMALIZED);
    if (length > 0 && length < std::size(buffer)) path.assign(buffer, buffer + length);
#elif defined(__APPLE__)
    char buffer[MAXPATHLEN];
    if (::fcntl(STDOUT_FILENO, F_GETPATH, buffer) == 0) path = buffer;
#elif defined(__linux__)
    std::error_code error;
    path = std::filesystem::read_symlink("/proc/self/fd/1", error);
#endif
    if (path.extension() == ".bmeta") result = path.replace_extension(".comptime").string();
    return result.c_str();
}

extern "C" void keel_host_bmeta_write_companion(const char* path, const char* header,
                                                 const char* payload) {
    if (!path || !header || !payload) return;
    if (!write_atomic(path, build::blake3_hex(header) + "\n" + payload))
        std::cerr << "error: cannot write comptime metadata companion `" << path << "`\n";
}

extern "C" int64_t keel_host_frontend_begin(int64_t handle, const char* options_key) {
    return begin_frontend_cache(handle, options_key ? options_key : "") ? 1 : 0;
}

extern "C" void keel_host_frontend_end() { frontend_session.reset(); }

extern "C" int64_t keel_host_frontend_mode() {
    return frontend_session ? frontend_session->mode : 0;
}

extern "C" const char* keel_host_frontend_kir() {
    if (!frontend_session || frontend_session->mode != 1 || !frontend_session->base_valid)
        return "";
    return frontend_session->base.kir.c_str();
}

extern "C" const char* keel_host_frontend_changed_package() {
    thread_local std::string result;
    result = frontend_session ? frontend_session->changed_package : std::string{};
    return result.c_str();
}

extern "C" const char* keel_host_frontend_patch_file() {
    thread_local std::string result;
    result = frontend_session ? frontend_session->changed_absolute : std::string{};
    return result.c_str();
}

extern "C" const char* keel_host_frontend_patch_package() {
    thread_local std::string result;
    result = frontend_session ? frontend_session->changed_package : std::string{};
    return result.c_str();
}

extern "C" const char* keel_host_frontend_bmeta(const char* path) {
    thread_local std::string result;
    result.clear();
    if (!frontend_session || frontend_session->mode != 2 || !path) return result.c_str();
    const auto relative = source_path_relative(*frontend_session, path);
    if (relative.empty() || relative == frontend_session->changed_file) return result.c_str();
    const auto* package = package_for_file(frontend_session->base, relative);
    if (!package) return result.c_str();
    // `main` must stay a definition, so its package is recompiled from source.
    if (package->has_main) return result.c_str();
    if (!read_frontend_bmeta(frontend_session->root, package->bmeta_digest, result))
        result.clear();
    return result.c_str();
}

extern "C" int64_t keel_host_frontend_store(const char* kir) {
    if (!kir) return 0;
    return store_frontend_session(kir) ? 1 : 0;
}

extern "C" int64_t keel_host_frontend_store_package(const char* name, const char* files_json,
                                                    const char* functions_json, int64_t has_main,
                                                    const char* body) {
    if (!body) return 0;
    return store_frontend_package(name, files_json, functions_json, has_main, body) ? 1 : 0;
}

extern "C" int64_t keel_host_frontend_patch(const char* kir, const char* bmeta_json) {
    if (!kir || !bmeta_json) return 0;
    return patch_frontend_session(kir, bmeta_json) ? 1 : 0;
}

extern "C" const char* keel_host_package_fingerprint(const char* package) {
    // Stage-1 retains the C strings until it emits its aggregate and context records.
    static thread_local std::unordered_map<std::string, std::string> fingerprints;
    const auto [item, inserted] = fingerprints.try_emplace(package);
    if (inserted) item->second = build::package_fingerprint(item->first);
    return item->second.c_str();
}

extern "C" uint64_t keel_host_semantic_id_64(const char* fingerprint, const char* name) {
    return build::semantic_id_64(fingerprint, name);
}

extern "C" const char* keel_host_frontend_digest(const char* text) {
    thread_local std::string result;
    result = build::blake3_hex(text ? std::string_view(text) : std::string_view{});
    return result.c_str();
}

extern "C" const char* keel_host_content_sha256(const char* text) {
    thread_local std::string result;
    result = sema::content_hash(text);
    return result.c_str();
}

extern "C" int64_t keel_host_write_analysis(const char* path, const char* text) {
    if (analysis_worker_document) {
        analysis_worker_document->assign(text);
        return 0;
    }
    return write_atomic(path, text) ? 0 : 1;
}

extern "C" uint64_t keel_host_float_bits(double value, int64_t width) {
    if (width == 4) return std::bit_cast<uint32_t>(static_cast<float>(value));
    return std::bit_cast<uint64_t>(value);
}

extern "C" void keel_host_frontend_disable_patch() {
    if (!frontend_session) return;
    frontend_session->project->loaded_paths.clear();
    frontend_session->mode = 0;
    frontend_session->base_valid = false;
}

extern "C" const char* keel_host_frontend_stat(const char* name) {
    thread_local std::string result = "0";
    if (!frontend_session || !name) return result.c_str();
    const std::string_view key(name);
    uint64_t value = 0;
    if (key == "whole_hits") value = frontend_session->whole_hits;
    else if (key == "patch_hits") value = frontend_session->patch_hits;
    else if (key == "package_hits") value = frontend_session->package_hits;
    else if (key == "package_misses") value = frontend_session->package_misses;
    else if (key == "invalidations") value = frontend_session->invalidations;
    else if (key == "mode") value = static_cast<uint64_t>(frontend_session->mode);
    result = std::to_string(value);
    return result.c_str();
}

extern "C" const char* keel_host_executable_suffix() {
#if defined(_WIN32)
    return ".exe";
#else
    return "";
#endif
}

// Legacy Stage-1 layout helpers lack a CompilerState parameter. Bind their
// pointer width for the current compiler invocation on this thread.
static thread_local int64_t stage1_pointer_width = 64;

extern "C" int64_t keel_host_pointer_width() { return stage1_pointer_width; }

extern "C" int64_t keel_host_set_pointer_width(int64_t width) {
    return std::exchange(stage1_pointer_width, width);
}

extern "C" const char* keel_host_os() {
#if defined(_WIN32)
    return "windows";
#elif defined(__APPLE__)
    return "macos";
#else
    return "linux";
#endif
}

extern "C" const char* keel_host_arch() {
#if defined(__aarch64__) || defined(_M_ARM64)
    return "aarch64";
#else
    return "x86_64";
#endif
}

extern "C" int64_t keel_host_create_output_directory(const char* path) {
    std::error_code error;
    fs::create_directories(fs::path(path).parent_path(), error);
    if (error) std::cerr << "error: " << error.message() << '\n';
    return error ? 1 : 0;
}

#if defined(_MSC_VER)
extern "C" const char* keel_stage1_compile_build_artifact(const char*, int64_t, const char*, int64_t);
extern "C" const char* keel_missing_stage1_compile_artifact(const char*, int64_t, const char*, int64_t) { return ""; }
#pragma comment(linker, "/alternatename:keel_stage1_compile_build_artifact=keel_missing_stage1_compile_artifact")
#else
extern "C" __attribute__((weak))
const char* keel_stage1_compile_build_artifact(const char*, int64_t, const char*, int64_t) { return ""; }
#endif

namespace {

std::string native_link_arguments(const NativeLinkInputs& inputs, std::string_view libraries, bool archive) {
    std::string args;
    const auto push = [&](const std::string& arg) {
        if (arg.find('\n') != std::string::npos) throw std::runtime_error("newline in native link argument");
        args += arg;
        args += '\n';
    };
    for (const auto& object : inputs.objects) push(object);
    if (!archive) {
        if (!libraries.empty()) {
            args += libraries;
            if (!args.ends_with('\n')) args += '\n';
        }
        for (const auto& library : inputs.libraries) push(library);
    }
    return args;
}

void compile_stage1_prerequisite(const HostProject& parent, const build::BuildStep& artifact,
                                 const fs::path& source, const fs::path& output) {
    HostProject project{.root = parent.root, .overlay = parent.overlay, .x_dependency = parent.x_dependency};
    const auto handle = static_cast<int64_t>(reinterpret_cast<uintptr_t>(&project));
    const bool testing = artifact.kind == build::StepKind::CompileTest;
    struct RestoreFrontend {
        std::unique_ptr<FrontendCacheSession> previous = std::move(frontend_session);
        ~RestoreFrontend() { frontend_session = std::move(previous); }
    } restore;
    const auto* kir = keel_stage1_compile_build_artifact(source.string().c_str(), handle, artifact.target.c_str(), testing);
    if (!kir || !*kir) throw std::runtime_error("failed to compile build prerequisite " + artifact.name);
    const auto inputs = resolve_native_inputs(parent.root, parent.native, project.loaded_paths, source, artifact.target,
        testing, frontend_root(), artifact.id);
    const bool archive = artifact.kind == build::StepKind::CompileLib && !artifact.shared_library;
    const auto args = native_link_arguments(inputs, {}, archive);
    const auto path = output.string();
    const auto opt = native_artifact_opt_level(artifact);
    const auto status = archive ? keel_backend_archive_kir(kir, path.c_str(), "", opt, args.c_str(), 0)
        : artifact.shared_library ? keel_backend_link_shared_kir_ex(kir, path.c_str(), "", opt, 0, args.c_str(), 0, 0)
        : keel_backend_link_kir_ex(kir, path.c_str(), "", opt, 0, args.c_str(), 0, 0);
    if (status != 0) throw std::runtime_error("failed to link build prerequisite " + artifact.name);
}

}  // namespace

extern "C" int64_t keel_host_resolve_project(const char* input, const char* command, const char* target,
                                             int64_t system_libs, int64_t eject, int64_t help,
                                             const char* definitions) {
    try {
        auto project = std::make_unique<HostProject>();
        const auto path = *input ? fs::weakly_canonical(fs::absolute(input)) : fs::current_path();
        const bool directory = !*input || fs::is_directory(path);
        auto root = directory ? path : path.parent_path();
        while (!fs::is_regular_file(root / "keel.mod")) {
            if (root == root.parent_path()) {
                root.clear();
                break;
            }
            root = root.parent_path();
        }
        if (root.empty() && directory) throw std::runtime_error("no keel.mod found");
        auto& manifest = project->native.manifest;
        if (!root.empty()) project->overlay = load_project_overlay(root, manifest, &project->native);
        project->root = root.generic_string();
        project->x_dependency = manifest.has_dependency_alias("x");
        const std::string_view action(command);
        Options options;
        options.target_triple = target;
        options.system_libs = system_libs != 0;
        options.eject_build = eject != 0;
        options.build_help = help != 0;
        options.command = action == "build" ? Options::Command::Build : Options::Command::Check;
        std::istringstream flags(definitions);
        for (std::string flag; std::getline(flags, flag);) {
            const auto equal = flag.find('=');
            options.define_opts.emplace_back(flag.substr(0, equal),
                equal == std::string::npos ? "true" : flag.substr(equal + 1));
        }
        project->native.flags.insert(options.define_opts.begin(), options.define_opts.end());
        if (!directory) {
            project->inputs.push_back({path.generic_string()});
        } else {
            project->cwd = project->root;
            const auto layout = build::synthesize_default_dag(root.string(), manifest);
            const NativeBuild::Compile compile = [parent = project.get()](const auto& artifact, const auto& source,
                                                                       const auto& output) {
                compile_stage1_prerequisite(*parent, artifact, source, output);
            };
            ProjectEntry selected;
            if (action == "test") {
                project->inputs = script_test_inputs(options, root, project->native, compile);
                if (project->inputs.empty()) {
                    const auto& entry = layout.entry_bin.empty() ? layout.entry_lib : layout.entry_bin;
                    if (!entry.empty()) project->inputs.push_back({fs::path(entry).generic_string()});
                    for (const auto& test : layout.test_files) project->inputs.push_back({fs::path(test).generic_string()});
                }
                if (project->inputs.empty()) throw std::runtime_error("no project test sources found");
            } else {
                selected = resolve_project_entry(options, root, project->native, layout, compile);
                if (!selected.input.source.empty()) project->inputs.push_back(std::move(selected.input));
            }
            if (action == "build" && !project->inputs.empty()) {
                if (selected.library_file.empty()) {
                    const auto suffix = std::string_view(target).starts_with("wasm") ? ".wasm" : keel_host_executable_suffix();
                    project->output = (root / "keel-out/bin" / (manifest.name + suffix)).generic_string();
                } else {
                    project->library_output = selected.shared ? 2 : 1;
                    project->output = (root / "keel-out/lib" / selected.library_file).generic_string();
                }
            }
        }
        return static_cast<int64_t>(reinterpret_cast<uintptr_t>(project.release()));
    } catch (const std::exception& error) {
        host_project_error = error.what();
        return 0;
    }
}

extern "C" const char* keel_host_project_error() { return host_project_error.c_str(); }

extern "C" void keel_host_close_project(int64_t handle) { delete &host_project(handle); }

#if defined(_MSC_VER)
extern "C" const char* keel_stage1_verify_split_sources(const char*, int64_t, const char*);
#pragma comment(linker, "/alternatename:keel_stage1_verify_split_sources=keel_missing_split_source_verifier")
extern "C" const char* keel_missing_split_source_verifier(const char*, int64_t, const char*) {
    return nullptr;
}
#else
extern "C" __attribute__((weak))
const char* keel_stage1_verify_split_sources(const char*, int64_t, const char*) {
    return nullptr;
}
#endif

extern "C" int64_t keel_host_prepare_wasm_split(int64_t handle, const char* plan, const char* target,
                                                 int64_t apply, int64_t dry_run) {
    auto& project = host_project(handle);
    if (project.inputs.size() != 1) {
        std::cerr << "error: WASM split plan requires exactly one application entry\n";
        return 1;
    }
    const auto root = wasm_project_root(project.inputs.front().source, {project.root, project.x_dependency});
    const auto verify_sources = [root, input = project.inputs.front().source, project_root = project.root, target = std::string(target),
                      base_overlay = project.overlay, x_dependency = project.x_dependency](
                         const build::WasmSplitSources& candidates) -> std::string {
        HostProject candidate{.root = project_root, .overlay = base_overlay, .x_dependency = x_dependency};
        for (const auto& [file, source] : candidates)
            candidate.overlay.insert_or_assign((root / file).string(), source);
        const auto handle = static_cast<int64_t>(reinterpret_cast<uintptr_t>(&candidate));
        const auto* diagnostic = keel_stage1_verify_split_sources(input.c_str(), handle, target.c_str());
        return diagnostic ? diagnostic : "Stage-1 source verifier is unavailable";
    };
    project.wasm_split = prepare_wasm_split(plan, root, apply != 0, dry_run != 0, project.overlay, verify_sources);
    return !project.wasm_split ? 1 : dry_run ? -1 : 0;
}

extern "C" int64_t keel_host_wasm_chunks(int64_t handle, const char* input, const char* target,
                                         int64_t opt_level, const char* output, int64_t emit,
                                         const char* manifest, const char* base_url, int64_t wasm_debug,
                                         const char* stage1_kir) {
    Options options;
    options.command = emit ? Options::Command::Build : Options::Command::Check;
    options.input_path = input;
    options.target_triple = target;
    options.opt_level = static_cast<int>(opt_level);
    options.wasm_static_manifest = manifest;
    options.wasm_base_url = base_url;
    options.wasm_debug = wasm_debug != 0;
    if (*output) {
        options.output_path = output;
        options.output_specified = true;
    }
    const auto& project = host_project(handle);
    return execute_impl(options, &project.overlay, build::WasmChunkMode::Layered,
                        {project.root, project.x_dependency}, stage1_kir, project.wasm_split ? &*project.wasm_split : nullptr);
}

extern "C" int64_t keel_host_wasm_trace(int64_t handle, const char* input, const char* target,
                                        int64_t opt_level, const char* output, const char* keep_object,
                                        int64_t wasm_debug, const char* libraries, const char* kir) {
    Options options;
    options.command = Options::Command::Build;
    options.wasm_trace = true;
    options.input_path = input;
    options.target_triple = target;
    options.opt_level = static_cast<int>(opt_level);
    options.output_path = output;
    options.output_specified = true;
    options.keep_object = keep_object;
    options.wasm_debug = wasm_debug != 0;
    std::istringstream input_libraries(libraries);
    for (std::string library; std::getline(input_libraries, library);)
        if (!library.empty()) options.extra_libs.push_back(std::move(library));
    const auto& project = host_project(handle);
    try {
        return execute_wasm_stage1(options, &project.overlay, {project.root, project.x_dependency}, kir);
    } catch (const std::exception& error) {
        std::cerr << "error: " << error.what() << '\n';
        return 1;
    }
}

extern "C" int64_t keel_host_observed_build(int64_t handle, const char* input, const char* kir,
    const char* output, const char* keep_object, int64_t opt, const char* libraries, int64_t self_link,
    const char* anchors, int64_t verify_lock, int64_t release_symbols) {
    if (*anchors && !validate_obs_anchors(anchors)) return 2;
    const auto& project = host_project(handle);
    try {
        Options options;
        options.input_path = input;
        options.target_triple.clear();
        options.obs_anchors = anchors;
        options.verify_perf_lock = verify_lock != 0;
        options.opt_level = static_cast<int>(opt);
        sema::TypePool types;
        ir::IrModule module;
        codegen::KirModuleContracts contracts;
        codegen::KirSourceLocationTable locations;
        std::vector<codegen::CoroFrameEvidence> frames;
        std::string error;
        if (!codegen::deserialize_kir_module(kir, types, module, error, &locations, &contracts))
            throw std::runtime_error(error);
        const ScratchDirectory scratch(fs::temp_directory_path(), "keel-observed-");
        const auto object = *keep_object ? std::string(keep_object) : (scratch.path / "program.o").string();
        auto link = self_link ? codegen::LlvmBackend::bootstrap_link_libraries() : std::vector<std::string>{};
        std::istringstream requested(libraries);
        for (std::string library; std::getline(requested, library);)
            if (!library.empty()) link.push_back(std::move(library));
#if defined(__linux__)
        link.emplace_back("--build-id");
#endif
        codegen::LlvmBackend backend;
        const codegen::CodegenOptions codegen_options{.opt_level = options.opt_level, .verify_llvm = true,
            .contracts = &contracts, .release_symbols = release_symbols ? codegen::CodegenOptions::ReleaseSymbols::LineTables :
                codegen::CodegenOptions::ReleaseSymbols::None, .coro_frame_evidence = &frames};
        if (!backend.compile_object(module, object, error, codegen_options, &locations) ||
            !codegen::LlvmBackend::link_executable(object, output, error, link, codegen_options))
            throw std::runtime_error(error);
        return finish_observed_build(options, output, {project.root, project.x_dependency}, &project.overlay, frames, &locations);
    } catch (const std::exception& error) {
        std::cerr << "error: " << error.what() << '\n';
        return 1;
    }
}

extern "C" int64_t keel_host_run_probe(int64_t handle, const char* input, const char* kir,
    const char* text, const char* libraries, int64_t args_start, int64_t testing,
    int64_t sim, const char* seed, int64_t shrink, const char* track_alloc, int64_t quarantine) {
    const auto& project = host_project(handle);
    try {
        const auto spec = build::parse_ephemeral_probe(text);
        if (!spec) {
            print_probe_status("denied", R"({"reason":"invalid probe specification"})");
            return 2;
        }
        if (project.inputs.size() != 1) throw std::runtime_error("specify a single probe fixture source file");
        const auto snapshot = observation_snapshot(input, &project.overlay);
        const auto semantic = sema::JsonReader(snapshot).read();
        const auto& declarations = semantic.at("symbols").items();
        const auto declaration = std::ranges::find_if(declarations, [&](const auto& item) {
            return item.at("kind").text() == "fn" && item.at("qualified_name").text() == spec->target();
        });
        sema::TypePool types;
        ir::IrModule module;
        codegen::KirSourceLocationTable locations;
        codegen::KirModuleContracts contracts;
        std::string error;
        if (!codegen::deserialize_kir_module(kir, types, module, error, &locations, &contracts))
            throw std::runtime_error(error);
        const auto root = wasm_project_root(input, {project.root, project.x_dependency});
        const auto key = build::blake3_hex(kir);
        std::vector<BoundProbeSymbol> bound;
        std::vector<build::ProbeCguSymbol> symbols;
        if (declaration != declarations.end()) {
            const auto name = declaration->at("name").text();
            const auto file = fs::weakly_canonical(fs::path(input).parent_path() / declaration->at("file").text());
            const auto line = declaration->at("line").number<uint32_t>().value_or(0);
            for (const auto& fn : module.functions) {
                if (fn.is_extern || fn.from_metadata) continue;
                const auto loc = locations.functions.find(fn.name);
                if (loc == locations.functions.end() ||
                    fs::weakly_canonical(fs::path(input).parent_path() / loc->second.file) != file) continue;
                const bool same_name = fn.name == name || fn.name == spec->target();
                if (!same_name && loc->second.first.line != line) continue;
                bound.push_back(bind_probe_symbol(fn, types, spec->target(), key, declarations));
                symbols.push_back(bound.back().metadata);
            }
        }
        const auto resolution = build::resolve_ephemeral_probe(*spec, snapshot, symbols);
        const auto compiler = current_executable_path(nullptr);
        auto toolchain = codegen::executable_build_id(compiler);
        if (toolchain.empty()) toolchain = build::blake3_hex(read_wasm_input(compiler));
        toolchain += codegen::coro_mode_name(selected_coro_mode());
        const auto shadow = build::plan_ephemeral_probe_shadow(root, resolution, 1, toolchain);
        if (!shadow) {
            const auto status = resolution.status() == build::ProbeStatus::denied ? "denied" : "unavailable";
            print_probe_status(status, resolution.json());
            return 1;
        }

        const ScratchDirectory scratch(fs::temp_directory_path(), "keel-probe-");
        const auto object = (scratch.path / "probe.o").string();
        const auto executable = (scratch.path / (std::string("program") + keel_host_executable_suffix())).string();
        const auto hits_path = (scratch.path / "hits").string();
        const auto stdout_path = (scratch.path / "stdout").string();
        const codegen::EphemeralProbeOptions probe{shadow->site().symbol, &*spec, std::move(bound.front().arguments)};
        const codegen::CodegenOptions options{.opt_level = 0, .enable_cgu_cache = false, .verify_llvm = true,
            .contracts = &contracts, .ephemeral_probe = &probe};
        if (!fs::is_regular_file(shadow->object_path())) {
            codegen::LlvmBackend backend;
            if (!backend.compile_object(module, object, error, options, &locations)) throw std::runtime_error(error);
            if (!shadow->store_object(read_wasm_input(object))) throw std::runtime_error("cannot publish the local shadow CGU");
        }
        std::vector<std::string> link;
        std::istringstream requested(libraries);
        for (std::string library; std::getline(requested, library);)
            if (!library.empty()) link.push_back(std::move(library));
#if defined(__linux__)
        link.emplace_back("--build-id");
#endif
        if (!codegen::LlvmBackend::link_executable(shadow->object_path().string(), executable, error, link, options))
            throw std::runtime_error(error);
        const auto start = keel_monotonic_now_ns();
        int64_t status;
        {
            ScopedEnvironment env;
            env.set("KEEL_EPHEMERAL_PROBE_OUT", hits_path.c_str());
            if (testing) set_test_environment(env, sim != 0, seed, shrink != 0, track_alloc, quarantine != 0);
            RedirectStdout redirect(stdout_path.c_str());
            status = keel_host_run(executable.c_str(), testing ? INT64_MAX : args_start, project.cwd.c_str());
        }
        const auto end = keel_monotonic_now_ns();
        auto build_id = codegen::executable_build_id(executable);
        if (build_id.empty()) build_id = "blake3:" + build::blake3_hex(read_wasm_input(executable));
        build::EphemeralProbeRecorder<KEEL_EPHEMERAL_PROBE_HITS> recorder(spec->max_hits());
        std::ifstream hits(hits_path, std::ios::binary);
        keel_ephemeral_probe_hit_t hit{};
        while (hits.read(reinterpret_cast<char*>(&hit), sizeof(hit))) {
            if (hit.count != spec->capture().size() || hit.count > KEEL_EPHEMERAL_PROBE_FIELDS)
                throw std::runtime_error("invalid ephemeral probe record");
            if (!recorder.record(hit.mono_ns, std::span(hit.values).first(hit.count))) break;
        }
        auto report = recorder.json(build_id, start, end);
        report.pop_back();
        std::cout << report << ",\"process\":{\"exit_code\":" << status << ",\"output\":"
                  << doc_detail::json_quote(read_binary_file(stdout_path, 1024 * 1024)) << "}}\n";
        return status;
    } catch (const std::exception& error) {
        print_probe_status("unavailable", "{\"reason\":" + doc_detail::json_quote(error.what()) + "}");
        return 1;
    }
}

extern "C" int64_t keel_host_project_input_count(int64_t handle) {
    return static_cast<int64_t>(host_project(handle).inputs.size());
}

extern "C" const char* keel_host_project_input(int64_t handle, int64_t index) {
    return host_project(handle).inputs.at(static_cast<size_t>(index)).source.c_str();
}

extern "C" const char* keel_host_project_output(int64_t handle) { return host_project(handle).output.c_str(); }
extern "C" const char* keel_host_project_root(int64_t handle) { return host_project(handle).root.c_str(); }
extern "C" const char* keel_host_project_cwd(int64_t handle) { return host_project(handle).cwd.c_str(); }
extern "C" int64_t keel_host_project_library_output(int64_t handle) { return host_project(handle).library_output; }
extern "C" int64_t keel_host_project_x_dependency(int64_t handle) { return handle && host_project(handle).x_dependency; }

extern "C" void keel_host_reset_loaded_sources(int64_t handle) {
    if (handle) host_project(handle).loaded_paths.clear();
}

extern "C" void keel_host_record_loaded_source(int64_t handle, const char* path) {
    if (handle) host_project(handle).loaded_paths.emplace_back(path);
}

extern "C" int64_t keel_host_prepare_native_link(int64_t handle, int64_t index, const char* target,
                                                  int64_t testing, const char* libraries, const char* cache,
                                                  int64_t archive) {
    try {
        auto& project = host_project(handle);
        const auto& entry = project.inputs.at(static_cast<size_t>(index));
        const auto inputs = resolve_native_inputs(project.root, project.native, project.loaded_paths, entry.source,
            target, testing != 0, *cache ? fs::path(cache) : frontend_root(), entry.step);
        project.native_link_args = native_link_arguments(inputs, libraries, archive != 0);
        return 0;
    } catch (const std::exception& error) {
        std::cerr << "error: " << error.what() << '\n';
        return 1;
    }
}

extern "C" int64_t keel_host_finish_project_build(int64_t handle, int64_t index, const char* output) {
    try {
        auto& project = host_project(handle);
        const auto& entry = project.inputs.at(static_cast<size_t>(index));
        if (project.native.script && entry.step != build::kInvalidStep)
            project.native.script->finish(entry.step, output);
        return 0;
    } catch (const std::exception& error) {
        std::cerr << "error: " << error.what() << '\n';
        return 1;
    }
}

extern "C" const char* keel_host_native_link_args(int64_t handle) {
    return host_project(handle).native_link_args.c_str();
}

namespace {

struct AnalysisFileStamp {
#if defined(_WIN32)
    fs::file_time_type modified;
    uintmax_t size;
#else
    dev_t device;
    ino_t inode;
    time_t changed_seconds;
    long changed_nanoseconds;
    off_t size;
#endif
    bool operator==(const AnalysisFileStamp&) const = default;
};

std::optional<AnalysisFileStamp> analysis_file_stamp(const fs::path& path) {
#if defined(_WIN32)
    std::error_code error;
    const auto modified = fs::last_write_time(path, error);
    if (error) return {};
    const auto size = fs::file_size(path, error);
    if (error) return {};
    return AnalysisFileStamp{modified, size};
#else
    struct stat info{};
    if (::stat(path.c_str(), &info) != 0 || !S_ISREG(info.st_mode)) return {};
#if defined(__APPLE__)
    const auto changed = info.st_ctimespec;
#else
    const auto changed = info.st_ctim;
#endif
    return AnalysisFileStamp{info.st_dev, info.st_ino, changed.tv_sec, changed.tv_nsec, info.st_size};
#endif
}

struct AnalysisWorkerSources {
    struct CachedFile {
        AnalysisFileStamp stamp;
        std::string text;
    };
    std::unordered_map<std::string, CachedFile> disk;
    ModuleLoader::Overlay overlays;

    const char* read(const std::string& path, const ModuleLoader::Overlay& project_overlay) {
        // The loader falls back to disk on "". A space keeps an empty
        // overlay token-free, and the worker restores its exact source text.
        if (const auto file = overlays.find(path); file != overlays.end())
            return file->second.empty() ? " " : file->second.c_str();
        if (const auto file = project_overlay.find(path); file != project_overlay.end())
            return file->second.c_str();
        const auto stamp = analysis_file_stamp(path);
        if (!stamp) {
            disk.erase(path);
            return "";
        }
        if (const auto cached = disk.find(path); cached != disk.end() && cached->second.stamp == *stamp)
            return cached->second.text.c_str();
        std::ifstream input(path, std::ios::binary);
        if (!input) return "";
        std::ostringstream text;
        text << input.rdbuf();
        if (input.bad()) return "";
        const auto file = disk.insert_or_assign(path, CachedFile{*stamp, std::move(text).str()}).first;
        return file->second.text.c_str();
    }
};

}  // namespace

extern "C" const char* keel_host_source_path(int64_t handle, const char* candidate) {
    if (!handle) return "";
    thread_local std::string path;
    std::error_code error;
    auto absolute = fs::weakly_canonical(candidate, error);
    if (error) return "";
    const auto& project = host_project(handle);
    const auto key = absolute.make_preferred().string();
    if (!project.overlay.contains(key) &&
        (!project.analysis_sources || !project.analysis_sources->overlays.contains(key))) return "";
    path = absolute.generic_string();
    return path.c_str();
}

extern "C" const char* keel_host_source_text(int64_t handle, const char* path) {
    if (!path) return "";
    auto* project = handle ? &host_project(handle) : nullptr;
    const auto key = fs::path(path).make_preferred().string();
    if (project && project->analysis_sources && project->analysis_sources->overlays.contains(key))
        return project->analysis_sources->read(key, project->overlay);
    if (frontend_session && frontend_session->cacheable && path) {
        // Relative imports from a resolved link can reach files outside the
        // walked trees. Only publish entries whose source reads were covered.
        std::string resolved(path);
#if defined(_WIN32)
        // Stage-1's realpath uses _fullpath on Windows, which preserves links.
        std::error_code error;
        const auto canonical = fs::canonical(path, error).generic_string();
        if (!error) resolved = canonical;
#endif
        if (!frontend_session->fingerprinted_sources.contains(resolved) &&
            !frontend_session->project->overlay.contains(fs::path(path).make_preferred().string())) {
            frontend_debug("source outside frontend fingerprint; disabling cache storage");
            frontend_session->cacheable = false;
        }
    }
    if (path && fs::path(path).extension() == ".bmeta") {
        // The loader supplies the resolved absolute path even when its
        // diagnostics use a path relative to the program entry.
        thread_local std::string metadata;
        constexpr uint64_t metadata_limit = 64ull * 1024 * 1024;
        const auto asset_path = fs::path(path).replace_extension(".comptime");
        const auto asset = read_binary_file(asset_path, metadata_limit);
        if (!asset.empty()) {
            metadata = read_binary_file(path, metadata_limit);
            std::string_view header(metadata);
            if (header.ends_with('\n')) header.remove_suffix(1);
            if (header.ends_with('\r')) header.remove_suffix(1);
            const auto prefix = build::blake3_hex(header) + "\n";
            if (asset.starts_with(prefix)) metadata = asset.substr(prefix.size());
            return metadata.c_str();
        }
    }
    if (!project) return "";
    const auto& overlay = project->overlay;
    if (project->analysis_sources)
        return project->analysis_sources->read(key, overlay);
    const auto found = overlay.find(key);
    return found == overlay.end() ? "" : found->second.c_str();
}

extern "C" int64_t keel_host_analysis_empty_overlay(int64_t handle, int64_t source) {
    const auto& project = host_project(handle);
    const auto path = fs::path(project.loaded_paths.at(static_cast<size_t>(source))).make_preferred().string();
    const auto& overlays = project.analysis_sources->overlays;
    const auto file = overlays.find(path);
    return file != overlays.end() && file->second.empty();
}

#if defined(_MSC_VER)
extern "C" const char* keel_stage1_check_analysis(const char*, int64_t, const char*, const char*, const char*);
extern "C" const char* keel_missing_stage1_check_analysis(const char*, int64_t, const char*, const char*, const char*) {
    return nullptr;
}
#pragma comment(linker, "/alternatename:keel_stage1_check_analysis=keel_missing_stage1_check_analysis")
#else
extern "C" __attribute__((weak))
const char* keel_stage1_check_analysis(const char*, int64_t, const char*, const char*, const char*) {
    return nullptr;
}
#endif

namespace {

const std::string& worker_string(const sema::Json& value, std::string_view field) {
    if (const auto* text = std::get_if<std::string>(&value.value);
        text && text->find('\0') == std::string::npos) return *text;
    throw std::runtime_error(std::string(field) + " must be a string without NUL bytes");
}

std::string worker_option(const sema::Json& request, std::string_view field) {
    const auto& value = request.at(field);
    return value.source.empty() ? std::string{} : worker_string(value, field);
}

fs::path worker_path(std::string_view value, std::string_view field) {
    const fs::path path(value);
    if (!path.is_absolute()) throw std::runtime_error(std::string(field) + " must be an absolute path");
    return path;
}

fs::path worker_project_root(const fs::path& entry, const std::string& requested) {
    if (!requested.empty()) {
        const auto root = fs::weakly_canonical(worker_path(requested, "project_root"));
        if (!fs::is_directory(root)) throw std::runtime_error("project_root must be a directory");
        return root;
    }
    for (auto root = entry.parent_path();; root = root.parent_path()) {
        if (fs::is_regular_file(root / "keel.mod")) return root;
        if (root == root.parent_path()) return {};
    }
}

class AnalysisWorker {
public:
    std::string check(const sema::Json& request) {
        const auto started = std::chrono::steady_clock::now();
        const auto entry = fs::weakly_canonical(worker_path(worker_option(request, "entry"), "entry"));
        if (fs::is_directory(entry)) throw std::runtime_error("entry must be a source file");
        const auto root = worker_project_root(entry, worker_option(request, "project_root"));
        const auto target = worker_option(request, "target");
        const auto filter = worker_option(request, "filter");
        const auto output = worker_option(request, "output");
        if (!request.at("output").source.empty()) (void)worker_path(output, "output");

        ModuleLoader::Overlay overlays;
        const auto& overlay_value = request.at("overlays");
        if (!overlay_value.source.empty()) {
            const auto* files = std::get_if<sema::Json::Object>(&overlay_value.value);
            if (!files) throw std::runtime_error("overlays must be an object");
            for (const auto& [path, text] : *files) {
                if (path.find('\0') != std::string::npos) throw std::runtime_error("overlay path contains a NUL byte");
                const auto key = fs::weakly_canonical(worker_path(path, "overlay path")).make_preferred().string();
                if (!overlays.emplace(key, worker_string(text, "overlay text")).second)
                    throw std::runtime_error("overlays contain multiple paths for " + key);
            }
        }
        std::vector<std::string> changed;
        const auto& changed_value = request.at("changed");
        if (!changed_value.source.empty()) {
            const auto* files = std::get_if<sema::Json::Array>(&changed_value.value);
            if (!files) throw std::runtime_error("changed must be an array");
            for (const auto& file : *files) {
                const auto path = worker_path(worker_string(file, "changed path"), "changed path");
                changed.push_back(fs::weakly_canonical(path).make_preferred().string());
            }
        }

        if (!root.empty() && std::ranges::find(changed, (root / "keel.mod").string()) != changed.end())
            project_.reset();
        refresh_project(entry, root);
        sources_.overlays = std::move(overlays);
        for (const auto& path : changed) sources_.disk.erase(path);
        // Imports and all semantic state are rebuilt, so edits to a dependency
        // are visible to callers even when its package interface is unchanged.
        auto prior_paths = std::move(project_->loaded_paths);
        project_->loaded_paths.clear();
        const auto input = entry.generic_string();
        const auto handle = static_cast<int64_t>(reinterpret_cast<uintptr_t>(project_.get()));
        std::string document;
        const auto diagnostics = compile(input, handle, target, filter, output, document);
        sources_.overlays.clear();
        if (!diagnostics.empty()) {
            project_->loaded_paths = std::move(prior_paths);
            const auto report = sema::JsonReader(diagnostics).read();
            const auto& items = report.at("diagnostics");
            std::string error = "analysis failed";
            for (const auto& item : items.items()) {
                if (item.at("severity").text() == "error") {
                    error = item.at("message").text(error);
                    break;
                }
            }
            return failure(error, items.source);
        }
        if (document.empty()) return failure("Stage-1 produced no analysis");
        if (!prior_paths.empty() && project_->loaded_paths != prior_paths) {
            std::unordered_set<std::string> loaded;
            for (const auto& path : project_->loaded_paths) loaded.insert(fs::path(path).make_preferred().string());
            std::erase_if(sources_.disk, [&](const auto& file) { return !loaded.contains(file.first); });
            project_.reset();
        }

        if (!output.empty() && !write_atomic(output, document))
            return failure("failed to write analysis export to " + output);
        const auto elapsed = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - started);
        if (document.ends_with('\n')) document.pop_back();
        const auto payload = output.empty() ? "\"analysis\":" + document
                                            : "\"output\":" + doc_detail::json_quote(output);
        return "\"ok\":true," + payload + ",\"elapsed_ms\":" + std::to_string(elapsed.count());
    }

    static std::string failure(std::string_view error, std::string_view diagnostics = "[]") {
        return "\"ok\":false,\"error\":" + doc_detail::json_quote(error) +
               ",\"diagnostics\":" + std::string(diagnostics.empty() ? "[]" : diagnostics);
    }

private:
    void refresh_project(const fs::path& entry, const fs::path& root) {
        const auto stamp = root.empty() ? std::nullopt : analysis_file_stamp(root / "keel.mod");
        if (entry != entry_ || root != root_ || stamp != manifest_) {
            sources_.disk.clear();
            project_.reset();
        }
        // Dependency mounts are snapshots of a separate tree, including its
        // lockfile and package manifests. Resolve them again to detect edits
        // and new/deleted files even when the client only watches this root.
        if (project_ && project_->native.dependency_manifests.empty()) return;
        auto project = std::make_unique<HostProject>();
        project->root = root.generic_string();
        if (stamp) project->overlay = load_project_overlay(root, project->native.manifest, &project->native);
        project->x_dependency = project->native.manifest.has_dependency_alias("x");
        project->analysis_sources = &sources_;
        project_ = std::move(project);
        entry_ = entry;
        root_ = root;
        manifest_ = stamp;
    }

    static std::string compile(const std::string& entry, int64_t project, const std::string& target,
                               const std::string& filter, const std::string& output, std::string& document) {
        // Stage-1 strings and buffers can use a request-scoped runtime arena.
        const std::unique_ptr<keel_chunk_mgr_t, decltype(&keel_chunk_mgr_dispose)> arena(
            keel_chunk_mgr_create(std::numeric_limits<int64_t>::max()), keel_chunk_mgr_dispose);
        if (!arena) throw std::bad_alloc();
        struct Scope {
            Scope(keel_chunk_mgr_t* arena, std::string& buffer) {
                keel_mem_push(arena);
                analysis_worker_document = &buffer;
            }
            ~Scope() {
                analysis_worker_document = nullptr;
                keel_mem_pop();
            }
        } scope(arena.get(), document);
        const auto* diagnostics = keel_stage1_check_analysis(entry.c_str(), project, target.c_str(),
            filter.c_str(), output.empty() ? entry.c_str() : output.c_str());
        if (!diagnostics) throw std::runtime_error("analysis worker requires the Stage-1 compiler");
        return diagnostics;
    }

    AnalysisWorkerSources sources_;
    std::unique_ptr<HostProject> project_;
    fs::path entry_;
    fs::path root_;
    std::optional<AnalysisFileStamp> manifest_;
};

}  // namespace

extern "C" int64_t keel_host_run_analysis_worker() {
    AnalysisWorker worker;
    for (std::string line; std::getline(std::cin, line);) {
        std::string_view id = "null";
        std::string response;
        bool shutdown = false;
        try {
            const auto request = sema::JsonReader(line).read();
            if (!std::holds_alternative<sema::Json::Object>(request.value))
                throw std::runtime_error("request must be a JSON object");
            if (!request.at("id").source.empty()) id = request.at("id").source;
            const auto command = worker_option(request, "cmd");
            if (command == "shutdown") {
                response = "\"ok\":true";
                shutdown = true;
            } else {
                if (!command.empty()) throw std::runtime_error("unknown command " + command);
                if (request.at("id").source.empty()) throw std::runtime_error("request requires an id");
                response = worker.check(request);
            }
        } catch (const std::exception& error) {
            response = AnalysisWorker::failure(error.what());
        }
        std::cout << "{\"id\":" << id << ',' << response << '}' << std::endl;
        if (shutdown) break;
    }
    return 0;
}

#if KEEL_HAS_DEV_TOOLS
#if defined(_MSC_VER)
extern "C" int64_t keel_missing_dev_view_lowerer(const char*, int64_t, const char*) { return 1; }
extern "C" int64_t keel_stage1_lower_dev_views(const char*, int64_t, const char*);
#pragma comment(linker, "/alternatename:keel_stage1_lower_dev_views=keel_missing_dev_view_lowerer")
#else
extern "C" __attribute__((weak)) int64_t
keel_stage1_lower_dev_views(const char*, int64_t, const char*) { return 1; }
#endif
#endif

namespace {

#if KEEL_HAS_DEV_TOOLS
volatile std::sig_atomic_t dev_stop_requested = 0;

void request_dev_stop(int) { dev_stop_requested = 1; }

HostProject dev_project_snapshot(const HostProject& project) {
    HostProject snapshot;
    snapshot.inputs = project.inputs;
    snapshot.root = project.root;
    snapshot.cwd = project.cwd;
    snapshot.output = project.output;
    snapshot.overlay = project.overlay;
    snapshot.loaded_paths = project.loaded_paths;
    snapshot.native_link_args = project.native_link_args;
    snapshot.library_output = project.library_output;
    snapshot.wasm_split = project.wasm_split;
    snapshot.x_dependency = project.x_dependency;
    return snapshot;
}

std::vector<dev::DevViewInput> lower_dev_views(HostProject& project, const dev::DevCompileTarget& target,
                                             const fs::path& output) {
    std::map<uint64_t, dev::DevViewInput> views;
    const auto handle = static_cast<int64_t>(reinterpret_cast<uintptr_t>(&project));
    for (const auto& entry : project.inputs) {
        if (keel_stage1_lower_dev_views(entry.source.c_str(), handle, output.string().c_str()) != 0)
            throw std::runtime_error("could not lower ViewHIR for " + entry.source);
        std::ifstream file(output, std::ios::binary);
        if (!file) throw std::runtime_error("cannot read generated ViewHIR");
        for (std::string line; std::getline(file, line);) {
            const auto document = sema::JsonReader(line).read();
            if (document.at("schema").text() == "keel.ui_state_schemas.v1") continue;
            auto unit = view_backend::parse_view_hir_json(line);
            const auto id = unit.view_id;
            views.try_emplace(id, dev::DevViewInput{std::move(unit), target});
        }
        if (file.bad()) throw std::runtime_error("cannot read generated ViewHIR");
    }
    std::vector<dev::DevViewInput> result;
    for (auto& [id, input] : views) result.push_back(std::move(input));
    return result;
}

int run_dev_preview(const fs::path& root, uint16_t port, bool agent_stream, bool once) {
    if (!fs::is_directory(root)) throw std::invalid_argument("dev workspace must be a directory");
    dev_stop_requested = 0;
    struct SignalHandlers {
        using Handler = void (*)(int);
        Handler interrupt = std::signal(SIGINT, request_dev_stop);
        Handler terminate = std::signal(SIGTERM, request_dev_stop);
        ~SignalHandlers() {
            if (interrupt != SIG_ERR) std::signal(SIGINT, interrupt);
            if (terminate != SIG_ERR) std::signal(SIGTERM, terminate);
        }
    } signals;
    const auto workspace = fs::canonical(root);
    dev::DevCompileTarget target{workspace.filename().empty() ? "workspace" : workspace.filename().string(), "main"};
    dev::WorkspaceWatcher watcher(workspace, {{".", target}});
    const auto& edits = watcher.scan();
    const bool has_artifacts = std::ranges::any_of(edits, [](const auto& edit) {
        return edit.kind == dev::WorkspaceEditKind::ViewHir;
    });
    HostProject project;
    if (fs::is_regular_file(workspace / "keel.mod")) {
        const auto handle = keel_host_resolve_project(workspace.string().c_str(), "check", "", 0, 0, 0, "");
        if (!handle) throw std::runtime_error(keel_host_project_error());
        std::unique_ptr<HostProject> resolved(&host_project(handle));
        project = std::move(*resolved);
    } else {
        for (const auto& edit : edits) {
            if (edit.path.extension() == ".keel") project.inputs.push_back({(workspace / edit.path).generic_string()});
        }
    }
    const ScratchDirectory scratch(fs::temp_directory_path(), "keel-dev-");
    const auto view_hir = scratch.path / "views.jsonl";
    const auto initial_views = has_artifacts ? std::vector<dev::DevViewInput>{}
                                            : lower_dev_views(project, target, view_hir);

    using dev::JsonValue;
    dev::AgentStreamSink stream(1);
    dev::DevIsolationController isolation(0, stream);
    dev::DevPatchOptions options;
    if (agent_stream) options.isolation = &isolation;
    options.lower_views = [&](const dev::WorkspaceEdit& edit) {
        auto snapshot = dev_project_snapshot(project);
        if (edit.contents) snapshot.overlay.insert_or_assign(fs::weakly_canonical(workspace / edit.path).string(),
                                                             *edit.contents);
        return lower_dev_views(snapshot, edit.target, view_hir);
    };

    dev::DevPatchEngine engine(std::move(watcher), std::move(options));
    engine.initialize(initial_views);
    if (dev_stop_requested) return 0;
    dev::DevPreviewServer preview(engine, {.resume_module =
        fs::path(keel_backend_source_root()) / "std/wasm/loader/keel-ui-resume.mjs"});
    const auto bound = preview.start(port);
    if (agent_stream) {
        (void)stream.emit("dev_ready", JsonValue::object({{"port", JsonValue::integer(bound)},
            {"generation", JsonValue::integer(engine.generation())}}));
    } else {
        std::cout << "Keel preview at http://127.0.0.1:" << bound << std::endl;
    }
    std::string last_notice;
    const auto notice = [&](std::string_view event, std::string message) {
        if (message == last_notice) return;
        last_notice = std::move(message);
        if (agent_stream) (void)stream.emit(event, JsonValue::object({{"message", JsonValue::string(last_notice)}}));
        else std::cerr << last_notice << '\n';
    };
    while (!once && !dev_stop_requested) {
        try {
            const auto refresh = engine.refresh();
            if (refresh.path == dev::DevRefreshPath::PathA_LogicHotSwap)
                notice("dev_refresh_pending", "Logic edit requires publishing a new dev host");
            else if (refresh.path == dev::DevRefreshPath::PathB_StateMigration)
                notice("dev_refresh_pending", "State layout edit requires host migration");
            else last_notice.clear();
        } catch (const std::runtime_error& error) {
            notice("dev_refresh_error", error.what());
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(40));
    }
    preview.stop();
    return 0;
}
#endif

int run_dev_cli(int argc, char** argv) {
    constexpr std::string_view usage = "usage: keelc dev <dir> [--port <p>] [--agent-stream] [--once]\n";
    fs::path directory;
    std::optional<uint16_t> port;
    bool agent_stream = false, once = false;
    for (int i = 2; i < argc; ++i) {
        const std::string_view arg = argv[i];
        if (arg == "--help" || arg == "-h") {
            std::cout << usage;
            return 0;
        }
        if (arg == "--agent-stream") agent_stream = true;
        else if (arg == "--once") once = true;
        else if (!port && (arg.starts_with("--port=") || (arg == "--port" && i + 1 < argc))) {
            const auto number = build::parse_cli_uint(arg == "--port" ? argv[++i] : arg.substr(7));
            if (!number || *number > UINT16_MAX) {
                std::cerr << "invalid --port (expected 0 to 65535)\n";
                return 2;
            }
            port = static_cast<uint16_t>(*number);
        } else if (directory.empty() && !arg.empty() && !arg.starts_with('-')) directory = arg;
        else {
            std::cerr << usage;
            return 2;
        }
    }
    if (directory.empty()) {
        std::cerr << usage;
        return 2;
    }
#if KEEL_HAS_DEV_TOOLS
    try {
        return run_dev_preview(directory, port.value_or(0), agent_stream, once);
    } catch (const std::invalid_argument& error) {
        std::cerr << "error: " << error.what() << '\n';
        return 2;
    } catch (const std::exception& error) {
        std::cerr << "error: " << error.what() << '\n';
        return 1;
    }
#else
    (void)agent_stream;
    (void)once;
    std::cerr << "dev requires a compiler built with KEEL_ENABLE_VIEW_BACKEND=ON\n";
    return 2;
#endif
}

}  // namespace

}  // namespace keel::driver
