#pragma once

#include "lint_tool.hpp"

#include <array>
#include <cerrno>
#include <csignal>
#include <cstdio>
#include <cstring>
#include <thread>

#if !defined(_WIN32)
#include <sys/wait.h>
#include <unistd.h>
#endif

namespace keel::driver::detail {

inline volatile std::sig_atomic_t watch_stop_requested = 0;

struct CheckOutcome {
    std::string target;
    bool pass = false;
    std::vector<Stage1Diagnostic> diagnostics;
    std::vector<Stage1Lint> lints;
    std::vector<std::string> watch_dependencies;
};

inline CheckOutcome check_target(const std::string& target, const std::string& compiler,
                                 bool include_lints, bool collect_dependencies) {
    CheckOutcome outcome;
    outcome.target = canonical_string(target);
    bool analyzed = false;
    if (has_stage1_analyzer()) {
        if (auto result = check_with_stage1(outcome.target, nullptr, include_lints, collect_dependencies)) {
            outcome.diagnostics = std::move(result->diagnostics);
            outcome.lints = std::move(result->lints);
            for (auto& file : result->dependency_files) file = resolve_reported_path(target, file);
            outcome.watch_dependencies = std::move(result->dependency_files);
            analyzed = true;
        }
    } else if (auto snapshot = analyze_snapshot_for(target, compiler)) {
        outcome.diagnostics = std::move(snapshot->diagnostics);
        if (include_lints) outcome.lints = std::move(snapshot->lints);
        if (collect_dependencies) {
            for (const auto& file : snapshot->files) {
                if (!file.path.empty())
                    outcome.watch_dependencies.push_back(resolve_reported_path(target, file.path));
                for (const auto& import : file.imports) {
                    if (!import.resolved_path.empty())
                        outcome.watch_dependencies.push_back(canonical_string(import.resolved_path));
                }
            }
        }
        analyzed = true;
    }
    if (!analyzed) {
        Stage1Diagnostic diagnostic;
        diagnostic.code = "E0000";
        diagnostic.severity = "error";
        diagnostic.message = stage1_analysis_error();
        diagnostic.file = outcome.target;
        diagnostic.line = 1;
        diagnostic.col = 1;
        diagnostic.end_line = 1;
        diagnostic.end_col = 1;
        outcome.diagnostics.push_back(std::move(diagnostic));
        return outcome;
    }
    for (auto& diagnostic : outcome.diagnostics)
        diagnostic.file = resolve_reported_path(target, diagnostic.file);
    for (auto& lint : outcome.lints) lint.file = resolve_reported_path(target, lint.file);
    std::erase_if(outcome.lints, [&](const Stage1Lint& lint) { return lint.file != outcome.target; });
    outcome.pass = std::ranges::none_of(outcome.diagnostics, [](const Stage1Diagnostic& diagnostic) {
        return diagnostic.severity == "error";
    });
    return outcome;
}

inline std::size_t count_passed(const std::vector<CheckOutcome>& outcomes) {
    return static_cast<std::size_t>(std::ranges::count_if(outcomes, [](const CheckOutcome& outcome) {
        return outcome.pass;
    }));
}

inline void print_check_result(const CheckOutcome& outcome) {
    for (const auto& diagnostic : outcome.diagnostics) {
        std::cout << detail::display_path(diagnostic.file) << ':' << diagnostic.line << ':'
                  << diagnostic.col << ": " << diagnostic.severity << '[' << diagnostic.code
                  << "]: " << diagnostic.message;
        if (!diagnostic.hint.empty()) std::cout << " (" << diagnostic.hint << ')';
        std::cout << '\n';
    }
    std::cout << (outcome.pass ? "  ok\n" : "  failed\n");
}

inline void print_check_human(const std::vector<CheckOutcome>& outcomes) {
    for (const auto& outcome : outcomes) {
        std::cout << "checking " << display_path(outcome.target) << '\n';
        print_check_result(outcome);
    }
    const auto passed = count_passed(outcomes);
    std::cout << "checked " << outcomes.size() << " target(s): " << passed << " passed, "
              << outcomes.size() - passed << " failed\n";
    std::cout.flush();
}

inline void flush_check_streams() {
    std::cout.flush();
    std::cerr.flush();
    std::fflush(stdout);
    std::fflush(stderr);
}

#if !defined(_WIN32)
inline volatile std::sig_atomic_t check_worker_stop_signal = 0;

class CheckWorkerSignals {
public:
    ~CheckWorkerSignals() { restore(); }

