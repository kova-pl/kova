#include <cstdint>

#include "keel/driver/driver.hpp"
#include "keel/codegen/kir_backend.h"
#include "keel/driver/ai_context.hpp"
#include "keel/codegen/debug_decode.hpp"
#include "keel/codegen/llvm_backend.hpp"
#include "check_tool.hpp"
#include "c_bindgen.hpp"
#include "doc_tool.hpp"
#include "fmt_tool.hpp"
#include "lint_tool.hpp"
#include "lsp.hpp"
#include "native_build.hpp"
#include "tool_dispatch.hpp"

#include "host_codegen.hpp"
#include "keel/build/tidy.hpp"
#include "keel/build/build_timings.hpp"
#include "keel/common/sha256.hpp"
#include "keel/common/target.hpp"
#include "keel/build/fetch.hpp"
#include "keel/build/global_cache.hpp"
#include "keel/build/cache_storage.hpp"
#include "keel/build/virtual_workspace.hpp"
#include "keel/build/manifest.hpp"
#include "keel/build/options.hpp"
#include "keel/build/registry.hpp"
#include "keel/build/step_dag.hpp"
#include "keel/build/wasm_chunks.hpp"
#include "keel/build/wasm_size.hpp"
#include "keel/build/wasm_split.hpp"
#include "keel/driver/project_import_context.hpp"
#include "keel/driver/stage1_bridge.hpp"

#include "keel/common/json.hpp"
#include "keel/runtime/rt_mem.h"
#include "keel/runtime/rt_perf_counters.h"
#include "keel/runtime/rt_test.h"
#include "keel/runtime/rt_types.h"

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
using namespace host_detail;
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

bool has_cli_option(int argc, char** argv, std::string_view option) {
    for (int i = 2; i < argc; ++i) {
        if (std::string_view(argv[i]) == "--") break;
        if (std::string_view(argv[i]) == option) return true;
    }
    return false;
}

bool check_uses_host_tool(int argc, char** argv) {
    bool after_separator = false;
    int positionals = 0;
    for (int i = 2; i < argc; ++i) {
        const std::string_view argument = argv[i] ? argv[i] : "";
        if (!after_separator) {
            if (argument == "--") {
                after_separator = true;
                continue;
            }
            if (argument == "-o" || argument == "--format" || argument == "--io-profile" ||
                argument == "--global-cache-dir") {
                ++i;
                continue;
            }
            if (argument == "--all-targets" || argument == "--watch" ||
                argument == "--watch-once" || argument.starts_with("--watch-cycles="))
                return true;
            if (argument.starts_with('-')) continue;
        }
        if (argument.empty()) continue;
        if (++positionals > 1 || argument == "..." || argument.ends_with("/...")) return true;
        std::error_code error;
        if (std::filesystem::is_directory(argument, error) &&
            !std::filesystem::is_regular_file(std::filesystem::path(argument) / "keel.mod", error))
            return true;
    }
    return false;
}

std::string dispatch_executable_path(int argc, char** argv) {
    const char* invoked = argc > 0 ? argv[0] : nullptr;
    const auto actual = current_executable_path(invoked);
    if (actual.empty()) return {};
    return actual;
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
        << "  keelc cache   [info|gc|verify|clean|seal|push|pull] [--global-cache-dir <dir>] [--format=json]\n"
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
        << "  keelc fmt   <file.keel> [--check] [--stdin] [--diff]\n"
        << "  keelc <tool> [args...]  (runs keel-<tool> beside keelc, in KEEL_TOOL_PATH, or in PATH)\n"
        << "Use keelc wasm pack-base --target=wasm32-unknown-unknown --out <dir> [--base-url=<url>] [--include=all|core,...].\n"
        << "Layered WASM options: --wasm-static-manifest=<path>, --wasm-base-url=<url>, --wasm-debug.\n"
        << "Optimization: -O0 (default), -O2, -O3, -Os, -Oz, or --opt=0/2/3/s/z.\n"
        << "Coroutines: --coro-mode=auto|stackful|stackless (default auto: stackful at -O0,\n"
        << "            stackless at -O2/-O3/--release; KEEL_CORO_MODE is the env fallback).\n"
        << "  --linkage=auto|dynamic|static selects native linkage. --linker=lld|mold selects the Linux static linker.\n"
        << "  --release selects -O3 unless an explicit level is supplied.\n";
}

namespace fs = std::filesystem;

int run_wasm_cli(int argc, char** argv);

bool validate_obs_anchors(std::string_view mode) {
    if (mode == "explicit") return true;
    if (mode == "service-boundaries") {
        std::cerr << "--obs-anchors=service-boundaries is unsupported until Tier 2 probes are emitted\n";
    } else {
        std::cerr << "invalid --obs-anchors (expected explicit)\n";
    }
    return false;
}
int run_bench(const Options& opts, const std::string& compiler);
int run_profile(const Options& opts, const std::string& compiler);
int run_test_json(int argc, char** argv);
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

std::string_view selected_coro_mode_name() {
    if (!g_coro_mode_flag.empty()) {
        if (const auto mode = canonical_coro_mode(g_coro_mode_flag)) return *mode;
    }
    if (const char* env = std::getenv("KEEL_CORO_MODE")) {
        if (const auto mode = canonical_coro_mode(env)) return *mode;
    }
    return "auto";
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

SourceOverlay dependency_overlay(const fs::path& project,
                                          const std::vector<build::DependencySource>& dependencies,
                                          NativeProject* native) {
    SourceOverlay overlay;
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
        if (native) {
            native->dependency_manifests.try_emplace(dep.root, dep.manifest);
            native->dependency_lock_digests.try_emplace(dep.root, dep.lock_digest);
        }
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

SourceOverlay load_project_overlay(const fs::path& root, build::Manifest& manifest,
                                           NativeProject* native = nullptr) {
    std::vector<build::DependencySource> dependencies;
    std::string error;
    if (!build::load_dependency_sources(root, manifest, dependencies, error)) throw std::runtime_error(error);
    return dependency_overlay(root, dependencies, native);
}

std::string format_generated_source(const std::string& path, std::string source,
                                    [[maybe_unused]] bool fix_return_arrows = false) {
    if (!has_stage1_formatter()) return source;
    auto candidate = source;
    if (fix_return_arrows) {
        // The init templates still use the seed's return-type syntax.
        const auto canonical = detail::canonical_string(path);
        if (const auto snapshot = analyze_with_stage1(canonical, nullptr, false)) {
            std::set<std::size_t, std::greater<>> offsets;
            for (const auto& diagnostic : snapshot->diagnostics) {
                if (diagnostic.code == "E0701" && diagnostic.offset >= 0 &&
                    static_cast<std::size_t>(diagnostic.offset) <= source.size() &&
                    detail::resolve_reported_path(canonical, diagnostic.file) == canonical) {
                    offsets.insert(static_cast<std::size_t>(diagnostic.offset));
                }
            }
            for (const auto offset : offsets) candidate.insert(offset, "-> ");
        }
    }
    auto formatted = format_with_stage1(path, candidate);
    return formatted.ok ? std::move(formatted.output) : std::move(source);
}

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
        const auto source_path = (staging / source).string();
        write_interop_output(source_path, format_generated_source(source_path, contents.str(), true));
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
        const auto local_cache = build::resolve_cache_zones(root).local_cache;
        fs::create_directories(local_cache);
        write_interop_output((local_cache / "build_cfg.keel").string(), format_generated_source(
            "build_cfg.keel", build_options.emit_build_cfg_keel()));
        write_interop_output((local_cache / "graph.key").string(), evaluation.graph_key.to_hex() + "\n");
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
            write_interop_output((root / "build.keel").string(), format_generated_source(
                "build.keel", build::eject_build_keel(native.manifest, layout)));
            return {};
        }
        entry.input.source = layout.entry_bin.empty() ? layout.entry_lib : layout.entry_bin;
    }
    if (entry.input.source.empty()) throw std::runtime_error("project has no entry source");
    return entry;
}

std::optional<int> execute_local_tool(const Options& opts) {
    if (opts.command == Options::Command::Lsp) {
#if defined(_WIN32)
        const auto input_mode = _setmode(_fileno(stdin), _O_BINARY);
        const auto output_mode = _setmode(_fileno(stdout), _O_BINARY);
#endif
        const auto result = LanguageServer(std::cin, std::cout).run();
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
    if (opts.command == Options::Command::Init) {
        try {
            init_project(opts);
            return 0;
        } catch (const std::exception& error) {
            std::cerr << "error: " << error.what() << '\n';
            return 1;
        }
    }
    return std::nullopt;
}

}  // namespace

