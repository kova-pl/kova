#include "keel/driver/loader.hpp"

#include "keel/codegen/kir_backend.h"
#include "keel/frontend/lexer.hpp"
#include "keel/frontend/parser.hpp"
#include "keel/sema/bmeta.hpp"

#include <filesystem>
#include <fstream>
#include <sstream>

namespace keel::driver {

namespace fs = std::filesystem;

bool ModuleLoader::load(const std::string& entry_path, LoadedProgram& out) {
    std::error_code ec;
    fs::path abs_entry = fs::weakly_canonical(fs::path(entry_path), ec);
    if (ec) abs_entry = fs::path(entry_path);
    root_dir_ = abs_entry.parent_path().string();
    return load_file(abs_entry.string(), out);
}

std::string ModuleLoader::resolve_import_path(const std::string& current_file,
                                              const std::vector<std::string>& import_path) const {
    if (import_path.empty()) return {};
    fs::path rel;
    for (const auto& part : import_path) rel /= part;
    if (import_path.front() == "std") {
        const fs::path source_root = keel_backend_source_root();
        for (const auto* extension : {".keel", ".bmeta"}) {
            const auto nested = rel / (import_path.back() + extension);
            for (auto dir = fs::path(current_file).parent_path(); !dir.empty(); dir = dir.parent_path()) {
                const auto candidate = dir / nested;
                if (fs::is_regular_file(candidate)) return fs::weakly_canonical(candidate).string();
                if (dir == dir.parent_path()) break;
            }
            if (fs::is_regular_file(nested)) return fs::weakly_canonical(nested).string();
            const auto bundled = source_root / nested;
            if (fs::is_regular_file(bundled)) return fs::weakly_canonical(bundled).string();
        }
        return {};
    }

    const std::vector<fs::path> candidates{
        fs::path(current_file).parent_path() / rel,
        fs::path(root_dir_) / rel,
        fs::path(root_dir_) / import_path.back(),
    };
    for (const auto* extension : {".keel", ".bmeta"}) {
        for (auto candidate : candidates) {
            candidate += extension;
            if (fs::is_regular_file(candidate)) return fs::weakly_canonical(candidate).string();
        }
    }

    return {};
}

bool ModuleLoader::load_file(const std::string& path, LoadedProgram& out) {
    if (visited_.contains(path)) return true;
    if (visiting_.contains(path)) {
        diag_.error("E0150", Span{0, 0}, "cyclic import detected involving `" + path + "`");
        return false;
    }

    std::ifstream ifs(path);
    if (!ifs) {
        diag_.error("E0151", Span{0, 0}, "cannot open source file `" + path + "`");
        return false;
    }
    std::ostringstream buf;
    buf << ifs.rdbuf();

    visiting_.insert(path);

    if (fs::path(path).extension() == ".bmeta") {
        sema::BmetaSummary summary;
        std::string error;
        const bool parsed = sema::BmetaReader::parse(buf.str(), summary, error);
        if (!parsed) {
            diag_.error("E0151", {}, path + ": " + error);
        } else {
            (void)sema::BmetaReader::import(summary, out.ast, out.merged_file, diag_);
            out.imported_impls.insert(out.imported_impls.end(), summary.impls.begin(), summary.impls.end());
        }
        visiting_.erase(path);
        visited_.insert(path);
        out.loaded_paths.push_back(path);
        return parsed && !diag_.has_errors();
    }

    auto src = std::make_unique<SourceFile>(path, buf.str());
    const SourceFile* src_ptr = src.get();
    out.sources.push_back(std::move(src));

    Lexer lexer(*src_ptr, diag_);
    auto tokens = lexer.tokenize();
    Parser parser(*src_ptr, tokens, out.ast, diag_);
    FileAst parsed = parser.parse_file();

    if (visiting_.size() == 1) {
        out.merged_file.package_path = parsed.package_path;
        out.merged_file.package_annotations = parsed.package_annotations;
    }

    if (!parsed.package_annotations.empty()) {
        std::string package;
        for (const auto& part : parsed.package_path) {
            if (!package.empty()) package += '.';
            package += part;
        }
        auto& target = out.merged_file.module_annotations[package];
        target.insert(target.end(), parsed.package_annotations.begin(), parsed.package_annotations.end());
    }

    // Recursively load imported modules before appending current file's decls (topological order)
    for (const auto& imp : parsed.imports) {
        if (imp.path.empty()) continue;
        std::string resolved = resolve_import_path(path, imp.path);
        if (resolved.empty()) {
            // Intrinsic modules may have no source package.
            if (imp.path == std::vector<std::string>{"std", "io"} ||
                imp.path == std::vector<std::string>{"std", "build"}) continue;
            std::string joined;
            for (size_t i = 0; i < imp.path.size(); ++i) {
                if (i > 0) joined += '.';
                joined += imp.path[i];
            }
            diag_.error("E0151", imp.span, "cannot resolve imported module `" + joined + "`");
            continue;
        }
        (void)load_file(resolved, out);
    }

    visiting_.erase(path);
    visited_.insert(path);
    out.loaded_paths.push_back(path);

    out.merged_file.decls.insert(out.merged_file.decls.end(), parsed.decls.begin(), parsed.decls.end());
    return !diag_.has_errors();
}

}  // namespace keel::driver