    bool install() {
        sigset_t blocked;
        sigemptyset(&blocked);
        for (int signal : signals_) sigaddset(&blocked, signal);
        if (sigprocmask(SIG_BLOCK, &blocked, &previous_mask_) < 0) return false;
        masked_ = true;
        check_worker_stop_signal = 0;
        wait_mask_ = previous_mask_;
        for (int signal : signals_) {
            struct sigaction action {};
            action.sa_mask = blocked;
            action.sa_handler = [](int received) {
                if (received != SIGCHLD) check_worker_stop_signal = received;
            };
            if (signal == SIGCHLD) action.sa_flags = SA_NOCLDSTOP;
            if (sigaction(signal, &action, &previous_actions_[installed_]) < 0) return false;
            ++installed_;
            sigdelset(&wait_mask_, signal);
        }
        return true;
    }

    void restore() {
        while (installed_ > 0) {
            --installed_;
            sigaction(signals_[installed_], &previous_actions_[installed_], nullptr);
        }
        if (masked_) {
            sigprocmask(SIG_SETMASK, &previous_mask_, nullptr);
            masked_ = false;
        }
    }

    int wait(pid_t pid, int& status) const {
        for (;;) {
            if (const int signal = check_worker_stop_signal) {
                kill(pid, SIGKILL);
                while (waitpid(pid, &status, 0) < 0 && errno == EINTR) {}
                return 128 + signal;
            }
            const pid_t waited = waitpid(pid, &status, WNOHANG);
            if (waited == pid) return 0;
            if (waited < 0 && errno != EINTR) return -1;
            // Unblock the watched signals atomically with sleeping. The worker
            // can exit or a stop can arrive between waitpid and this call.
            if (waited == 0) sigsuspend(&wait_mask_);
        }
    }

private:
    static constexpr std::array signals_{SIGINT, SIGTERM, SIGCHLD};
    std::array<struct sigaction, signals_.size()> previous_actions_{};
    std::size_t installed_ = 0;
    sigset_t previous_mask_{};
    sigset_t wait_mask_{};
    bool masked_ = false;
};

inline int run_check_worker(const std::string& target, const std::string& compiler, int& status) {
    CheckWorkerSignals signals;
    if (!signals.install()) {
        const int error = errno;
        std::cerr << "check: could not set up worker signals: " << std::strerror(error) << '\n';
        return 1;
    }
    const pid_t pid = fork();
    if (pid == 0) {
        signals.restore();
        const auto outcome = check_target(target, compiler, false, false);
        print_check_result(outcome);
        flush_check_streams();
        _exit(outcome.pass ? 0 : 1);
    }
    if (pid < 0) {
        const int error = errno;
        std::cerr << "check: could not fork analyzer worker: " << std::strerror(error) << '\n';
        return 1;
    }
    const int waited = signals.wait(pid, status);
    if (waited >= 0) return waited;
    const int error = errno;
    std::cerr << "check: could not wait for analyzer worker: " << std::strerror(error) << '\n';
    return 1;
}

inline int run_human_check_isolated(const std::vector<std::string>& targets,
                                    const std::string& compiler) {
    std::size_t passed = 0;
    for (const auto& target : targets) {
        const auto canonical_target = canonical_string(target);
        std::cout << "checking " << display_path(canonical_target) << '\n';
        flush_check_streams();
        int status = 0;
        const int result = run_check_worker(target, compiler, status);
        if (result != 0) return result;
        if (WIFEXITED(status) && WEXITSTATUS(status) == 0) {
            ++passed;
        } else if (!WIFEXITED(status)) {
            std::cout << "  failed\n";
        }
    }
    const auto failed = targets.size() - passed;
    std::cout << "checked " << targets.size() << " target(s): " << passed << " passed, "
              << failed << " failed\n";
    std::cout.flush();
    return failed == 0 ? 0 : 1;
}
#endif

inline std::string check_json(const std::vector<CheckOutcome>& outcomes,
                              std::string_view timestamp = {},
                              const std::vector<std::string>* changed = nullptr) {
    const auto passed = count_passed(outcomes);
    std::ostringstream out;
    out << "{\"schema_version\":1,\"command\":\"check\",\"checked\":" << outcomes.size()
        << ",\"passed\":" << passed
        << ",\"failed\":" << outcomes.size() - passed;
    if (!timestamp.empty()) {
        out << ",\"watch\":{\"timestamp\":" << json_string(timestamp) << ",\"changed\":[";
        if (changed) {
            for (std::size_t i = 0; i < changed->size(); ++i) {
                if (i != 0) out << ',';
                out << json_string((*changed)[i]);
            }
        }
        out << "]}";
    }
    out << ",\"targets\":[";
    for (std::size_t i = 0; i < outcomes.size(); ++i) {
        if (i != 0) out << ',';
        const auto& outcome = outcomes[i];
        out << "{\"path\":" << json_string(outcome.target)
            << ",\"status\":" << json_string(outcome.pass ? "pass" : "fail")
            << ",\"diagnostics\":[";
        for (std::size_t j = 0; j < outcome.diagnostics.size(); ++j) {
            if (j != 0) out << ',';
            out << diagnostic_json(outcome.diagnostics[j], outcome.diagnostics[j].file);
        }
        out << "],\"lints\":[";
        for (std::size_t j = 0; j < outcome.lints.size(); ++j) {
            if (j != 0) out << ',';
            out << lint_json(outcome.lints[j], outcome.lints[j].file);
        }
        out << "]}";
    }
    out << "]}";
    return out.str();
}

inline std::vector<std::string> all_project_targets(const std::string& start, std::string& error) {
    const auto root = find_project_root(start);
    if (root.empty()) {
        error = "no keel.mod found for --all-targets";
        return {};
    }
    std::vector<fs::path> found;
    for (const auto& relative : {"src/main.keel", "src/lib.keel"}) {
        const auto path = root / relative;
        std::error_code ec;
        if (fs::is_regular_file(path, ec)) found.push_back(path);
    }
    for (const auto& relative : {"src", "tests", "examples"}) collect_keel_files(root / relative, found);
    std::vector<std::string> result;
    result.reserve(found.size());
    for (const auto& path : found) result.push_back(canonical_string(path));
    std::sort(result.begin(), result.end());
    result.erase(std::unique(result.begin(), result.end()), result.end());
    if (result.empty()) error = "no .keel targets found in project";
    return result;
}

struct FileStamp {
    fs::file_time_type modified = fs::file_time_type::min();
    std::uintmax_t size = 0;
    bool exists = false;

