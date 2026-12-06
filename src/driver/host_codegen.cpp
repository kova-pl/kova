#include "host_codegen.hpp"
#include "json_string.hpp"

#include "keel/build/ephemeral_probe.hpp"
#include "keel/build/obs_manifest.hpp"
#include "keel/build/wasm_size.hpp"
#include "keel/codegen/debug_decode.hpp"
#include "keel/codegen/kir_backend.h"
#include "keel/codegen/llvm_backend.hpp"
#include "keel/common/sha256.hpp"
#include "keel/common/target.hpp"
#include "keel/runtime/rt_keel_abi.h"
#include "keel/runtime/rt_perf_counters.h"
#include "keel/runtime/rt_test.h"

#include <algorithm>
#include <atomic>
#include <charconv>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <iostream>
#include <limits>
#include <memory>
#include <random>
#include <set>
#include <sstream>
#include <stdexcept>

#if defined(_WIN32)
#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include <io.h>
#include <process.h>
#include <windows.h>
#else
#include <fcntl.h>
#include <unistd.h>
#if defined(__APPLE__)
#include <mach-o/dyld.h>
#endif
#endif

namespace keel::driver {
using namespace host_detail;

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

std::string dispatch_executable_path(int argc, char** argv) {
    const char* invoked = argc > 0 ? argv[0] : nullptr;
    const auto actual = current_executable_path(invoked);
    if (actual.empty()) return {};
    return actual;
}

fs::path standard_source_root() {
    const auto* configured = std::getenv("KEEL_STD_DIR");
    auto candidate = configured && *configured ? fs::path(configured)
        : fs::path(keel_backend_source_root()) / "std";
    std::error_code error;
    if ((!configured || !*configured) && !*keel_backend_installed_root()) {
        const auto working = fs::current_path(error);
        if (!error && fs::is_regular_file(working / "CMakeLists.txt", error) &&
            fs::is_regular_file(working / "stage1/keelc_s1.keel", error) &&
            fs::is_regular_file(working / "stage1/runtime_abi.keel", error)) {
            candidate = working / "std";
        }
    }
    auto root = fs::canonical(candidate, error);
    if (error || !fs::is_directory(root, error)) return {};
    return root;
}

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
std::string_view selected_coro_mode_name() {
    if (const char* env = std::getenv("KEEL_CORO_MODE")) {
        if (const auto mode = canonical_coro_mode(env)) return *mode;
    }
    return "auto";
}
fs::path wasm_core_source() {
    const auto root = standard_source_root();
    return root.empty() ? fs::path{} : root / "internal/rt/rt.keel";
}
}  // namespace

namespace host_detail {

ScratchDirectory::ScratchDirectory(const fs::path& parent, std::string_view prefix) {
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
    auto path = standard_source_root();
    if (path.empty() || !name.starts_with("std."))
        throw std::invalid_argument("invalid WASM standard package or std root");
    name.remove_prefix(4);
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
    return current_executable_path(nullptr);
}
std::string build_opt_name(int level) {
    if (level == build::opt_size) return "-Os";
    if (level == build::opt_min_size) return "-Oz";
    return "-O" + std::to_string(level);
}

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

static uint64_t current_process_id() {
#if defined(_WIN32)
    return static_cast<uint64_t>(GetCurrentProcessId());
#else
    return static_cast<uint64_t>(::getpid());
#endif
}

static std::string random_hex_suffix() {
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
        out << separator << build::obs_detail::quote(value);
        separator = ",";
    }
    out << ']';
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
        differences << separator << build::obs_detail::quote(name) << ":{\"baseline\":";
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
    using build::obs_detail::quote;
    const char* status = result.latency.empty() ? "unavailable" : result.missing.empty() ? "ok" : "partial";
    auto& out = std::cout;
    out << "{\"schema_version\":1,\"build_id\":" << (result.build_id.empty() ? "null" : quote(result.build_id))
        << ",\"status\":" << quote(status)
        << ",\"coverage\":{\"window\":{\"start_mono_ns\":" << start << ",\"end_mono_ns\":" << end
        << "},\"dropped\":" << (result.latency.size() - result.logical_samples) << ",\"missing\":";
    write_json_strings(out, result.missing);
    out << "},\"data\":{\"fixture\":" << quote(opts.input_path)
        << ",\"fixture_digest\":" << quote(result.fixture_digest)
        << ",\"target\":" << quote(result.target)
        << ",\"optimization\":" << quote(result.optimization)
        << ",\"coro_mode\":" << quote(result.coro_mode)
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
            << quote(result.pmu_reason.empty() ? "no hardware counter samples" : result.pmu_reason) << '}';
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
        if (!result.pmu_reason.empty()) out << ",\"reason\":" << quote(result.pmu_reason);
        out << '}';
    }
    out << "},\"logical_counters\":";
    if (result.counters.empty()) out << "null";
    else {
        out << '{';
        const char* separator = "";
        for (const auto& [name, value] : result.counters) {
            out << separator << quote(name) << ':';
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
            result.baseline_diff = "{\"status\":\"unavailable\",\"reason\":" + build::obs_detail::quote(error.what()) + "}";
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
    using build::obs_detail::quote;
    auto& out = std::cout;
    out << "{\"schema_version\":1,\"build_id\":" << quote(result.build_id)
        << ",\"status\":\"" << (available ? "partial" : "unavailable") << "\",\"metric\":" << quote(metric)
        << ",\"coverage\":{\"window\":{\"start_mono_ns\":" << result.start_ns << ",\"end_mono_ns\":" << result.end_ns
        << "},\"dropped\":0,\"missing\":[" << quote(missing) << "]},\"hot_sites\":[],\"data\":{\"value\":";
    if (available) write_bench_counter(out, measurement->second);
    else out << "null";
    out << ",\"fixture_digest\":" << quote(result.fixture_digest) << ",\"target\":" << quote(result.target)
        << ",\"optimization\":" << quote(result.optimization) << ",\"coro_mode\":" << quote(result.coro_mode) << "}}\n";
    return result.exit_code;
}
}  // namespace

