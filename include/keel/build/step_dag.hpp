#pragma once

#include <cstdint>
#include <map>
#include <string>
#include <unordered_map>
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
};

struct BuildStep {
    StepId id = kInvalidStep;
    std::string name;
    StepKind kind = StepKind::CompileExe;
    bool side_effect = false;     // true = never cached (e.g. `run`)
    std::string output_path;      // for conflict detection
    std::vector<StepId> deps;
    std::vector<LazyPath> inputs;
    std::vector<std::string> outputs;
    std::string target;
    std::string optimize;
    std::vector<std::string> args;
    std::map<std::string, LazyPath> modules;
    std::map<std::string, std::string> generated_files;
    std::map<std::string, std::string> package_dependencies;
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
};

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

}  // namespace keel::build
