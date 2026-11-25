#pragma once

#include "keel/common/diag.hpp"
#include "keel/common/source.hpp"
#include "keel/frontend/ast.hpp"
#include "keel/sema/checker.hpp"

#include <memory>
#include <string>
#include <unordered_set>
#include <vector>

namespace keel::driver {

struct LoadedProgram {
    std::vector<std::unique_ptr<SourceFile>> sources;
    AstContext ast;
    FileAst merged_file;
    std::vector<std::string> loaded_paths;
    std::vector<sema::TraitImplHead> imported_impls;
};

// Recursively loads an entry `.keel` file and all local `import`ed modules in topological order.
// Detects cyclic imports (E0150) and missing local modules (E0151).
class ModuleLoader {
public:
    explicit ModuleLoader(DiagEngine& diag) : diag_(diag) {}

    [[nodiscard]] bool load(const std::string& entry_path, LoadedProgram& out);

private:
    DiagEngine& diag_;
    std::string root_dir_;
    std::unordered_set<std::string> visiting_;
    std::unordered_set<std::string> visited_;

    bool load_file(const std::string& path, LoadedProgram& out);
    std::string resolve_import_path(const std::string& current_file,
                                    const std::vector<std::string>& import_path) const;
};

}  // namespace keel::driver