#include "host_codegen.inc"

namespace {

struct CodegenProject {
    std::string root;
    std::string cwd;
    std::size_t input_count;
    bool x_dependency;
    SourceOverlay overlay;
    std::optional<WasmSplitBuild> wasm_split;
};

CodegenProject& codegen_project(int64_t handle) {
    return *reinterpret_cast<CodegenProject*>(static_cast<uintptr_t>(handle));
}

}  // namespace

extern "C" int64_t keel_host_codegen_project_open(const char* root, const char* cwd,
    int64_t inputs, int64_t has_x) {
    try {
        auto project = std::make_unique<CodegenProject>(root, cwd, static_cast<size_t>(inputs), has_x != 0);
        return static_cast<int64_t>(reinterpret_cast<uintptr_t>(project.release()));
    } catch (const std::exception& error) {
        std::cerr << "error: " << error.what() << '\n';
        return 0;
    }
}

extern "C" void keel_host_codegen_project_close(int64_t handle) {
    if (handle) delete &codegen_project(handle);
}

extern "C" int64_t keel_host_codegen_overlay_add(int64_t handle, const char* path, const char* text) {
    try {
        codegen_project(handle).overlay.insert_or_assign(path, text);
        return 0;
    } catch (const std::exception& error) {
        std::cerr << "error: " << error.what() << '\n';
        return 1;
    }
}

#if defined(_MSC_VER)
extern "C" void keel_stage1_codegen_overlay_insert(int64_t, const char*, const char*);
extern "C" void keel_stage1_codegen_overlay_project(int64_t, const char*, const char*);
extern "C" const char* keel_stage1_codegen_verify_split_sources(const char*, int64_t, const char*, int64_t);
#pragma comment(linker, "/alternatename:keel_stage1_codegen_overlay_insert=keel_missing_codegen_overlay")
#pragma comment(linker, "/alternatename:keel_stage1_codegen_overlay_project=keel_missing_codegen_overlay")
#pragma comment(linker, "/alternatename:keel_stage1_codegen_verify_split_sources=keel_missing_codegen_verify")
extern "C" void keel_missing_codegen_overlay(int64_t, const char*, const char*) {}
extern "C" const char* keel_missing_codegen_verify(const char*, int64_t, const char*, int64_t) {
    return "Stage-1 source verifier is unavailable";
}
#else
extern "C" __attribute__((weak)) void keel_stage1_codegen_overlay_insert(int64_t, const char*, const char*) {}
extern "C" __attribute__((weak)) void keel_stage1_codegen_overlay_project(int64_t, const char*, const char*) {}
extern "C" __attribute__((weak))
const char* keel_stage1_codegen_verify_split_sources(const char*, int64_t, const char*, int64_t) {
    return "Stage-1 source verifier is unavailable";
}
#endif

extern "C" void keel_host_codegen_overlay_copy(int64_t overlay, int64_t target) {
    const auto& files = *reinterpret_cast<const SourceOverlay*>(static_cast<uintptr_t>(overlay));
    for (const auto& [path, text] : files) keel_stage1_codegen_overlay_insert(target, path.c_str(), text.c_str());
}

extern "C" int64_t keel_host_codegen_prepare_wasm_split(int64_t handle, const char* input,
    int64_t frontend_project, const char* plan, const char* target, int64_t apply, int64_t dry_run) {
    auto& project = codegen_project(handle);
    if (project.input_count != 1) {
        std::cerr << "error: WASM split plan requires exactly one application entry\n";
        return 1;
    }
    try {
        const auto root = wasm_project_root(input, {project.root, project.x_dependency});
        const auto verify_sources = [root, input = std::string(input), frontend_project,
            target = std::string(target)](const build::WasmSplitSources& candidates) -> std::string {
            SourceOverlay overlay;
            for (const auto& [file, source] : candidates) overlay.emplace((root / file).string(), source);
            return keel_stage1_codegen_verify_split_sources(input.c_str(), frontend_project, target.c_str(),
                static_cast<int64_t>(reinterpret_cast<uintptr_t>(&overlay)));
        };
        project.wasm_split = prepare_wasm_split(plan, root, apply != 0, dry_run != 0, project.overlay, verify_sources);
        if (!project.wasm_split) return 1;
        if (dry_run) return -1;
        for (const auto& [path, source] : project.overlay)
            keel_stage1_codegen_overlay_project(frontend_project, path.c_str(), source.c_str());
        return 0;
    } catch (const std::exception& error) {
        std::cerr << "error: " << error.what() << '\n';
        return 1;
    }
}

