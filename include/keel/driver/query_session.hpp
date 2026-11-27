#pragma once

#include "keel/comptime/eval.hpp"
#include "keel/driver/loader.hpp"
#include "keel/sema/bmeta.hpp"
#include "keel/sema/query_engine.hpp"

namespace keel::driver {

struct SemanticQueryOptions {
    comptime::ComptimeConfig config;
    std::string target_triple;
    bool syntax_only = false;
    bool dump_ast = false;
    bool synthesize_tests = false;
    bool local_lints = false;
    ProjectImportContext project;
};

struct SemanticAnalysis {
    LoadedProgram program;
    DiagEngine diagnostics;
    std::optional<sema::SemaResult> semantics;
    std::string parsed_ast;

    [[nodiscard]] const sema::BmetaSummary* bmeta() const;

private:
    mutable std::once_flag bmeta_once_;
    mutable std::optional<sema::BmetaSummary> bmeta_;
};

// Keep a session alive across requests to reuse checked packages and metadata.
// A result owns its AST, including declarations referenced by SemaResult.
class SemanticQuerySession {
public:
    using Engine = sema::QueryEngine<SemanticAnalysis>;

    [[nodiscard]] Engine::Publication analyze(const std::string& entry, SemanticQueryOptions options = {},
                                               std::stop_token subscriber = {},
                                               const ModuleLoader::Overlay* overlay = nullptr);
    [[nodiscard]] std::shared_ptr<const Engine::Publication> latest() const { return engine_.latest(); }
    [[nodiscard]] sema::QueryStats stats() const { return engine_.stats(); }

private:
    Engine engine_{16};
};

}  // namespace keel::driver
