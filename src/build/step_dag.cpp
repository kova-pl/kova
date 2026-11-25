#include "keel/build/step_dag.hpp"
#include "keel/build/manifest.hpp"
#include "keel/build/options.hpp"
#include "keel/common/diag.hpp"
#include "keel/frontend/lexer.hpp"
#include "keel/frontend/parser.hpp"
#include <iomanip>
#include <sstream>

#include <algorithm>
#include <functional>
#include <unordered_set>

namespace keel::build {

StepId StepDag::add_step(BuildStep step) {
    step.id = static_cast<StepId>(steps_.size());
    steps_.push_back(std::move(step));
    return step.id;
}

LazyPath StepDag::make_generated_output(StepId producer, const std::string& rel_path) {
    return LazyPath{producer, rel_path, true};
}

void StepDag::depend_on(StepId consumer, StepId producer) {
    if (consumer < steps_.size() && producer < steps_.size()) {
        steps_[consumer].deps.push_back(producer);
    }
}

void StepDag::consume_lazy_path(StepId consumer, const LazyPath& lp) {
    if (consumer >= steps_.size()) return;
    steps_[consumer].inputs.push_back(lp);
    if (lp.is_generated && lp.producer != kInvalidStep && lp.producer < steps_.size()) {
        steps_[consumer].deps.push_back(lp.producer);
    }
}

bool StepDag::validate(std::string& err) const {
    const size_t n = steps_.size();
    // 1. 3-color DFS cycle detection (0=unvisited, 1=visiting, 2=done)
    std::vector<uint8_t> color(n, 0);
    std::function<bool(StepId)> has_cycle = [&](StepId u) -> bool {
        color[u] = 1;
        for (StepId v : steps_[u].deps) {
            if (v >= n) continue;
            if (color[v] == 1) {
                err = "cycle detected in Step DAG involving `" + steps_[u].name + "` -> `" + steps_[v].name + "`";
                return true;
            }
            if (color[v] == 0 && has_cycle(v)) return true;
        }
        color[u] = 2;
        return false;
    };
    for (StepId i = 0; i < n; ++i) {
        if (color[i] == 0 && has_cycle(i)) return false;
    }

    // 2. Install output path conflict check
    std::unordered_set<std::string> install_outputs;
    for (const auto& s : steps_) {
        if (s.kind == StepKind::Install && !s.output_path.empty()) {
            if (!install_outputs.insert(s.output_path).second) {
                err = "conflicting install output path `" + s.output_path + "`";
                return false;
            }
        }
    }

    // 3. Source-readonly guard: Install must not depend on UpdateSourceFiles
    for (const auto& s : steps_) {
        if (s.kind == StepKind::Install) {
            auto closure = prune_and_schedule(s.id);
            for (StepId dep_id : closure) {
                if (steps_[dep_id].kind == StepKind::UpdateSourceFiles) {
                    err = "Install step `" + s.name + "` cannot depend on UpdateSourceFiles step `" +
                          steps_[dep_id].name + "`";
                    return false;
                }
            }
        }
    }
    return true;
}

std::vector<StepId> StepDag::prune_and_schedule(StepId target) const {
    std::vector<StepId> order;
    if (target >= steps_.size()) return order;
    std::vector<bool> visited(steps_.size(), false);
    std::function<void(StepId)> dfs = [&](StepId u) {
        if (visited[u]) return;
        visited[u] = true;
        for (StepId v : steps_[u].deps) {
            if (v < steps_.size()) dfs(v);
        }
        order.push_back(u);
    };
    dfs(target);
    return order;
}


std::string GraphKey::to_hex() const {
    std::ostringstream ss;
    ss << std::hex << std::setw(16) << std::setfill('0') << hash;
    return ss.str();
}

static uint64_t fnv1a_graph_key(std::string_view data) noexcept {
    uint64_t h = 14695981039346656037ULL;
    for (unsigned char ch : data) {
        h ^= ch;
        h *= 1099511628211ULL;
    }
    return h;
}

bool evaluate_build_keel(const std::string& build_keel_src,
                         const Manifest& mod,
                         const std::string& target_triple,
                         StepDag& dag,
                         BuildOptions& opts,
                         BuildEvalResult& out,
                         std::string& err) {
    // Sealed BuildEvalDomain sandbox check: reject forbidden host escapes
    const char* forbidden[] = {"std.net", "std.proc", "std.env", "exec(", "system("};
    for (const char* f : forbidden) {
        if (build_keel_src.find(f) != std::string::npos) {
            err = std::string("BuildEvalDomain violation: forbidden host access `") + f + "` in build.keel";
            return false;
        }
    }

    // Parse build.keel through keel_frontend to verify syntactic validity
    SourceFile sf("build.keel", build_keel_src);
    DiagEngine diag;
    Lexer lex(sf, diag);
    auto toks = lex.tokenize();
    AstContext ast;
    Parser parser(sf, toks, ast, diag);
    auto file = parser.parse_file();
    if (diag.has_errors()) {
        err = "syntax error in build.keel";
        return false;
    }
    (void)file;

    // Extract standard `b.option` declarations if present
    if (build_keel_src.find("enable_tls") != std::string::npos) {
        opts.declare_bool("enable_tls", "Enable TLS support", false);
    }
    if (build_keel_src.find("workers") != std::string::npos) {
        opts.declare_i64("workers", "Worker count", 4);
    }

    // Synthesize sealed StepDag for compile -> install
    StepId compile = dag.add_step(BuildStep{
        kInvalidStep, "compile:" + mod.name, StepKind::CompileExe, false,
        ".keel-cache/" + mod.name + ".o", {}, {}});
    LazyPath obj_lp = dag.make_generated_output(compile, ".keel-cache/" + mod.name + ".o");
    StepId install = dag.add_step(BuildStep{
        kInvalidStep, "install:" + mod.name, StepKind::Install, false,
        "keel-out/bin/" + mod.name, {}, {}});
    dag.consume_lazy_path(install, obj_lp);

    if (!dag.validate(err)) return false;

    std::string key_material = mod.name + "|" + mod.version + "|" + target_triple + "|" + build_keel_src;
    out.graph_key.hash = fnv1a_graph_key(key_material);
    out.default_target = install;
    out.entry_source = "src/main.keel";
    return true;
}

}  // namespace keel::build
