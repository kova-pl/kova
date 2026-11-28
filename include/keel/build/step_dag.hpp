#pragma once

#include "keel/build/bmeta_bin.hpp"
#include "keel/build/global_cache.hpp"

#include <cstdint>
#include <condition_variable>
#include <filesystem>
#include <functional>
#include <map>
#include <mutex>
#include <optional>
#include <set>
#include <string>
#include <string_view>
#include <unordered_map>
#include <utility>
#include <vector>

namespace keel::build {

using StepId = uint32_t;
inline constexpr StepId kInvalidStep = 0xFFFF'FFFFu;

struct LazyPath {
    StepId producer = kInvalidStep;  // kInvalidStep for static source path
    std::string rel_path;
    bool is_generated = false;
};

enum class StepKind : uint8_t {
    CompileExe,
    CompileLib,
    Run,
    WriteFiles,
    Install,
    UpdateSourceFiles,
    CompileTest,
    CompileBench,
    GenerateDocs,
    Aggregate,
    SystemCommand,
};

struct NativeSource {
    LazyPath path;
    std::vector<std::string> flags;
};

struct BuildStep {
    StepId id = kInvalidStep;
    std::string name;
    StepKind kind = StepKind::CompileExe;
    bool side_effect = false;     // true = never cached (e.g. `run`)
    std::string output_path;      // for conflict detection
    std::vector<StepId> deps;
    std::vector<LazyPath> inputs;
    std::vector<std::string> outputs{};
    std::string target{};
    std::string optimize{};
    std::vector<std::string> args{};
    std::map<std::string, LazyPath> modules{};
    std::map<std::string, std::string> generated_files{};
    std::map<std::string, std::string> package_dependencies{};
    std::vector<NativeSource> native_sources{};
    std::vector<LazyPath> include_paths{};
    std::vector<std::string> system_libraries{};
    bool shared_library = false;
};

// Sealed Step DAG engine (`std.build` / `BuildEvalDomain`) with cycle detection,
// output-path conflict checks, source-readonly guard, and reverse-reachable pruning.
class StepDag {
public:
    StepId add_step(BuildStep step);
    LazyPath make_generated_output(StepId producer, const std::string& rel_path);
    void depend_on(StepId consumer, StepId producer);
    void consume_lazy_path(StepId consumer, const LazyPath& lp);
    [[nodiscard]] bool set_cacheable(StepId id);
    void add_arg(StepId id, std::string arg);
    void add_module(StepId id, std::string alias, const LazyPath& path);
    void add_file(StepId id, const LazyPath& path, std::string bytes);
    void add_package_dependency(StepId id, std::string alias, std::string package);
    void add_native_source(StepId id, const LazyPath& path, const std::vector<std::string>& flags);
    void add_include_path(StepId id, const LazyPath& path);
    void link_system_library(StepId id, std::string name);

    // Validates: no cycles, no install path conflicts, and Install cannot depend on UpdateSourceFiles.
    [[nodiscard]] bool validate(std::string& err) const;

    // Returns topological execution order containing ONLY steps reachable from `target`.
    [[nodiscard]] std::vector<StepId> prune_and_schedule(StepId target) const;
    // Each batch is sorted by step ID and can execute concurrently.
    [[nodiscard]] bool parallel_plan(StepId target, std::vector<std::vector<StepId>>& out,
                                     std::string& err) const;

    [[nodiscard]] const std::vector<BuildStep>& steps() const noexcept { return steps_; }

private:
    std::vector<BuildStep> steps_;
    std::string wiring_error_;
};


struct Manifest;
struct DefaultStepDag;
class BuildOptions;

struct GraphKey {
    uint64_t hash = 0;
    [[nodiscard]] std::string to_hex() const;
};

struct BuildEvalResult {
    GraphKey graph_key;
    StepId default_target = kInvalidStep;
    std::string entry_source;
    std::map<std::string, StepId> targets;
    StepId entry_step = kInvalidStep;
};

[[nodiscard]] bool valid_system_library(std::string_view name);

// Executes a finite allowlist of build graph operations against in-memory inputs.
struct BuildEvalDomain {
    std::string target_triple;
    std::string host_triple;
    std::map<std::string, std::string> flags;

    [[nodiscard]] bool evaluate(const std::string& source, const Manifest& mod, StepDag& dag,
                                BuildOptions& opts, BuildEvalResult& out, std::string& err) const;
};

// Evaluates a `build.keel` script inside the sealed `BuildEvalDomain`
// (forbidding network/process/env escapes), populating `StepDag` and `BuildOptions`.
[[nodiscard]] bool evaluate_build_keel(const std::string& build_keel_src,
                                       const Manifest& mod,
                                       const std::string& target_triple,
                                       StepDag& dag,
                                       BuildOptions& opts,
                                       BuildEvalResult& out,
                                       std::string& err);

[[nodiscard]] bool synthesize_default_step_dag(const DefaultStepDag& layout, const Manifest& mod,
                                               const std::string& target_triple, StepDag& dag,
                                               BuildEvalResult& out, std::string& err);

struct ActionSpec {
    ActionSpec() = default;
    ActionSpec(std::string toolchain, std::string target, std::string options_key,
               std::map<std::string, std::string> inputs)
        : toolchain(std::move(toolchain)),
          target(std::move(target)),
          options_key(std::move(options_key)),
          inputs(std::move(inputs)) {}