bool check_uses_host_tool_cli(int argc, char** argv) {
    return check_uses_host_tool(argc, argv);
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
    if (sub == "profile") return profile_cli(std::move(opts), argc, argv);
    if (sub == "cache") return build::run_cache_cli(argc, argv);
    if (sub == "fmt") return run_fmt_cli(argc, argv);
    if (sub == "doc") return run_doc_cli(argc, argv);
    if (sub == "inspect" && argc >= 3 &&
        std::string_view(argv[2] ? argv[2] : "") == "ai-context") {
        return run_inspect_ai_context_cli(argc, argv);
    }
    if (sub == "lint") return run_lint_cli(argc, argv);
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
    if (sub == "check") return run_check_cli(argc, argv,
        has_stage1_analyzer() ? dispatch_executable_path(argc, argv) : std::string{});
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

    int start_i = 2;
    if (argc >= 3 && std::string_view(argv[2]).size() > 0 && argv[2][0] != '-') {
        opts.input_path = argv[2];
        start_i = 3;
    }
    for (int i = start_i; i < argc; ++i) {
        const std::string_view arg = argv[i];
        if (arg == "--io-profile" || arg.starts_with("--io-profile=")) {
            const auto value = arg.starts_with("--io-profile=") ? arg.substr(13)
                : i + 1 < argc ? std::string_view(argv[++i]) : std::string_view{};
            const auto profile = build::parse_io_profile(value);
            if (!profile) {
                std::cerr << "error: invalid --io-profile\n";
                return 2;
            }
            build::set_cli_io_profile(*profile);
        } else if (arg == "--syntax-only") {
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
        } else if (arg.starts_with("--linkage=")) {
            const auto linkage = build::parse_linkage_mode(arg.substr(10));
            if (!linkage) {
                std::cerr << "invalid --linkage (expected auto|dynamic|static)\n";
                return 2;
            }
            opts.linkage = *linkage;
        } else if (arg.starts_with("--linker=")) {
            const auto linker = build::parse_native_linker(arg.substr(9));
            if (!linker) {
                std::cerr << "invalid --linker (expected lld|mold)\n";
                return 2;
            }
            opts.native_linker = *linker;
        } else if (arg == "--release") {
            opts.release_opt = true;
        } else if (arg.starts_with("--coro-mode=")) {
            const std::string_view value = arg.substr(12);
            if (!canonical_coro_mode(value)) {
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
    if (const auto status = execute_local_tool(opts)) return *status;
    if (opts.command == Options::Command::Inspect) {
        const auto snapshot = raw_stage1_snapshot(opts.input_path, nullptr, true);
        if (snapshot.empty()) {
            std::cerr << "error: " << stage1_analysis_error() << '\n';
            return 1;
        }
        std::cout << snapshot << '\n';
        const auto parsed = parse_stage1_snapshot(snapshot);
        return !parsed || detail::snapshot_has_errors(*parsed) ? 1 : 0;
    }
    std::cerr << "error: compiler commands require the Stage-1 frontend\n";
    return 2;
}

namespace {

fs::path wasm_core_source() {
    return fs::path(keel_backend_source_root()) / "std/internal/rt/rt.keel";
}

}  // namespace

namespace host_detail {

ScratchDirectory::ScratchDirectory(const fs::path& parent, std::string_view prefix) {
    path = build::create_cache_scratch_directory(parent, prefix);
}

ScratchDirectory::~ScratchDirectory() {
    std::error_code ec;
    fs::remove_all(path, ec);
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

bool wasm_gc_method(std::string_view name) {
    return name.starts_with("LocalGcMgr__") || name.starts_with("$method.LocalGcMgr.");
}

fs::path wasm_project_root(std::string_view input, const ProjectImportContext& project) {
    return fs::weakly_canonical(project.root.empty() ? fs::absolute(input).parent_path() : fs::path(project.root));
}

std::string trace_source_path(const fs::path& path, const fs::path& root) {
    const auto relative = fs::weakly_canonical(path).lexically_relative(root).generic_string();
    return build::wasm_split_detail::project_source(relative) ? relative : std::string{};
}

}  // namespace host_detail

namespace {

std::optional<WasmSplitBuild> prepare_wasm_split(const fs::path& path, const fs::path& root,
                                                  bool apply, bool dry_run, SourceOverlay& overlay,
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

}  // namespace

namespace host_detail {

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
        package.gzip_bytes = wasm_gzip_size(bytes);
    }
    const auto loader = wasm_gzip_size(read_wasm_input(destination / "keel-loader.mjs"));
    const auto host = wasm_gzip_size(read_wasm_input(destination / "keel-wasm-host.mjs"));
    if (loader && host) symbols.layered_loader_gzip_bytes = *loader + *host;
}

std::string wasm_stage1_compiler() {
    if (has_stage1_analyzer()) return current_executable_path(nullptr);
    auto path = fs::path(backend_executable_directory()) / "keelc";
#if defined(_WIN32)
    path += ".exe";
#endif
    return path.string();
}

}  // namespace host_detail

namespace {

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
    if (wasm_gzip_size("")) {
        options.measure_gzip = [](std::span<const uint8_t> bytes) {
            return wasm_gzip_size({reinterpret_cast<const char*>(bytes.data()), bytes.size()}).value();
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
        const ScratchDirectory scratch(build::current_cache_zones().scratch, "keel-wasm-base-");
        emit_wasm_chunks(plan, output, output, [&](const auto& chunk, auto& bytes, auto& error) {
            return link_wasm_base_chunk(base, plan, chunk, scratch, bytes, error);
        }, false, &manifest);
        return 0;
    } catch (const std::exception& error) {
        std::cerr << "error: " << error.what() << '\n';
        return 1;
    }
}

}  // namespace

namespace host_detail {

std::string observation_snapshot(const std::string& input, const SourceOverlay* overlay) {
    auto snapshot = raw_stage1_snapshot(input, overlay);
    if (!snapshot.empty()) return snapshot;
    throw std::runtime_error(std::string(stage1_analysis_error()));
}

std::string build_opt_name(int level) {
    if (level == build::opt_size) return "-Os";
    if (level == build::opt_min_size) return "-Oz";
    return "-O" + std::to_string(level);
}

}  // namespace host_detail

namespace {

struct AnalysisWorkerSources;

struct HostProject {
    std::vector<ProjectInput> inputs;
    std::string root;
    std::string cwd;
    std::string output;
    SourceOverlay overlay;
    NativeProject native;
    std::vector<std::string> loaded_paths;
    build::WorkspaceDirectoryIndex source_directories;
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
    std::string imports;
    std::string surface_digest;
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
    std::vector<std::string> shadowed_builtins;
    std::string kir_digest;
    std::string kir;
    bool patchable = true;
};

struct FrontendKirSegment {
    bool function = false;
    std::string name;
    std::vector<std::string_view> lines;
};

struct ParsedFrontendKir {
    std::vector<FrontendKirSegment> segments;
    std::unordered_map<std::string, size_t> blocks;
};

struct FrontendPatch {
    std::string file;
    std::string absolute;
    std::string digest;
    const FrontendCachePackage* package;
};

struct FrontendCacheSession {
    HostProject* project = nullptr;
    std::filesystem::path root;
    std::filesystem::path local_root;
    std::unique_ptr<build::VirtualWorkspaceTree> hashes;
    std::string options_key;
    std::string compiler_fingerprint;
    std::string all_key;
    std::vector<std::pair<std::string, std::string>> files;
    std::vector<std::filesystem::path> absolute_files;
    std::unordered_map<std::string, std::string> source_ids;
    std::unordered_map<std::string, std::string> source_paths;
    std::unordered_map<std::string, std::string> fingerprinted_sources;
    FrontendCacheEntry base;
    bool base_valid = false;
    bool cacheable = true;
    std::vector<FrontendCachePackage> pending_packages;
    std::unordered_map<std::string, std::string> imports_by_source;
    std::unordered_map<std::string, std::string> surfaces_by_source;
    std::unordered_map<std::string, std::string> source_by_display;
    int mode = 0;  // 0 = miss, 1 = whole KIR available, 2 = package patch
    std::vector<FrontendPatch> patches;
    size_t next_patch = 0;
    bool patch_used_shadowed_builtin = false;
    uint64_t whole_hits = 0;
    uint64_t patch_hits = 0;
    uint64_t package_hits = 0;
    uint64_t package_misses = 0;
    uint64_t invalidations = 0;
};

thread_local std::unique_ptr<FrontendCacheSession> frontend_session;

}  // namespace

namespace host_detail {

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

}  // namespace host_detail

namespace {

std::optional<std::string> hash_file_contents(const std::filesystem::path& path,
                                              std::string& error) {
    build::WorkspaceHashIndex index({});
    return index.hash_file(path, error);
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

using BenchCounter = std::variant<uint64_t, int64_t>;
using BenchCounters = std::map<std::string, BenchCounter, std::less<>>;

BenchCounters read_bench_counters(const common::Json& json) {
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
        ScratchDirectory scratch(build::current_cache_zones().scratch, "keel-test-json-");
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
                if (!std::holds_alternative<common::Json::Object>(common::JsonReader(line).read().value))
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
    const auto baseline = common::JsonReader(text).read();
    const auto& metadata = baseline.at("data");
    const bool envelope = std::holds_alternative<common::Json::Object>(metadata.value);
    const auto& limits = envelope ? metadata.at("logical_counters") : baseline.at("logical_counters");
    const auto* fields = std::get_if<common::Json::Object>(&limits.value);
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
    if (selected_coro_mode_name() == "stackful") result.coro_mode = "stackful";
    if (selected_coro_mode_name() == "stackless") result.coro_mode = "stackless";
    auto start = Clock::now();
    try {
        const auto fixture = fs::absolute(opts.input_path);
        if (!fs::is_regular_file(fixture)) throw std::runtime_error("benchmark fixture must be a source file");
        std::string hash_error;
        const auto fingerprint = hash_file_contents(fixture, hash_error);
        if (!fingerprint) throw std::runtime_error(hash_error);
        result.fixture_digest = *fingerprint;
        ScratchDirectory scratch(build::current_cache_zones().scratch, "keel-bench-");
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
                const auto json = common::JsonReader(snapshot).read();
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

}  // namespace

namespace host_detail {

bool write_atomic(const std::filesystem::path& path, std::string_view bytes) {
    try {
        build::publish_cache_file(path, bytes, false);
        return true;
    } catch (const std::exception&) {
        return false;
    }
}

}  // namespace host_detail

namespace {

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
    out += "],\"patchable\":";
    out += entry.patchable ? "1" : "0";
    out += ",\"shadowed_builtins\":[";
    first = true;
    for (const auto& name : entry.shadowed_builtins) {
        if (!first) out.push_back(',');
        first = false;
        render_json_string(out, name);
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
        out += "],\"imports\":";
        render_json_string(out, package.imports);
        out += ",\"surface\":";
        render_json_string(out, package.surface_digest);
        out += ",\"bmeta\":";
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

std::vector<std::string> json_strings(const common::Json& value) {
    std::vector<std::string> out;
    for (const auto& item : value.items()) out.push_back(item.text());
    return out;
}

bool parse_frontend_manifest(std::string_view bytes, FrontendCacheEntry& entry, std::string& error) {
    try {
        const auto root = common::JsonReader(bytes).read();
        if (root.at("format").text() != "keel.frontend.v1") {
            error = "unsupported frontend cache manifest";
            return false;
        }
        entry.key = root.at("key").text();
        entry.kir_digest = root.at("kir").text();
        const auto& shadowed_builtins = root.at("shadowed_builtins");
        entry.patchable = std::holds_alternative<common::Json::Array>(shadowed_builtins.value) &&
            root.at("patchable").number<int64_t>().value_or(0) == 1;
        entry.shadowed_builtins = json_strings(shadowed_builtins);
        entry.loaded = json_strings(root.at("loaded"));
        if (entry.loaded.empty()) return false;
        for (const auto& item : root.at("files").items())
            entry.files.emplace_back(item.at("path").text(), item.at("digest").text());
        for (const auto& item : root.at("packages").items()) {
            FrontendCachePackage package;
            package.name = item.at("name").text();
            package.files = json_strings(item.at("files"));
            package.imports = item.at("imports").text();
            package.surface_digest = item.at("surface").text();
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
    return build::current_cache_zones().hot_exec;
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

std::string read_frontend_cache_file(const fs::path& root, const fs::path& path, uint64_t limit) {
    auto bytes = read_binary_file(path, limit);
    if (bytes.empty()) {
        const auto base = build::find_base_cache_entry(path.lexically_relative(root).generic_string());
        if (base && base->size() <= limit) bytes.assign(*base);
    }
    return bytes;
}

bool load_frontend_entry(const std::filesystem::path& root, const std::string& key,
                         FrontendCacheEntry& entry) {
    std::string error;
    const auto manifest = read_frontend_cache_file(root, frontend_entry_path(root, key), 128ull * 1024 * 1024);
    if (manifest.empty() || !parse_frontend_manifest(manifest, entry, error)) return false;
    if (entry.key != key || entry.kir_digest.size() != 64) return false;
    entry.kir = read_frontend_cache_file(root,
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
            const auto digest = session.hashes->hash_file(source.absolute, error);
            if (!digest) return false;
            session.fingerprinted_sources.emplace(source.absolute.generic_string(), *digest);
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

std::vector<std::string_view> split_lines(std::string_view text) {
    std::vector<std::string_view> lines;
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
        segment.name = lines[i].substr(3, name_end == std::string_view::npos ? name_end : name_end - 3);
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

// KIR renames compiler-generated locals (`$closure.N`, `$tmp.N`). The ids come
// from program-global counters, so a single-package compile numbers them
// differently from a whole-program compile. Any injective renaming is
// semantically identical, but remapping onto the cached ids keeps patched KIR
// byte-identical to a clean build.
template <typename Callback>
void for_each_generated_token(std::string_view text, std::string_view prefix,
                              Callback&& callback) {
    if (!text.contains(prefix)) return;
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

std::vector<std::string> collected_generated_tokens(const std::vector<std::string_view>& lines,
                                                    std::string_view prefix) {
    std::vector<std::string> tokens;
    std::unordered_set<std::string> seen;
    for (const auto& line : lines) {
        for_each_generated_token(line, prefix, [&](size_t begin, size_t end) {
            if (seen.emplace(line.substr(begin, end - begin)).second)
                tokens.emplace_back(line.substr(begin, end - begin));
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
    const std::vector<std::string_view>& base_lines, const std::vector<std::string_view>& new_lines) {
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

// Metadata emits EXT with the same types as FN, but without parameter names.
bool frontend_extern_matches(std::string_view ext, std::string_view definition) {
    size_t depth = 0;
    size_t start = 3;
    int operand = 0;
    std::string signature = "EXT";
    for (size_t i = start; i <= definition.size(); ++i) {
        const char ch = i == definition.size() ? ' ' : definition[i];
        if (ch == '(' || ch == '[') ++depth;
        if (ch == ')' || ch == ']') --depth;
        if (ch != ' ' || depth != 0) continue;
        auto token = definition.substr(start, i - start);
        if (operand++ >= 2) {
            const auto colon = token.find(':');
            if (colon == token.npos) return false;
            token.remove_prefix(colon + 1);
        }
        signature.push_back(' ');
        signature += token;
        start = i + 1;
    }
    return signature == ext;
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
    std::unordered_map<std::string_view, int64_t> base_directives;
    for (const auto& segment : base.segments) {
        if (segment.function) {
            continue;
        }
        for (const auto& line : segment.lines) ++base_directives[line];
    }
    std::unordered_map<std::string_view, int64_t> new_directives;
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
            // only if it agrees with the cached definition's signature.
            if (line.starts_with("EXT ")) {
                const auto space = line.find(' ', 4);
                const auto name = line.substr(
                    4, space == std::string::npos ? std::string::npos : space - 4);
                const auto def = base.blocks.find(std::string(name));
                if (def != base.blocks.end() &&
                    frontend_extern_matches(line, base.segments[def->second].lines.front())) continue;
            }
            error = "patched KIR introduced new directive `" + std::string(line) + "`";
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
    const auto collect_closures = [&](const std::vector<std::string_view>& lines) {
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

    std::unordered_map<std::string, std::string> new_closure_for;
    for (const auto& [fresh, cached] : closure_mapping)
        new_closure_for.emplace(cached, fresh);
    output.reserve(base_kir.size());
    const auto append_segment = [&](const FrontendKirSegment& cached,
                                    const FrontendKirSegment& fresh) {
        const auto temps = temporary_mapping(cached.lines, fresh.lines);
        for (const auto& line : fresh.lines) {
            auto text = replace_closure_tokens(line, closure_mapping);
            if (!temps.empty()) text = replace_generated_tokens(text, "$tmp.", temps);
            output += text;
            output.push_back('\n');
        }
    };
    for (const auto& segment : base.segments) {
        if (segment.function && old_changed_functions.contains(segment.name)) {
            append_segment(segment, changed.segments[changed.blocks.at(segment.name)]);
            continue;
        }
        if (const auto closure = new_closure_for.find(segment.name); closure != new_closure_for.end()) {
            append_segment(segment, changed.segments[changed.blocks.at(closure->second)]);
            continue;
        }
        for (const auto line : segment.lines) {
            output += line;
            output.push_back('\n');
        }
    }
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
    if (const auto found = session.source_by_display.find(std::string(file));
        found != session.source_by_display.end()) return found->second;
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

const FrontendCachePackage* package_for_file(const FrontendCacheEntry& entry,
                                             std::string_view relative) {
    for (const auto& package : entry.packages) {
        if (std::ranges::find(package.files, relative) != package.files.end()) return &package;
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
        read_frontend_cache_file(root, frontend_blob_path(root, "bmeta", digest, ".bmeta"), 64ull * 1024 * 1024);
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

const FrontendCachePackage* frontend_package_at(const FrontendCacheSession& session, const char* path) {
    const auto source = session.source_ids.find(path);
    if (source == session.source_ids.end()) return nullptr;
    return package_for_file(session.base, source->second);
}

void prepare_frontend_patches(FrontendCacheSession& session) {
    if (session.base.files.size() != session.files.size()) return;
    std::vector<FrontendPatch> patches;
    for (size_t i = 0; i < session.files.size(); ++i) {
        const auto& [file, digest] = session.files[i];
        const auto& [old_file, old_digest] = session.base.files[i];
        if (file != old_file) return;
        if (digest == old_digest) continue;
        const auto* package = package_for_file(session.base, file);
        if (!package || !session.base.patchable || package->surface_digest.empty() ||
            package->files.size() != 1) {
            frontend_debug("previous entry cannot patch " + file);
            ++session.invalidations;
            return;
        }
        patches.push_back({file, session.absolute_files[i].generic_string(), digest, package});
    }
    if (patches.empty()) return;
    session.package_misses = patches.size();
    for (const auto& patch : patches)
        frontend_debug("package patch candidate: " + patch.package->name);
    session.patches = std::move(patches);
    session.mode = 2;
    session.base_valid = true;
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
    session->local_root = build::current_cache_zones().local_cache;
    session->hashes = std::make_unique<build::VirtualWorkspaceTree>(build::current_cache_zones());
    std::string index_error;
    (void)session->hashes->index().load(index_error);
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
    auto& io = build::cache_io_stats();
    io.source_files_read += session->hashes->index().full_reads();
    io.stat_count += session->hashes->stat_count();
    (void)session->hashes->index().save(index_error);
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
        std::string previous_key;
        if (!read_frontend_state(*session, previous_key) || previous_key != session->all_key)
            write_frontend_state(*session);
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
        prepare_frontend_patches(*session);
    }
    frontend_session = std::move(session);
    return true;
}

// Builds the KBM2 blob for one package from the exact interface summary
// stage-1 already rendered. Doing the envelope framing and encoding here keeps
// the (expensive) JSON string work out of the self-hosted frontend.
bool store_frontend_package_summary(FrontendCachePackage package, const char* functions_json,
                                    int64_t has_main, std::string_view body) {
    try {
        for (const auto& item : common::JsonReader(functions_json).read().items())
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
        for (const auto& item : common::JsonReader(files_json).read().items()) {
            auto file = canonical_package_file(*frontend_session, item.text());
            if (!file.empty() && seen_files.insert(file).second) {
                const auto surface = frontend_session->surfaces_by_source.find(file);
                if (surface != frontend_session->surfaces_by_source.end())
                    package.surface_digest = surface->second;
                package.files.push_back(std::move(file));
            }
        }
    } catch (const std::exception&) {
        return false;
    }
    if (package.files.size() == 1) {
        const auto imports = frontend_session->imports_by_source.find(package.files.front());
        if (imports != frontend_session->imports_by_source.end()) package.imports = imports->second;
    }
    return store_frontend_package_summary(std::move(package), functions_json, has_main, body);
}

bool store_frontend_session(std::string_view kir, bool patchable, const char* shadowed_builtins) {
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
    entry.patchable = patchable && !kir.contains("\n; @file ");
    try {
        entry.shadowed_builtins = json_strings(common::JsonReader(shadowed_builtins).read());
    } catch (const std::exception&) {
        return false;
    }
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

// A batch becomes visible only after every edited package validates against
// its original interface. Later packages can still use the original metadata.
int64_t patch_frontend_session(std::string_view kir, std::string_view bmeta_json, bool source_validated = false) {
    if (!frontend_session || frontend_session->mode != 2 || !frontend_session->base_valid)
        return 0;
    auto& session = *frontend_session;
    if (session.patch_used_shadowed_builtin) return 0;
    // A partial frontend can omit imports represented by cached metadata.
    // Resolve the full import graph again whenever it can affect native linkage.
    const auto native_path = [&](const std::string& path) {
        return native_dependency_path(session.project->native, path);
    };
    const auto unexpected_path = [&](const std::string& path) {
        const auto id = session.source_ids.find(path);
        return id == session.source_ids.end() ||
            std::ranges::find(session.base.loaded, id->second) == session.base.loaded.end() ||
            native_path(path);
    };
    if (std::ranges::any_of(session.project->loaded_paths, unexpected_path) ||
        std::ranges::any_of(session.base.loaded, [&](const auto& id) {
            const auto path = session.source_paths.find(id);
            return path == session.source_paths.end() || native_path(path->second);
        })) return 0;
    if (!session.cacheable) return 0;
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
    const auto& patch = session.patches[session.next_patch];
    const auto* package = patch.package;
    if (!source_validated) {
        const auto imports = session.imports_by_source.find(patch.file);
        if (imports == session.imports_by_source.end() || imports->second != package->imports) {
            frontend_debug("patch: changed package imports changed, rebuilding");
            return 0;
        }
        const auto surface = session.surfaces_by_source.find(patch.file);
        if (surface == session.surfaces_by_source.end() || surface->second != package->surface_digest) {
            frontend_debug("patch: declarations changed, rebuilding");
            return 0;
        }
    }

    build::HostBmeta updated;
    std::string error;
    if (!build::parse_bmeta_json(bmeta_json, updated, error) ||
        updated.semantic_fingerprint != package->semantic_fingerprint) {
        frontend_debug("patch: changed package exports changed, rebuilding");
        return 0;
    }

    std::string patched;
    if (!patch_frontend_kir(session.base.kir, kir, session.base, *package, patched, error)) {
        frontend_debug("patch: " + error);
        return 0;
    }
    slice_ms("splice");

    session.base.kir = std::move(patched);
    session.project->loaded_paths.clear();
    if (++session.next_patch < session.patches.size()) return 2;

    session.base.key = session.all_key;
    session.base.files = session.files;
    if (!store_frontend_entry(session.root, session.base)) {
        frontend_debug("patch: failed to store patched entry");
        return 0;
    }
    slice_ms("store");
    session.mode = 1;
    session.package_hits = session.base.packages.size() - session.patches.size();
    session.patch_hits = session.patches.size();
    for (const auto& id : session.base.loaded)
        session.project->loaded_paths.push_back(session.source_paths.at(id));
    write_frontend_state(session);
    return 1;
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
    try {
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

extern "C" const char* keel_host_cache_io_json() {
    thread_local std::string json;
    json = build::cache_zones_json(build::current_cache_zones(), build::cache_io_stats());
    return json.c_str();
}

extern "C" void keel_host_begin_build_timings() {
    build::cache_io_stats() = {};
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
    report.record_cache_io(build::current_cache_zones(), build::cache_io_stats());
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
    if (!frontend_session || frontend_session->mode != 2) return "";
    return frontend_session->patches[frontend_session->next_patch].package->name.c_str();
}

extern "C" const char* keel_host_frontend_patch_file() {
    if (!frontend_session || frontend_session->mode != 2) return "";
    return frontend_session->patches[frontend_session->next_patch].absolute.c_str();
}

namespace {

const FrontendCachePackage* frontend_metadata_package(const char* path, std::string& metadata) {
    if (!frontend_session || frontend_session->mode != 2 || !path) return nullptr;
    const auto* package = frontend_package_at(*frontend_session, path);
    if (!package || package == frontend_session->patches[frontend_session->next_patch].package)
        return nullptr;
    // `main` must stay a definition, so its package is recompiled from source.
    if (package->has_main || package->files.size() != 1) return nullptr;
    return read_frontend_bmeta(frontend_session->root, package->bmeta_digest, metadata) ? package : nullptr;
}

}  // namespace

extern "C" const char* keel_host_frontend_bmeta(const char* path) {
    thread_local std::string result;
    result.clear();
    return frontend_metadata_package(path, result) ? result.c_str() : "";
}

extern "C" const char* keel_host_frontend_imports(const char* path) {
    if (!frontend_session || frontend_session->mode != 2) return "";
    const auto* package = frontend_package_at(*frontend_session, path);
    return package ? package->imports.c_str() : "";
}

extern "C" void keel_host_frontend_record_imports(const char* path, const char* display, const char* imports) {
    if (!frontend_session || !frontend_session->cacheable) return;
    auto& session = *frontend_session;
    if (const auto source = session.source_ids.find(path); source != session.source_ids.end()) {
        session.imports_by_source.insert_or_assign(source->second, imports);
        session.source_by_display.insert_or_assign(display, source->second);
    }
}

extern "C" void keel_host_frontend_record_surface(const char* file, const char* source_text,
                                                   const char* surface) {
    if (!frontend_session || !frontend_session->cacheable) return;
    auto& session = *frontend_session;
    if (const auto source = session.source_ids.find(file); source != session.source_ids.end()) {
        if (session.mode == 2) {
            const auto& patch = session.patches[session.next_patch];
            if (patch.file == source->second && build::blake3_hex(source_text) != patch.digest) {
                frontend_debug("patch: source changed after fingerprinting");
                session.cacheable = false;
                return;
            }
        }
        session.surfaces_by_source.insert_or_assign(source->second, build::blake3_hex(surface));
    }
}

extern "C" int64_t keel_host_frontend_store(const char* kir, int64_t patchable,
                                            const char* shadowed_builtins) {
    if (!kir || !shadowed_builtins) return 0;
    return store_frontend_session(kir, patchable != 0, shadowed_builtins) ? 1 : 0;
}

extern "C" void keel_host_frontend_builtin_fallback(const char* name) {
    if (!frontend_session || frontend_session->mode != 2) return;
    auto& session = *frontend_session;
    if (std::ranges::find(session.base.shadowed_builtins, std::string_view(name)) !=
        session.base.shadowed_builtins.end()) {
        frontend_debug(std::string("patch: program-wide declaration shadows builtin ") + name);
        session.patch_used_shadowed_builtin = true;
    }
}

extern "C" int64_t keel_host_frontend_store_package(const char* name, const char* files_json,
                                                    const char* functions_json, int64_t has_main,
                                                    const char* body) {
    if (!body) return 0;
    return store_frontend_package(name, files_json, functions_json, has_main, body) ? 1 : 0;
}

extern "C" int64_t keel_host_frontend_patch(const char* kir, const char* bmeta_json) {
    if (!kir || !bmeta_json) return 0;
    return patch_frontend_session(kir, bmeta_json);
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
    result = common::sha256_hex(text);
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
    ++frontend_session->invalidations;
    frontend_session->project->loaded_paths.clear();
    frontend_session->imports_by_source.clear();
    frontend_session->surfaces_by_source.clear();
    frontend_session->source_by_display.clear();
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

extern "C" int64_t keel_host_create_output_directory(const char* path) {
    std::error_code error;
    fs::create_directories(fs::path(path).parent_path(), error);
    if (error) std::cerr << "error: " << error.message() << '\n';
    return error ? 1 : 0;
}

#if defined(_MSC_VER)
extern "C" const char* keel_stage1_compile_build_artifact_ex(const char*, int64_t, const char*, int64_t,
                                                           const char*, int64_t, const char*, int64_t, int64_t);
extern "C" const char* keel_missing_stage1_compile_artifact_ex(const char*, int64_t, const char*, int64_t,
                                                              const char*, int64_t, const char*, int64_t, int64_t) { return nullptr; }
#pragma comment(linker, "/alternatename:keel_stage1_compile_build_artifact_ex=keel_missing_stage1_compile_artifact_ex")
extern "C" const char* keel_stage1_compile_build_artifact(const char*, int64_t, const char*, int64_t);
extern "C" const char* keel_missing_stage1_compile_artifact(const char*, int64_t, const char*, int64_t) { return ""; }
#pragma comment(linker, "/alternatename:keel_stage1_compile_build_artifact=keel_missing_stage1_compile_artifact")
#else
extern "C" __attribute__((weak))
const char* keel_stage1_compile_build_artifact_ex(const char*, int64_t, const char*, int64_t,
                                                 const char*, int64_t, const char*, int64_t, int64_t) { return nullptr; }
extern "C" __attribute__((weak))
const char* keel_stage1_compile_build_artifact(const char*, int64_t, const char*, int64_t) { return ""; }
#endif

namespace {

std::vector<std::string> source_paths_from_vector(int64_t paths) {
    std::vector<std::string> sources;
    const auto count = keel_svec_len(paths);
    sources.reserve(static_cast<size_t>(count));
    for (int64_t i = 0; i < count; ++i) sources.emplace_back(keel_svec_get(paths, i));
    return sources;
}

struct SourceOverlayView {
    keel_host_overlay_t view;

    explicit SourceOverlayView(const SourceOverlay& sources) : view{&sources, find} {}
    [[nodiscard]] int64_t handle() const { return static_cast<int64_t>(reinterpret_cast<uintptr_t>(&view)); }

    static const char* find(const void* context, const char* path) noexcept {
        try {
            const auto& sources = *static_cast<const SourceOverlay*>(context);
            const auto found = sources.find(fs::path(path).make_preferred().string());
            return found == sources.end() ? nullptr : found->second.c_str();
        } catch (...) {
            return nullptr;
        }
    }
};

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
    const auto input = source.string();
    const SourceOverlayView overlay(project.overlay);
    const auto local = build::current_cache_zones().local_cache.generic_string();
    int64_t paths = 0;
    const auto* kir = keel_stage1_compile_build_artifact_ex(input.c_str(), handle, artifact.target.c_str(), testing,
        project.root.c_str(), project.x_dependency, local.c_str(), overlay.handle(), reinterpret_cast<uintptr_t>(&paths));
    if (paths) project.loaded_paths = source_paths_from_vector(paths);
    if (!kir) kir = keel_stage1_compile_build_artifact(input.c_str(), handle, artifact.target.c_str(), testing);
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

static int64_t resolve_host_project(const char* input, const char* command, const char* target,
                                    int64_t system_libs, int64_t eject, int64_t help,
                                    const char* definitions, const char* resolved_root,
                                    bool resolved_directory = false, int64_t layout_fields = 0) {
    try {
        auto project = std::make_unique<HostProject>();
        const auto path = resolved_root ? fs::path(input)
            : *input ? fs::weakly_canonical(fs::absolute(input)) : fs::current_path();
        const bool directory = resolved_root ? resolved_directory : !*input || fs::is_directory(path);
        auto root = resolved_root ? fs::path(resolved_root) : directory ? path : path.parent_path();
        while (!resolved_root && !fs::is_regular_file(root / "keel.mod")) {
            if (root == root.parent_path()) {
                root.clear();
                break;
            }
            root = root.parent_path();
        }
        if (root.empty() && directory) throw std::runtime_error("no keel.mod found");
        build::set_cache_workspace(root.empty() ? path.parent_path() : root);
        auto& manifest = project->native.manifest;
        if (!root.empty() && fs::is_regular_file(root / "keel.mod"))
            project->overlay = load_project_overlay(root, manifest, &project->native);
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
            auto layout = layout_fields ? build::DefaultStepDag{} : build::synthesize_default_dag(root.string(), manifest);
            if (layout_fields) {
                layout.entry_bin = keel_svec_get(layout_fields, 0);
                layout.entry_lib = keel_svec_get(layout_fields, 1);
                for (int64_t i = 2; i < keel_svec_len(layout_fields); ++i)
                    layout.test_files.emplace_back(keel_svec_get(layout_fields, i));
            }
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

extern "C" int64_t keel_host_resolve_project(const char* input, const char* command, const char* target,
                                             int64_t system_libs, int64_t eject, int64_t help,
                                             const char* definitions) {
    return resolve_host_project(input, command, target, system_libs, eject, help, definitions, nullptr);
}

extern "C" int64_t keel_host_prepare_wasm_split(int64_t handle, const char* plan, const char* target,
                                                int64_t apply, int64_t dry_run);

static int64_t resolve_project_snapshot(const char* input, const char* command, const char* target,
    int64_t system_libs, int64_t eject, int64_t help, const char* definitions, const char* cache,
    int64_t fields, int64_t inputs, const char* root, int64_t directory, int64_t layout,
    int64_t split_request, int64_t& split_status) {
    try {
        if (cache && *cache) build::set_cli_hot_cache(cache);
    } catch (const std::exception& error) {
        keel_svec_push(fields, error.what());
        return 0;
    }
    const auto handle = resolve_host_project(input, command, target, system_libs, eject, help, definitions,
                                             root, directory != 0, layout);
    if (!handle) {
        keel_svec_push(fields, host_project_error.c_str());
        return 0;
    }
    std::unique_ptr<HostProject> project(&host_project(handle));
    if (split_request) {
        split_status = keel_host_prepare_wasm_split(handle, keel_svec_get(split_request, 0), target,
            std::string_view(keel_svec_get(split_request, 1)) == "1",
            std::string_view(keel_svec_get(split_request, 2)) == "1");
        if (split_status != 0) return 0;
    }
    const auto library_kind = project->library_output == 0 ? "0" : project->library_output == 1 ? "1" : "2";
    const auto native_dependencies = project->native.dependency_lock_digests.empty() ? "0" : "1";
    for (const auto& entry : project->inputs) {
        if (keel_svec_push(inputs, entry.source.c_str()) < 0) return 0;
    }
    for (const auto* field : {"", project->root.c_str(), project->x_dependency ? "1" : "0",
                              project->output.c_str(), project->cwd.c_str(), library_kind, native_dependencies}) {
        if (keel_svec_push(fields, field) < 0) return 0;
    }
    const auto push = [fields](const std::string& text) { return keel_svec_push(fields, text.c_str()) >= 0; };
    const auto zones = build::current_cache_zones();
    if (!push(zones.workspace.generic_string()) || !push(std::string(build::io_profile_name(zones.profile))) ||
        !push(zones.scratch.generic_string()) || !push(zones.local_cache.generic_string()) ||
        !push(zones.hot_exec.generic_string()) || !push(zones.cold_shared.generic_string()) ||
        !push(zones.overlay_upperdir.generic_string()) || !push(std::to_string(zones.read_only_base_dirs.size())))
        return 0;
    for (const auto& base : zones.read_only_base_dirs)
        if (!push(base.generic_string())) return 0;
    if (!push(std::to_string(project->overlay.size()))) return 0;
    for (const auto& [path, source] : project->overlay)
        if (!push(fs::path(path).generic_string()) || !push(source)) return 0;
    for (const auto& [path, _] : project->native.overlay_sources)
        if (!push(fs::path(path).generic_string())) return 0;
    project.release();
    return handle;
}

extern "C" int64_t keel_host_resolve_project_snapshot(const char* input, const char* command, const char* target,
    int64_t system_libs, int64_t eject, int64_t help, const char* definitions, const char* cache,
    int64_t fields, int64_t inputs, const char* root, int64_t directory, int64_t layout) {
    int64_t split_status = 0;
    return resolve_project_snapshot(input, command, target, system_libs, eject, help,
                                    definitions, cache, fields, inputs, root, directory, layout, 0, split_status);
}

extern "C" const char* keel_host_project_error() { return host_project_error.c_str(); }

extern "C" void keel_host_close_project(int64_t handle) { delete &host_project(handle); }

extern "C" void keel_host_finalize_project(int64_t handle) {
    if (frontend_session && frontend_session->project == &host_project(handle)) frontend_session.reset();
    keel_host_close_project(handle);
}

extern "C" int64_t keel_host_with_project_snapshot(const char* input, const char* command, const char* target,
    int64_t system_libs, int64_t eject, int64_t help, const char* definitions, const char* cache,
    int64_t fields, int64_t inputs, const char* root, int64_t directory, int64_t layout, int64_t split_request,
    int64_t publication, int64_t context, keel_host_visit_project_fn visit) {
    int64_t split_status = 0;
    const auto handle = resolve_project_snapshot(input, command, target, system_libs, eject, help,
        definitions, cache, fields, inputs, root, directory, layout, split_request, split_status);
    if (split_status != 0) return split_status < 0 ? 0 : split_status;
    struct ProjectScope {
        int64_t handle;
        ~ProjectScope() { if (handle) keel_host_finalize_project(handle); }
    } project{handle};
    if (!handle || !publication) return visit(context, handle, nullptr);
    auto& resolved = host_project(handle);
    if (!resolved.native.script || resolved.inputs.size() != 1 ||
        resolved.inputs.front().step == build::kInvalidStep) return visit(context, handle, nullptr);

    const auto id = resolved.inputs.front().step;
    try {
        const auto path = resolved.native.script->publication_path(id).generic_string();
        if (keel_svec_push(publication, path.c_str()) < 0) throw std::bad_alloc();
    } catch (const std::exception& error) {
        std::cerr << "error: " << error.what() << '\n';
        return 1;
    }

    return visit(context, handle, [](int64_t completed_handle) -> int64_t {
        try {
            auto& completed = host_project(completed_handle);
            completed.native.script->complete(completed.inputs.front().step);
            return 0;
        } catch (const std::exception& error) {
            std::cerr << "error: " << error.what() << '\n';
            return 1;
        }
    });
}

#if defined(_MSC_VER)
extern "C" const char* keel_stage1_verify_split_sources_ex(const char*, int64_t, const char*, const char*, int64_t, const char*, int64_t);
extern "C" const char* keel_missing_split_source_verifier_ex(const char*, int64_t, const char*, const char*, int64_t, const char*, int64_t) {
    return nullptr;
}
#pragma comment(linker, "/alternatename:keel_stage1_verify_split_sources_ex=keel_missing_split_source_verifier_ex")
extern "C" const char* keel_stage1_verify_split_sources(const char*, int64_t, const char*);
#pragma comment(linker, "/alternatename:keel_stage1_verify_split_sources=keel_missing_split_source_verifier")
extern "C" const char* keel_missing_split_source_verifier(const char*, int64_t, const char*) {
    return nullptr;
}
#else
extern "C" __attribute__((weak))
const char* keel_stage1_verify_split_sources_ex(const char*, int64_t, const char*, const char*, int64_t, const char*, int64_t) {
    return nullptr;
}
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
        const SourceOverlayView overlay(candidate.overlay);
        const auto local = build::current_cache_zones().local_cache.generic_string();
        const auto* diagnostic = keel_stage1_verify_split_sources_ex(input.c_str(), handle, target.c_str(),
            candidate.root.c_str(), candidate.x_dependency, local.c_str(), overlay.handle());
        if (!diagnostic) diagnostic = keel_stage1_verify_split_sources(input.c_str(), handle, target.c_str());
        return diagnostic ? diagnostic : "Stage-1 source verifier is unavailable";
    };
    project.wasm_split = prepare_wasm_split(plan, root, apply != 0, dry_run != 0, project.overlay, verify_sources);
    return !project.wasm_split ? 1 : dry_run ? -1 : 0;
}

extern "C" int64_t keel_host_build_wasm_package(int64_t handle, const char* input, const char* target,
    int64_t opt_level, const char* output, int64_t emit, const char* manifest, const char* base_url,
    int64_t wasm_debug, const char* kir, const char* snapshot, int64_t trace, const char* keep_object,
    const char* libraries, int64_t sources) {
    try {
        Options options;
        options.command = emit ? Options::Command::Build : Options::Command::Check;
        options.input_path = input;
        options.target_triple = target;
        options.opt_level = static_cast<int>(opt_level);
        options.output_path = output;
        options.output_specified = *output != '\0';
        options.wasm_static_manifest = manifest;
        options.wasm_base_url = base_url;
        options.wasm_debug = wasm_debug != 0;
        options.wasm_trace = trace != 0;
        options.keep_object = keep_object;
        std::istringstream input_libraries(libraries);
        for (std::string library; std::getline(input_libraries, library);)
            if (!library.empty()) options.extra_libs.push_back(std::move(library));

        if (!kir || !*kir) throw std::runtime_error("missing Stage-1 KIR for WASM packaging");
        const auto* project = handle ? &host_project(handle) : nullptr;
        const auto* split = !trace && project && project->wasm_split ? &*project->wasm_split : nullptr;
        if (sources) {
            const auto count = keel_svec_len(sources);
            if (count < 2 || count % 2 != 0) throw std::runtime_error("invalid Stage-1 WASM source snapshot");
            SourceOverlay overlay;
            for (int64_t i = 2; i < count; i += 2) {
                auto path = fs::path(keel_svec_get(sources, i)).make_preferred().string();
                overlay.emplace(std::move(path), keel_svec_get(sources, i + 1));
            }
            return execute_wasm_stage1(options, &overlay, {keel_svec_get(sources, 0),
                std::string_view(keel_svec_get(sources, 1)) == "1"}, kir, split, snapshot);
        }
        return execute_wasm_stage1(options, project ? &project->overlay : nullptr,
            project ? ProjectImportContext{project->root, project->x_dependency} : ProjectImportContext{},
            kir, split, snapshot);
    } catch (const std::exception& error) {
        std::cerr << "error: " << error.what() << '\n';
        return 1;
    }
}

// These entry points remain available to the checked-in bootstrap KIR.
extern "C" int64_t keel_host_wasm_chunks(int64_t handle, const char* input, const char* target,
    int64_t opt_level, const char* output, int64_t emit, const char* manifest, const char* base_url,
    int64_t wasm_debug, const char* kir) {
    if (std::string_view(target) != wasm32_target_triple) {
        std::cerr << "--wasm-chunks=layered requires wasm32-unknown-unknown and the check or build command\n";
        return 2;
    }
    if (*base_url && !*manifest) {
        std::cerr << "--wasm-base-url requires a manifest\n";
        return 2;
    }
    return keel_host_build_wasm_package(handle, input, target, opt_level, output, emit, manifest, base_url,
                                       wasm_debug, kir, "", 0, "", "", 0);
}

extern "C" int64_t keel_host_wasm_trace(int64_t handle, const char* input, const char* target,
    int64_t opt_level, const char* output, const char* keep_object, int64_t wasm_debug,
    const char* libraries, const char* kir) {
    return keel_host_build_wasm_package(handle, input, target, opt_level, output, 1, "", "",
                                       wasm_debug, kir, "", 1, keep_object, libraries, 0);
}

extern "C" int64_t keel_host_observed_build_ex(int64_t handle, const char* input, const char* kir,
    const char* output, const char* keep_object, int64_t opt, const char* libraries, int64_t self_link,
    const char* anchors, int64_t verify_lock, int64_t release_symbols, int64_t release,
    const char* linkage, const char* linker, const char* probe, int64_t probe_fields) {
    if (probe && *probe) {
        const auto& project = host_project(handle);
        const auto result = link_probe_kir({project.root, project.x_dependency}, project.overlay,
            project.inputs.size(), input, kir, probe, libraries, current_executable_path(nullptr),
            selected_coro_mode_name(), output, keep_object);
        const auto push = [probe_fields](const std::string& value) {
            return keel_svec_push(probe_fields, value.c_str()) >= 0;
        };
        if (result.status) {
            if (!push(result.failure) || !push(result.data)) return 1;
        } else if (!push(result.build_id) || !push(std::to_string(result.max_hits)) || !push(std::to_string(result.fields))) {
            return 1;
        }
        return result.status;
    }
    const auto mode = build::parse_linkage_mode(linkage);
    const auto selected = build::parse_native_linker(linker);
    if (!mode || !selected || !build::valid_opt_level(opt)) return 2;
    if (*anchors && !validate_obs_anchors(anchors)) return 2;
    const auto& project = host_project(handle);
    try {
        Options options;
        options.input_path = input;
        options.target_triple.clear();
        options.obs_anchors = anchors;
        options.verify_perf_lock = verify_lock != 0;
        options.opt_level = static_cast<int>(opt);
        options.release_opt = release != 0;
        options.linkage = *mode;
        options.native_linker = *selected;
        return link_observed_kir(options, {project.root, project.x_dependency}, project.overlay,
                                 kir, output, keep_object, libraries, self_link != 0, release_symbols != 0);
    } catch (const std::exception& error) {
        std::cerr << "error: " << error.what() << '\n';
        return 1;
    }
}

// Keep the original entry point for the checked-in bootstrap KIR.
extern "C" int64_t keel_host_observed_build(int64_t handle, const char* input, const char* kir,
    const char* output, const char* keep_object, int64_t opt, const char* libraries, int64_t self_link,
    const char* anchors, int64_t verify_lock, int64_t release_symbols) {
    return keel_host_observed_build_ex(handle, input, kir, output, keep_object, opt, libraries, self_link,
                                      anchors, verify_lock, release_symbols, 0, "auto", "lld", "", 0);
}

extern "C" int64_t keel_host_run_probe(int64_t handle, const char* input, const char* kir,
    const char* text, const char* libraries, int64_t args_start, int64_t testing,
    int64_t sim, const char* seed, int64_t shrink, const char* track_alloc, int64_t quarantine) {
    const auto& project = host_project(handle);
    const auto run = [&](const std::string& program, const std::string& hits, const std::string& output) {
        ScopedEnvironment env;
        env.set("KEEL_EPHEMERAL_PROBE_OUT", hits.c_str());
        if (testing) set_test_environment(env, sim != 0, seed, shrink != 0, track_alloc, quarantine != 0);
        RedirectStdout redirect(output.c_str());
        return keel_host_run(program.c_str(), testing ? INT64_MAX : args_start, project.cwd.c_str());
    };
    return run_probe_kir({project.root, project.x_dependency}, project.overlay, project.inputs.size(),
                         input, kir, text, libraries, current_executable_path(nullptr), selected_coro_mode_name(), run);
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

extern "C" int64_t keel_host_has_native_dependencies(int64_t handle) {
    return handle != 0 && !host_project(handle).native.dependency_lock_digests.empty();
}

extern "C" int64_t keel_host_link_native_kir(const char* kir, const char* output, const char* object,
                                             int64_t opt, int64_t self_link, const char* libraries,
                                             int64_t verify_llvm, int64_t retain, int64_t artifact_kind,
                                             int64_t line_tables, int64_t release, const char* linkage,
                                             const char* linker, int64_t handle, int64_t index,
                                             const char* global_cache, int64_t paths) {
    if (artifact_kind == 2) return keel_backend_archive_kir(kir, output, object, opt, libraries, verify_llvm);
    const bool shared = artifact_kind != 0;
    const auto mode = build::parse_linkage_mode(linkage);
    const auto selected = build::parse_native_linker(linker);
    if (!mode || !selected || !build::valid_opt_level(opt)) return 2;
    codegen::CodegenOptions options{
        .release_opt = release != 0, .opt_level = static_cast<int>(opt), .verify_llvm = verify_llvm != 0,
        .shared_library = shared,
        .release_symbols = line_tables && (opt == 2 || opt == 3)
            ? codegen::CodegenOptions::ReleaseSymbols::LineTables : codegen::CodegenOptions::ReleaseSymbols::None,
        .linkage = *mode, .use_mold = *selected == build::NativeLinker::Mold};
    codegen::NativeDependencyLink dependencies;
    if (handle && !shared && !self_link && codegen::LlvmBackend::wants_dynamic_runtime(options)) {
        const auto& project = host_project(handle);
        const auto entry_dir = fs::weakly_canonical(project.inputs.at(static_cast<size_t>(index)).source).parent_path();
        dependencies.cache_root = fs::absolute(*global_cache ? fs::path(global_cache) : frontend_root());
        for (const auto& [mounted, paths] : project.native.overlay_sources) {
            const auto& root = paths.first;
            const auto digest = project.native.dependency_lock_digests.find(root);
            if (digest == project.native.dependency_lock_digests.end() || digest->second.empty()) continue;
            const auto display = fs::path(mounted).lexically_relative(entry_dir).generic_string();
            const auto& manifest = project.native.dependency_manifests.at(root);
            dependencies.sources.emplace(display, codegen::NativeDependencySource{manifest.name, digest->second});
        }
        if (!dependencies.sources.empty()) {
            for (int64_t i = 0; i < keel_svec_len(paths); ++i) {
                const auto path = fs::path(keel_svec_get(paths, i));
                const auto relative = path.lexically_relative(project.root);
                if (relative.empty() || *relative.begin() == "..") continue;
                auto display = path.lexically_relative(entry_dir).generic_string();
                if (!dependencies.sources.contains(display)) dependencies.workspace_sources.insert(std::move(display));
            }
            options.native_dependencies = &dependencies;
        }
    }
    return codegen::link_native_kir(kir, output, object, self_link != 0, libraries, retain != 0, options);
}

extern "C" int64_t keel_host_build_kir(const char* kir, const char* output, const char* object, int64_t opt,
    int64_t self_link, const char* libraries, int64_t verify_llvm, int64_t retain_debug_obj,
    int64_t artifact_kind, int64_t line_tables, int64_t release, const char* linkage, const char* linker,
    int64_t project, int64_t index, const char* cache, int64_t paths, const char* wasm_target,
    int64_t wasm_debug, int64_t fields, int64_t context, int64_t (*link_wasm)(int64_t, int64_t)) {
    if (artifact_kind == 3)
        return codegen::compile_bridge_object(kir, output, opt, verify_llvm != 0, release != 0, line_tables != 0);
    if (*wasm_target)
        return codegen::link_wasm_kir(kir, output, object, opt, wasm_target, wasm_debug != 0,
                                     fields, context, link_wasm);
    return keel_host_link_native_kir(kir, output, object, opt, self_link, libraries, verify_llvm, retain_debug_obj,
                                    artifact_kind, line_tables, release, linkage, linker, project, index, cache, paths);
}

namespace {

NativeLinkInputs resolve_host_native_inputs(HostProject& project, int64_t index, const char* target,
                                            int64_t testing, const char* cache) {
    const auto& entry = project.inputs.at(static_cast<size_t>(index));
    return resolve_native_inputs(project.root, project.native, project.loaded_paths, entry.source,
        target, testing != 0, *cache ? fs::path(cache) : frontend_root(), entry.step);
}

}  // namespace

extern "C" int64_t keel_host_prepare_native_link(int64_t handle, int64_t index, const char* target,
                                                  int64_t testing, const char* libraries, const char* cache,
                                                  int64_t archive) {
    try {
        auto& project = host_project(handle);
        const auto inputs = resolve_host_native_inputs(project, index, target, testing, cache);
        project.native_link_args = native_link_arguments(inputs, libraries, archive != 0);
        return 0;
    } catch (const std::exception& error) {
        std::cerr << "error: " << error.what() << '\n';
        return 1;
    }
}

extern "C" int64_t keel_host_prepare_native_inputs(int64_t handle, int64_t index, const char* target,
                                                    int64_t testing, const char* cache, int64_t archive,
                                                    int64_t objects, int64_t libraries, int64_t paths) {
    try {
        const auto& project = host_project(handle);
        const auto& entry = project.inputs.at(static_cast<size_t>(index));
        const auto inputs = resolve_native_inputs(project.root, project.native, source_paths_from_vector(paths), entry.source,
            target, testing != 0, *cache ? fs::path(cache) : frontend_root(), entry.step);
        const auto copy_paths = [](int64_t vector, const auto& paths) {
            for (const auto& path : paths) {
                if (keel_svec_push(vector, path.c_str()) < 0) throw std::bad_alloc();
            }
        };
        copy_paths(objects, inputs.objects);
        if (!archive) copy_paths(libraries, inputs.libraries);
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
    SourceOverlay overlays;

    void retain(const std::vector<std::string>& paths) {
        std::unordered_set<std::string> loaded;
        for (const auto& path : paths) loaded.insert(fs::path(path).make_preferred().string());
        std::erase_if(disk, [&](const auto& file) { return !loaded.contains(file.first); });
    }

    // The old seed loader treats an empty string as a request to read disk.
    bool legacy_empty_overlay = false;

    const char* read(const std::string& path, const SourceOverlay& project_overlay) {
        if (const auto file = overlays.find(path); file != overlays.end())
            return file->second.empty() && legacy_empty_overlay ? " " : file->second.c_str();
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

extern "C" int64_t keel_host_source_origin(int64_t handle, const char* path) {
    if (handle) {
        const auto& project = host_project(handle);
        const auto key = fs::path(path).make_preferred().string();
        if (project.analysis_sources && project.analysis_sources->overlays.contains(key)) return 0;
        if (project.overlay.contains(key)) return 1;
    }
    static const auto bundled_root = [] {
        std::error_code error;
        return fs::canonical(keel_backend_source_root(), error).generic_string();
    }();
    if (bundled_root.empty()) return 0;
    static const auto standard = bundled_root + "/std/";
    static const auto extensions = bundled_root + "/x/";
    const auto bundled = [](std::string_view file) {
        return file.starts_with(standard) || file.starts_with(extensions);
    };
    if (!bundled(path)) return 0;
#if defined(_WIN32)
    // Stage-1's Windows realpath implementation leaves symlinks unresolved.
    std::error_code error;
    if (!bundled(fs::canonical(path, error).generic_string())) return 0;
#endif
    return 2;
}

extern "C" const char* keel_host_source_path(int64_t handle, const char* candidate) {
    if (!candidate || !*candidate) return "";
    thread_local std::string path;
    thread_local build::WorkspaceDirectoryIndex bundled;
    auto& index = handle ? host_project(handle).source_directories : bundled;
    std::error_code error;
    auto input = fs::absolute(candidate, error).lexically_normal();
    if (error) return "";
    if (handle) {
        const auto& project = host_project(handle);
        if (!project.root.empty() && input.parent_path() == fs::path(project.root) / ".keel-cache")
            input = build::current_cache_zones().local_cache / input.filename();
        const auto key = input.make_preferred().string();
        if (project.overlay.contains(key) ||
            (project.analysis_sources && project.analysis_sources->overlays.contains(key))) {
            path = input.generic_string();
            return path.c_str();
        }
    }
    if (!index.may_contain(input)) return "";
    ++build::cache_io_stats().stat_count;
    if (!fs::is_regular_file(input, error)) return "";
    const auto absolute = fs::canonical(input, error);
    if (error) return "";
    path = absolute.generic_string();
    return path.c_str();
}

namespace {
thread_local bool source_read_failed;

const char* read_stage1_source(int64_t handle, const char* path, int64_t& origin, bool legacy) {
    origin = -1;
    if (!path) return "";
    auto* project = handle ? &host_project(handle) : nullptr;
    const auto key = fs::path(path).make_preferred().string();
    if (project && project->analysis_sources && project->analysis_sources->overlays.contains(key)) {
        origin = 3;
        return project->analysis_sources->read(key, project->overlay);
    }
    if (project) {
        const auto found = project->overlay.find(key);
        if (found != project->overlay.end()) {
            origin = 1;
            return found->second.c_str();
        }
    }
    thread_local std::string result;
    std::string error;
    auto bytes = build::read_workspace_source(path, error);
    if (!bytes) {
        if (frontend_session) frontend_session->cacheable = false;
        return "";
    }
    if (frontend_session && frontend_session->cacheable) {
        // Relative imports from a resolved link can reach files outside the
        // walked trees. Only publish entries whose source reads were covered.
        std::string resolved(path);
#if defined(_WIN32)
        std::error_code canonical_error;
        const auto canonical = fs::canonical(path, canonical_error);
        if (!canonical_error) resolved = canonical.generic_string();
#endif
        const auto found = frontend_session->fingerprinted_sources.find(resolved);
        if (found == frontend_session->fingerprinted_sources.end() || build::blake3_hex(*bytes) != found->second) {
            frontend_debug("source changed or was outside the frontend fingerprint");
            frontend_session->cacheable = false;
        }
    }
    if (legacy && fs::path(path).extension() == ".bmeta") {
        const auto asset_path = fs::path(path).replace_extension(".comptime");
        const auto asset = read_binary_file(asset_path, 64ull * 1024 * 1024);
        std::string_view header(*bytes);
        if (header.ends_with('\n')) header.remove_suffix(1);
        if (header.ends_with('\r')) header.remove_suffix(1);
        const auto prefix = build::blake3_hex(header) + "\n";
        if (asset.starts_with(prefix)) bytes = asset.substr(prefix.size());
    }
    if (!legacy) origin = keel_host_source_origin(0, path);
    else origin = 0;
    result = std::move(*bytes);
    return result.c_str();
}

}  // namespace

extern "C" int64_t keel_host_source_read_failed() { return source_read_failed ? 1 : 0; }

extern "C" const char* keel_host_source_text(int64_t handle, const char* path) {
    int64_t origin;
    const auto* text = read_stage1_source(handle, path, origin, true);
    source_read_failed = origin < 0;
    return text;
}

// The KIR seed repairs its snapshot after reading an empty overlay as a space.
extern "C" int64_t keel_host_analysis_empty_overlay(int64_t handle, int64_t source) {
    const auto& project = host_project(handle);
    const auto path = fs::path(project.loaded_paths.at(static_cast<size_t>(source))).make_preferred().string();
    const auto& overlays = project.analysis_sources->overlays;
    const auto file = overlays.find(path);
    return file != overlays.end() && file->second.empty();
}

#if defined(_MSC_VER)
extern "C" const char* keel_stage1_analysis_document_ex(const char*, int64_t, const char*, const char*, const char*,
                                                       const char*, int64_t, const char*, int64_t, int64_t, int64_t);
extern "C" const char* keel_missing_stage1_analysis_document_ex(const char*, int64_t, const char*, const char*,
                                                               const char*, const char*, int64_t, const char*, int64_t, int64_t, int64_t) { return nullptr; }
#pragma comment(linker, "/alternatename:keel_stage1_analysis_document_ex=keel_missing_stage1_analysis_document_ex")
extern "C" const char* keel_stage1_analysis_document(const char*, int64_t, const char*, const char*, const char*);
extern "C" const char* keel_stage1_check_analysis(const char*, int64_t, const char*, const char*, const char*);
extern "C" const char* keel_missing_stage1_check_analysis(const char*, int64_t, const char*, const char*, const char*) {
    return nullptr;
}
#pragma comment(linker, "/alternatename:keel_stage1_analysis_document=keel_missing_stage1_check_analysis")
#pragma comment(linker, "/alternatename:keel_stage1_check_analysis=keel_missing_stage1_check_analysis")
#else
extern "C" __attribute__((weak))
const char* keel_stage1_analysis_document_ex(const char*, int64_t, const char*, const char*, const char*,
                                            const char*, int64_t, const char*, int64_t, int64_t, int64_t) { return nullptr; }
extern "C" __attribute__((weak))
const char* keel_stage1_analysis_document(const char*, int64_t, const char*, const char*, const char*) {
    return nullptr;
}
extern "C" __attribute__((weak))
const char* keel_stage1_check_analysis(const char*, int64_t, const char*, const char*, const char*) {
    return nullptr;
}
#endif

namespace {

const std::string& worker_string(const common::Json& value, std::string_view field) {
    if (const auto* text = std::get_if<std::string>(&value.value);
        text && text->find('\0') == std::string::npos) return *text;
    throw std::runtime_error(std::string(field) + " must be a string without NUL bytes");
}

std::string worker_option(const common::Json& request, std::string_view field) {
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
    std::string check(const common::Json& request) {
        const auto started = std::chrono::steady_clock::now();
        const auto entry = fs::weakly_canonical(worker_path(worker_option(request, "entry"), "entry"));
        if (fs::is_directory(entry)) throw std::runtime_error("entry must be a source file");
        const auto root = worker_project_root(entry, worker_option(request, "project_root"));
        const auto target = worker_option(request, "target");
        auto filter = worker_option(request, "filter");
        const auto& contracts = request.at("referenced_contracts");
        if (!contracts.source.empty() && !std::holds_alternative<bool>(contracts.value))
            throw std::runtime_error("referenced_contracts must be a boolean");
        if (contracts.flag()) filter.insert(0, "@referenced-contracts:");
        const auto output = worker_option(request, "output");
        if (!request.at("output").source.empty()) (void)worker_path(output, "output");

        SourceOverlay overlays;
        const auto& overlay_value = request.at("overlays");
        if (!overlay_value.source.empty()) {
            const auto* files = std::get_if<common::Json::Object>(&overlay_value.value);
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
            const auto* files = std::get_if<common::Json::Array>(&changed_value.value);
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
        const auto restore_graph = [&] {
            sources_.retain(prior_paths);
            project_->loaded_paths = std::move(prior_paths);
        };
        std::string diagnostics;
        try {
            diagnostics = compile(input, handle, target, filter, output, document);
        } catch (...) {
            sources_.overlays.clear();
            restore_graph();
            throw;
        }
        sources_.overlays.clear();
        if (!diagnostics.empty() || document.empty()) restore_graph();
        if (!diagnostics.empty()) {
            const auto report = common::JsonReader(diagnostics).read();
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
        if (project_->loaded_paths != prior_paths) {
            sources_.retain(project_->loaded_paths);
            if (!prior_paths.empty()) project_.reset();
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
            explicit Scope(keel_chunk_mgr_t* arena) { keel_mem_push(arena); }
            ~Scope() { keel_mem_pop(); }
        } scope(arena.get());
        const auto* path = output.empty() ? entry.c_str() : output.c_str();
        const auto& host = host_project(project);
        const SourceOverlayView overlay(host.overlay);
        const SourceOverlayView worker(host.analysis_sources->overlays);
        const auto local = build::current_cache_zones().local_cache.generic_string();
        int64_t paths = 0;
        const auto* result = keel_stage1_analysis_document_ex(entry.c_str(), project, target.c_str(),
            filter.c_str(), path, host.root.c_str(), host.x_dependency, local.c_str(), overlay.handle(), worker.handle(), reinterpret_cast<uintptr_t>(&paths));
        if (paths) host_project(project).loaded_paths = source_paths_from_vector(paths);
        if (!result) result = keel_stage1_analysis_document(entry.c_str(), project, target.c_str(), filter.c_str(), path);
        if (result) {
            if (!std::string_view(result).starts_with("{\"schema\":\"keel.analysis.v1\",")) return result;
            document.assign(result);
            return {};
        }

        // The KIR seed still exports the callback-based worker entry point.
        struct LegacyOutput {
            AnalysisWorkerSources& sources;
            LegacyOutput(std::string& buffer, AnalysisWorkerSources& worker_sources) : sources(worker_sources) {
                analysis_worker_document = &buffer;
                sources.legacy_empty_overlay = true;
            }
            ~LegacyOutput() {
                sources.legacy_empty_overlay = false;
                analysis_worker_document = nullptr;
            }
        } legacy_output(document, *host_project(project).analysis_sources);
        const auto* diagnostics = keel_stage1_check_analysis(entry.c_str(), project, target.c_str(),
                                                              filter.c_str(), path);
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
            const auto request = common::JsonReader(line).read();
            if (!std::holds_alternative<common::Json::Object>(request.value))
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

}  // namespace keel::driver