    bool operator==(const FileStamp&) const = default;
};

inline FileStamp file_stamp(const std::string& path) {
    FileStamp stamp;
    std::error_code error;
    stamp.exists = fs::is_regular_file(path, error);
    if (!stamp.exists) return stamp;
    stamp.modified = fs::last_write_time(path, error);
    if (error) {
        stamp.exists = false;
        stamp.modified = fs::file_time_type::min();
        return stamp;
    }
    stamp.size = fs::file_size(path, error);
    if (error) stamp.size = 0;
    return stamp;
}

inline std::map<std::string, FileStamp> collect_stamps(const std::set<std::string>& paths) {
    std::map<std::string, FileStamp> result;
    for (const auto& path : paths) result.emplace(path, file_stamp(path));
    return result;
}

inline std::set<std::string> discover_watch_files(const std::set<std::string>& directories) {
    std::set<std::string> paths;
    for (const auto& directory : directories) {
        std::vector<fs::path> found;
        collect_keel_files(directory, found);
        for (const auto& path : found) paths.insert(canonical_string(path));
    }
    return paths;
}

inline std::vector<std::string> changed_paths(const std::map<std::string, FileStamp>& previous,
                                              const std::map<std::string, FileStamp>& current) {
    std::vector<std::string> changed;
    for (const auto& [path, stamp] : current) {
        const auto found = previous.find(path);
        if (found == previous.end() || found->second != stamp) changed.push_back(path);
    }
    for (const auto& [path, stamp] : previous) {
        (void)stamp;
        if (!current.contains(path)) changed.push_back(path);
    }
    std::sort(changed.begin(), changed.end());
    changed.erase(std::unique(changed.begin(), changed.end()), changed.end());
    return changed;
}

inline std::set<std::string> initial_watch_paths(const std::vector<std::string>& targets,
                                                 const std::string& project_root) {
    std::set<std::string> paths(targets.begin(), targets.end());
    if (!project_root.empty()) {
        const auto mod = fs::path(project_root) / "keel.mod";
        std::error_code error;
        if (fs::is_regular_file(mod, error)) paths.insert(canonical_string(mod));
    }
    return paths;
}

inline std::set<std::string> snapshot_watch_paths(const std::vector<CheckOutcome>& outcomes,
                                                  const std::set<std::string>& existing) {
    std::set<std::string> paths = existing;
    for (const auto& outcome : outcomes) {
        paths.insert(outcome.target);
        paths.insert(outcome.watch_dependencies.begin(), outcome.watch_dependencies.end());
    }
    return paths;
}

struct WatchDependencies {
    std::map<std::string, std::set<std::string>> targets;