    std::string toolchain;
    std::string target;
    std::string options_key;
    // The caller provides content digests for every declared input, keyed by logical path.
    std::map<std::string, std::string> inputs;
    // Per-upstream public interface metadata, keyed by the logical `.bmeta`
    // input path. When present, ActionCache can prove a consumer action is
    // unaffected by an upstream rebuild even though the `.bmeta` blob digest
    // changed. The matching path must also appear in `inputs`.
    std::map<std::string, HostBmeta> upstreams;
};

struct ActionOutputs {
    std::map<std::string, std::string> artifacts;  // logical output path -> bytes
    std::optional<std::string> public_bmeta;
    // Symbol-level usage the consumer observed in each upstream package. This
    // is what makes the Level-2 per-symbol cutoff sound.
    std::map<std::string, UsedSymbols> used_symbols;
};

struct CachedActionResult {
    std::map<std::string, std::string> artifacts;  // logical output path -> CAS digest
    std::optional<std::string> public_bmeta;       // CAS digest of the public interface
    // Optional byte sizes let the hot path validate blobs with `stat` only.
    // Records written by older Keel versions omit these and fall back to an
    // existence check.
    std::map<std::string, uint64_t> artifact_sizes;
    std::optional<uint64_t> public_bmeta_size;
    // v3 records additionally persist the consumer's symbol usage so a later
    // upstream semantic change can be checked without recompiling the consumer.
    std::map<std::string, UsedSymbols> used_symbols;

    [[nodiscard]] std::string artifact_digest() const;
    [[nodiscard]] std::string compile_digest() const;
};

struct EarlyCutoffStats {
    uint64_t level1_hits = 0;   // link-only upstream rebuilds
    uint64_t level2_hits = 0;   // per-symbol semantic rebuilds
    uint64_t invalidations = 0; // upstream changes that forced a rebuild

    [[nodiscard]] uint64_t hits() const noexcept { return level1_hits + level2_hits; }
};

struct CacheMetrics {
    uint64_t hits = 0;
    uint64_t misses = 0;
    uint64_t bypasses = 0;
    uint64_t action_evictions = 0;
    uint64_t blob_evictions = 0;
};

// Local persistent Action Cache and CAS. Parallel callers sharing this object
// execute distinct actions concurrently and coalesce identical cacheable actions.
class ActionCache {
public:
    using Executor = std::function<bool(ActionOutputs&, std::string&)>;

    // Backwards-compatible single-root form: the same directory hosts both the
    // global CAS/AC layout and the thin local metadata.
    explicit ActionCache(std::filesystem::path root)
        : global_root_(std::move(root)), local_root_(global_root_) {}
    ActionCache(std::filesystem::path global_root, std::filesystem::path local_root)
        : global_root_(std::move(global_root)), local_root_(std::move(local_root)) {}

    [[nodiscard]] static std::string action_key(const BuildStep& step, const ActionSpec& spec);
    [[nodiscard]] static std::string action_key(const BuildStep& step, const ActionSpec& spec,
                                                const PathVirtualizer& virtualizer);
    [[nodiscard]] bool run(const BuildStep& step, const ActionSpec& spec, const Executor& execute,
                           CachedActionResult& out, std::string& err);
    // Cache one independently linkable specialization object in the global CAS.
    // The executor is invoked by the writer only, including across worktrees.
    using SpecializationCompiler = std::function<bool(std::string&, std::string&)>;
    [[nodiscard]] bool run_specialization(const SpecializationSpec& spec,
                                          const SpecializationCompiler& compile,
                                          std::string& object_digest, std::string& err);
    // Use the exact bottom-up chunk key as the AC index. The returned digest
    // addresses the compiled bytes in the existing global CAS.
    [[nodiscard]] bool run_wasm_chunk(const WasmChunk& chunk, const WasmChunkCompiler& compile,
                                      std::string& wasm_digest, std::string& err);
    // Cache a PIC package archive and its binary public/link interface in CAS.
    [[nodiscard]] bool run_native_package(const std::string& key, const Executor& compile,
                                          CachedActionResult& result, std::string& error);
    [[nodiscard]] bool read_blob(std::string_view digest, std::string& out) const;
    // Retain up to max_actions in descending key order and reclaim unreferenced blobs.
    [[nodiscard]] bool trim(size_t max_actions, std::string& err);
    [[nodiscard]] CacheMetrics metrics() const;
    [[nodiscard]] EarlyCutoffStats early_cutoff_stats() const;

    void set_path_virtualizer(PathVirtualizer virtualizer);
    [[nodiscard]] PathVirtualizer path_virtualizer() const;
    [[nodiscard]] const std::filesystem::path& global_root() const noexcept { return global_root_; }
    [[nodiscard]] const std::filesystem::path& local_root() const noexcept { return local_root_; }

private:
    [[nodiscard]] bool run_keyed(const BuildStep& step, const ActionSpec& spec,
                                  const PathVirtualizer& virtualizer, const std::string& key,
                                  const Executor& execute, CachedActionResult& out, std::string& err);
    [[nodiscard]] bool try_early_cutoff(const BuildStep& step, const ActionSpec& spec,
                                        const std::filesystem::path& action_path,
                                        const std::filesystem::path& early_path,
                                        CachedActionResult& out);

    std::filesystem::path global_root_;
    std::filesystem::path local_root_;
    PathVirtualizer virtualizer_;
    mutable std::mutex mutex_;
    std::condition_variable completed_;
    std::set<std::string> in_flight_;
    CacheMetrics metrics_;
    mutable EarlyCutoffStats early_stats_;
};

}  // namespace keel::build