extern "C" int64_t keel_host_codegen_wasm_chunks(int64_t handle, const char* input, const char* target,
                                         int64_t opt_level, const char* output, int64_t emit,
                                         const char* manifest, const char* base_url, int64_t wasm_debug,
                                         const char* stage1_kir, const char* snapshot) {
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
    const auto& project = codegen_project(handle);
    if (options.target_triple != wasm32_target_triple) {
        std::cerr << "--wasm-chunks=layered requires wasm32-unknown-unknown and the check or build command\n";
        return 2;
    }
    if (!options.wasm_base_url.empty() && options.wasm_static_manifest.empty()) {
        std::cerr << "--wasm-base-url requires a manifest\n";
        return 2;
    }
    try {
        if (!stage1_kir || !*stage1_kir) throw std::runtime_error("missing Stage-1 KIR for layered WASM");
        return execute_wasm_stage1(options, &project.overlay, {project.root, project.x_dependency}, stage1_kir,
                                  project.wasm_split ? &*project.wasm_split : nullptr, snapshot);
    } catch (const std::exception& error) {
        std::cerr << "error: " << error.what() << '\n';
        return 1;
    }
}

extern "C" int64_t keel_host_codegen_wasm_trace(int64_t handle, const char* input, const char* target,
                                        int64_t opt_level, const char* output, const char* keep_object,
                                        int64_t wasm_debug, const char* libraries, const char* kir, const char* snapshot) {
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
    const auto& project = codegen_project(handle);
    try {
        return execute_wasm_stage1(options, &project.overlay, {project.root, project.x_dependency}, kir, nullptr, snapshot);
    } catch (const std::exception& error) {
        std::cerr << "error: " << error.what() << '\n';
        return 1;
    }
}

extern "C" int64_t keel_host_codegen_observed_build(int64_t handle, const char* input, const char* kir,
    const char* output, const char* keep_object, int64_t opt, const char* libraries, int64_t self_link,
    const char* anchors, int64_t verify_lock, int64_t release_symbols, const char* snapshot) {
    if (*anchors && !validate_obs_anchors(anchors)) return 2;
    const auto& project = codegen_project(handle);
    try {
        Options options;
        options.input_path = input;
        options.target_triple.clear();
        options.obs_anchors = anchors;
        options.verify_perf_lock = verify_lock != 0;
        options.opt_level = static_cast<int>(opt);
        return link_observed_kir(options, {project.root, project.x_dependency},
                                 kir, output, keep_object, libraries, self_link != 0, release_symbols != 0, snapshot);
    } catch (const std::exception& error) {
        std::cerr << "error: " << error.what() << '\n';
        return 1;
    }
}

extern "C" int64_t keel_host_codegen_run_probe(int64_t handle, const char* input, const char* kir,
    const char* text, const char* libraries, int64_t args_start, int64_t testing,
    int64_t sim, const char* seed, int64_t shrink, const char* track_alloc, int64_t quarantine, const char* snapshot) {
    const auto& project = codegen_project(handle);
    const auto run = [&](const std::string& program, const std::string& hits, const std::string& output) {
        ScopedEnvironment env;
        env.set("KEEL_EPHEMERAL_PROBE_OUT", hits.c_str());
        if (testing) set_test_environment(env, sim != 0, seed, shrink != 0, track_alloc, quarantine != 0);
        RedirectStdout redirect(output.c_str());
        return run_probe_program(program.c_str(), testing ? INT64_MAX : args_start, project.cwd.c_str());
    };
    return run_probe_kir({project.root, project.x_dependency}, project.input_count,
                         input, kir, text, libraries, current_executable_path(nullptr), selected_coro_mode_name(), run, snapshot);
}

// The self-hosted driver calls this adapter for LLVM-owned tools.
extern "C" int64_t keel_host_codegen_tool(int64_t argc) {
    try {
        std::vector<char*> argv;
        argv.reserve(static_cast<size_t>(argc));
        for (int64_t i = 0; i < argc; ++i) argv.push_back(const_cast<char*>(keel_os_arg(i)));
        const std::string_view command = argv.at(1);
        const auto count = static_cast<int>(argc);
        if (command == "wasm") return run_wasm_cli(count, argv.data());
        if (command == "bench") return bench_cli({}, count, argv.data());
        if (command == "profile") return profile_cli({}, count, argv.data());
        if (command == "debug") return debug_cli({}, count, argv.data());
        return 2;
    } catch (const std::exception& error) {
        std::cerr << "error: " << error.what() << '\n';
        return 1;
    }
}

}  // namespace keel::driver