    void update(const std::vector<CheckOutcome>& outcomes) {
        for (const auto& outcome : outcomes) {
            auto& files = targets[outcome.target];
            files.insert(outcome.target);
            files.insert(outcome.watch_dependencies.begin(), outcome.watch_dependencies.end());
        }
    }

    [[nodiscard]] std::vector<std::string> affected(const std::vector<std::string>& changed) const {
        std::set<std::string> selected;
        for (const auto& path : changed) {
            bool matched = false;
            for (const auto& [target, files] : targets) {
                if (target == path || files.contains(path)) {
                    selected.insert(target);
                    matched = true;
                }
            }
            if (!matched) {
                for (const auto& [target, files] : targets) {
                    (void)files;
                    selected.insert(target);
                }
            }
        }
        return {selected.begin(), selected.end()};
    }
};

}  // namespace keel::driver::detail

namespace keel::driver {

inline int run_check_cli(int argc, char** argv, const std::string& compiler_exe) {
    bool all_targets = false;
    bool watch = false;
    bool watch_once = false;
    bool json = false;
    bool syntax_only = false;
    bool emit_bmeta = false;
    bool emit_llvm = false;
    bool emit_sema_json = false;
    bool emit_mgr_graph = false;
    std::string mgr_graph;
    int watch_cycles = 0;
    bool help = false;
    std::vector<std::string> inputs;
    std::vector<std::string> passthrough;

    for (int i = 2; i < argc; ++i) {
        const std::string_view argument = argv[i] ? argv[i] : "";
        if (argument == "--all-targets") {
            all_targets = true;
        } else if (argument == "--watch") {
            watch = true;
        } else if (argument == "--watch-once") {
            watch = true;
            watch_once = true;
        } else if (argument.starts_with("--watch-cycles=")) {
            const auto value = std::string(argument.substr(15));
            try {
                watch_cycles = std::stoi(value);
            } catch (const std::exception&) {
                watch_cycles = 0;
            }
            if (watch_cycles < 1) {
                std::cerr << "error: --watch-cycles must be a positive integer\n";
                return 2;
            }
            watch = true;
        } else if (argument == "--format=json" || argument == "--json") {
            json = true;
        } else if (argument == "--format" && i + 1 < argc) {
            const std::string_view value = argv[++i] ? argv[i] : "";
            if (value != "json") {
                std::cerr << "error: unsupported check format `" << value << "`\n";
                return 2;
            }
            json = true;
        } else if (argument == "--syntax-only") {
            syntax_only = true;
        } else if (argument == "--emit-bmeta") {
            emit_bmeta = true;
        } else if (argument == "--emit-llvm") {
            emit_llvm = true;
        } else if (argument == "--emit-sema-json") {
            emit_sema_json = true;
        } else if (argument == "--emit-mgr-graph") {
            emit_mgr_graph = true;
            mgr_graph = "mermaid";
        } else if (argument.starts_with("--emit-mgr-graph=")) {
            emit_mgr_graph = true;
            mgr_graph = std::string(argument.substr(17));
        } else if (argument == "--dump-ast" || argument == "--dump-ir" ||
                   argument == "--system-libs" || argument == "--eject-build" ||
                   argument == "--release" || argument == "--self-link" ||
                   argument == "-O0" || argument == "-O2" || argument == "-O3" ||
                   argument.starts_with("--opt=") || argument.starts_with("--target=") ||
                   argument.starts_with("--link-lib=") || argument.starts_with("--seed=") ||
                   (argument.starts_with("-D") && argument.size() > 2)) {
            passthrough.emplace_back(argument);
        } else if (argument == "-o" && i + 1 < argc) {
            passthrough.emplace_back(argument);
            passthrough.emplace_back(argv[++i] ? argv[i] : "");
        } else if (argument == "--help" || argument == "-h") {
            help = true;
        } else if (argument == "--") {
            for (++i; i < argc; ++i) inputs.emplace_back(argv[i] ? argv[i] : "");
        } else if (!argument.empty() && argument.front() == '-') {
            std::cerr << "error: unknown check option `" << argument << "`\n";
            return 2;
        } else {
            inputs.emplace_back(argument);
        }
    }
    if (help) {
        std::cout
            << "Usage: keelc check [file|dir|./...] [--all-targets] [--watch] [--watch-once]\n"
            << "                    [--watch-cycles=N] [--format=json|--json] [--syntax-only]\n"
            << "                    [--emit-bmeta] [--emit-mgr-graph[=mermaid|dot|json]]\n"
            << "                    [--emit-llvm] [--emit-sema-json]\n";
        return 0;
    }
    if (watch_once) watch = true;
#if KEEL_HOST_ONLY
    if (!has_stage1_analyzer()) watch = false;
#endif

    detail::TargetDiscovery discovery;
    std::string error;
    if (all_targets) {
        const auto start = inputs.empty() ? std::string(".") : inputs.front();
        discovery.files = detail::all_project_targets(start, error);
        if (discovery.files.empty()) {
            std::cerr << "error: " << error << '\n';
            return 2;
        }
        const auto root = detail::find_project_root(start);
        discovery.project_root = root.empty() ? std::string{} : detail::canonical_string(root);
    } else if (!detail::discover_targets(inputs, discovery, error)) {
        std::cerr << "error: " << error << '\n';
        return 2;
    }

    const bool raw_output = syntax_only || emit_bmeta || emit_llvm || emit_mgr_graph || emit_sema_json;
    if (raw_output) {
#if KEEL_HOST_ONLY
        if (!has_stage1_analyzer()) {
            std::cerr << "error: " << stage1_analysis_error() << '\n';
            return 2;
        }
        // A normal Stage-1 check resolves the project's manifest and mounted dependencies.
        if (emit_sema_json && compiler_exe.empty() && !syntax_only && !emit_bmeta && !emit_llvm &&
            !emit_mgr_graph && passthrough.empty()) {
#else
        if (emit_sema_json && compiler_exe.empty() && has_stage1_analyzer()) {
#endif
            int status = 0;
            bool emitted = false;
            for (const auto& target : discovery.files) {
                const auto snapshot = raw_stage1_snapshot(detail::canonical_string(target), nullptr, true);
                if (!snapshot.empty()) {
                    std::cout << snapshot << '\n';
                    emitted = true;
                }
                if (const auto parsed = detail::parse_snapshot_json(snapshot);
                    parsed && detail::snapshot_has_errors(*parsed)) status = 1;
            }
            if (!emitted) {
                std::cerr << "error: Stage-1 analyzer did not emit a semantic snapshot\n";
                return 2;
            }
            return status;
        }
        if (compiler_exe.empty()) {
            std::cerr << "error: this check mode requires a compiler executable\n";
            return 2;
        }
        std::vector<std::string> flags;
        if (syntax_only) flags.emplace_back("--syntax-only");
        if (emit_bmeta) flags.emplace_back("--emit-bmeta");
        if (emit_llvm) flags.emplace_back("--emit-llvm");
        if (emit_sema_json) flags.emplace_back("--emit-sema-json");
        if (emit_mgr_graph) flags.push_back("--emit-mgr-graph=" + mgr_graph);
        if (json) flags.emplace_back("--format=json");
        flags.insert(flags.end(), passthrough.begin(), passthrough.end());
        int status = 0;
        for (const auto& target : discovery.files) {
            std::vector<std::string> arguments{"check", target};
            arguments.insert(arguments.end(), flags.begin(), flags.end());
            const auto result = detail::run_process(compiler_exe, arguments);
            if (!result.out.empty()) std::cout << result.out;
            if (!result.err.empty()) std::cerr << result.err;
            if (result.status != 0) status = 1;
        }
        return status;
    }

    const auto run_cycle = [&](const std::vector<std::string>& targets, bool emit,
                               std::string_view timestamp = {},
                               const std::vector<std::string>* changed = nullptr) {
        std::vector<detail::CheckOutcome> outcomes;
        outcomes.reserve(targets.size());
        for (const auto& target : targets)
            outcomes.push_back(detail::check_target(target, compiler_exe, json, watch));
        if (emit) {
            if (json) {
                std::cout << detail::check_json(outcomes, timestamp, changed) << '\n';
            } else {
                if (!timestamp.empty()) {
                    std::cout << "\n[watch] " << timestamp << " changed:";
                    if (changed) {
                        for (const auto& path : *changed) std::cout << ' ' << detail::display_path(path);
                    }
                    std::cout << '\n';
                }
                detail::print_check_human(outcomes);
            }
            std::cout.flush();
        }
        return outcomes;
    };

    if (!watch) {
#if !defined(_WIN32)
        if (!json && discovery.files.size() > 1 && has_stage1_analyzer())
            return detail::run_human_check_isolated(discovery.files, compiler_exe);
#endif
        const auto outcomes = run_cycle(discovery.files, true);
        return detail::count_passed(outcomes) == outcomes.size() ? 0 : 1;
    }

    auto watch_paths = detail::initial_watch_paths(discovery.files, discovery.project_root);
    std::set<std::string> watch_directories;
    const auto watch_root = discovery.project_root.empty()
        ? detail::canonical_string(".") : discovery.project_root;
    if (all_targets || inputs.empty()) {
        watch_directories.insert(watch_root);
    } else {
        for (std::string_view input : inputs) {
            if (input == "." || input == "..." || input == "./...") {
                watch_directories.insert(watch_root);
                continue;
            }
            if (input.ends_with("/...")) input.remove_suffix(4);
            std::filesystem::path path(input.empty() ? "." : input);
            std::error_code error;
            if (!std::filesystem::is_directory(path, error)) {
                path = path.parent_path();
                if (path.empty()) path = ".";
            }
            watch_directories.insert(detail::canonical_string(path));
        }
    }
    // Existing neighbors establish the watch baseline. The initial cycle uses
    // the targets selected by discovery.
    watch_paths.merge(detail::discover_watch_files(watch_directories));
    auto stamps = detail::collect_stamps(watch_paths);

    const auto refresh_watch_files = [&] {
        std::vector<std::string> added;
        for (const auto& path : detail::discover_watch_files(watch_directories)) {
            if (!watch_paths.insert(path).second) continue;
            if (std::filesystem::path(path).extension() != ".keel") continue;
            discovery.files.push_back(path);
            added.push_back(path);
        }
        return added;
    };

    auto outcomes = run_cycle(discovery.files, true);

    std::signal(SIGINT, [](int) { detail::watch_stop_requested = 1; });
    std::signal(SIGTERM, [](int) { detail::watch_stop_requested = 1; });
    detail::WatchDependencies dependencies;
    dependencies.update(outcomes);
    watch_paths = detail::snapshot_watch_paths(outcomes, watch_paths);
    {
        auto current = detail::collect_stamps(watch_paths);
        for (auto& [path, stamp] : current) {
            if (!stamps.contains(path)) stamps.emplace(path, stamp);
        }
    }

    const int limit = watch_once ? 1 : watch_cycles;
    int cycle = 1;
    while (limit == 0 || cycle < limit) {
        if (detail::watch_stop_requested) return 0;
        std::vector<std::string> changed;
        std::vector<std::string> new_files;
        while (changed.empty()) {
            if (detail::watch_stop_requested) return 0;
            std::this_thread::sleep_for(std::chrono::milliseconds(200));
            new_files = refresh_watch_files();
            const auto current = detail::collect_stamps(watch_paths);
            changed = detail::changed_paths(stamps, current);
            if (!changed.empty()) stamps = current;
        }

        auto affected = dependencies.affected(changed);
        for (const auto& path : new_files) {
            if (std::ranges::find(changed, path) != changed.end())
                affected.push_back(path);
        }
        std::ranges::sort(affected);
        affected.erase(std::unique(affected.begin(), affected.end()), affected.end());
        if (affected.empty()) affected = discovery.files;
        auto updated = run_cycle(affected, true, detail::format_timestamp(), &changed);
        for (const auto& outcome : updated) {
            const auto found = std::ranges::find_if(outcomes, [&](const detail::CheckOutcome& item) {
                return item.target == outcome.target;
            });
            if (found == outcomes.end()) outcomes.push_back(outcome);
            else *found = outcome;
        }
        dependencies.update(updated);
        watch_paths = detail::snapshot_watch_paths(outcomes, watch_paths);
        auto current = detail::collect_stamps(watch_paths);
        for (auto& [path, stamp] : current) {
            if (!stamps.contains(path)) stamps.emplace(path, stamp);
        }
        ++cycle;
    }

    return detail::count_passed(outcomes) == outcomes.size() ? 0 : 1;
}

}  // namespace keel::driver
