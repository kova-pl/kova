#pragma once

#include "keel/common/diag.hpp"
#include "keel/build/global_cache.hpp"
#include "keel/common/source.hpp"
#include "keel/driver/project_import_context.hpp"
#include "keel/frontend/ast.hpp"
#include "keel/sema/checker.hpp"

#include <memory>
#include <stop_token>
#include <string>
#include <unordered_map>
#include <unordered_set>
#include <vector>

namespace keel::driver {

inline std::string package_name(const FileAst& file) {
    std::string result;
    for (const auto& part : file.package_path) {
        if (!result.empty()) result += '.';
        result += part;
    }
    return result;
}

struct LoadedProgram {
    std::vector<std::unique_ptr<const SourceFile>> sources;
    std::vector<uint32_t> source_offsets;
    AstContext ast;
    FileAst merged_file;
    std::vector<std::string> loaded_paths;
    std::vector<sema::TraitImplHead> imported_impls;

    struct Location {
        const SourceFile* source;
        Span span;
    };
    [[nodiscard]] Location locate(Span span) const;
};

// Recursively loads an entry `.keel` file and all local `import`ed modules in topological order.
// Detects cyclic imports (E0150) and missing local modules (E0151).
class ModuleLoader {
public:
    using Overlay = std::unordered_map<std::string, std::string>;

    explicit ModuleLoader(DiagEngine& diag, std::stop_token subscriber = {},
                          const Overlay* overlay = nullptr, ProjectImportContext project = {})
        : diag_(diag), subscriber_(subscriber), overlay_(overlay), project_(std::move(project)) {}

    [[nodiscard]] bool load(const std::string& entry_path, LoadedProgram& out);

private:
    DiagEngine& diag_;
    std::stop_token subscriber_;
    const Overlay* overlay_;
    ProjectImportContext project_;
    std::string root_dir_;
    mutable build::WorkspaceDirectoryIndex source_directories_;
    std::unordered_set<std::string> visiting_;
    std::unordered_set<std::string> visited_;

    bool load_file(const std::string& path, LoadedProgram& out, Span imported_at = {});
    std::string resolve_import_path(const std::string& current_file,
                                    const std::vector<std::string>& import_path) const;
};

}  // namespace keel::driver
