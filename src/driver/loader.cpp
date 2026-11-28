#include "keel/driver/loader.hpp"

#include "keel/codegen/kir_backend.h"
#include "keel/codegen/llvm_backend.hpp"
#include "keel/frontend/lexer.hpp"
#include "keel/sema/ffi_syntax.hpp"
#include "keel/sema/bmeta.hpp"

#include <filesystem>
#include <fstream>
#include <limits>
#include <sstream>

namespace keel::driver {

namespace fs = std::filesystem;

namespace {

template <typename Pool, typename Transform>
void relocate_new(Pool& pool, size_t first, Transform transform) {
    for (auto i = first; i < pool.size(); ++i) transform(pool.get(static_cast<uint32_t>(i)));
}

struct ProgramSpans {
    size_t types, exprs, stmts, decls, patterns;

    explicit ProgramSpans(const AstContext& ast)
        : types(ast.types.size()), exprs(ast.exprs.size()), stmts(ast.stmts.size()),
          decls(ast.decls.size()), patterns(ast.patterns.size()) {}

    void relocate(AstContext& ast, uint32_t base) const {
        if (base == 0) return;
        const auto span = [base](Span& value) { value.offset += base; };
        const auto members = [&](auto& items) {
            for (auto& item : items) {
                span(item.span);
                if constexpr (requires { item.annotations; }) {
                    for (auto& annotation : item.annotations) span(annotation.span);
                }
                if constexpr (requires { item.struct_fields; }) {
                    for (auto& field : item.struct_fields) {
                        span(field.span);
                        for (auto& annotation : field.annotations) span(annotation.span);
                    }
                }
            }
        };
        relocate_new(ast.types, types, [&](auto& node) { span(node.span); });
        relocate_new(ast.patterns, patterns, [&](auto& node) { span(node.span); });
        relocate_new(ast.exprs, exprs, [&](auto& node) {
            span(node.span);
            std::visit([&](auto& expr) {
                if constexpr (requires { expr.arms; }) members(expr.arms);
                if constexpr (requires { expr.holes; }) members(expr.holes);
            }, node.kind);
        });
        relocate_new(ast.stmts, stmts, [&](auto& node) {
            span(node.span);
            members(node.annotations);
        });
        relocate_new(ast.decls, decls, [&](auto& node) {
            span(node.span);
            if (node.generated_from) span(*node.generated_from);
            std::visit([&](auto& decl) {
                members(decl.annotations);
                if constexpr (requires { decl.type_params; }) members(decl.type_params);
                if constexpr (requires { decl.params; }) members(decl.params);
                if constexpr (requires { decl.fields; }) members(decl.fields);
                if constexpr (requires { decl.variants; }) members(decl.variants);
                if constexpr (requires { decl.associated_types; }) members(decl.associated_types);
            }, node.kind);
        });
    }
};

void append_file_diagnostics(DiagEngine& destination, const DiagEngine& local, uint32_t base) {
    for (const auto& diagnostic : local.diagnostics()) {
        const auto span = Span{diagnostic.span.offset + base, diagnostic.span.length};
        if (diagnostic.severity == Severity::Error)
            destination.error(diagnostic.code, span, diagnostic.message, diagnostic.hint);
        else if (diagnostic.severity == Severity::Warning)
            destination.warning(diagnostic.code, span, diagnostic.message, diagnostic.hint);
    }
}

}  // namespace

LoadedProgram::Location LoadedProgram::locate(Span span) const {
    if (sources.empty()) return {nullptr, span};
    const auto next = std::ranges::upper_bound(source_offsets, span.offset);
    const auto i = static_cast<size_t>(next - source_offsets.begin() - 1);
    const auto size = static_cast<uint32_t>(sources[i]->text().size());
    span.offset = std::min(span.offset - source_offsets[i], size);
    span.length = std::min(span.length, size - span.offset);
    return {sources[i].get(), span};
}

bool ModuleLoader::load(const std::string& entry_path, LoadedProgram& out) {
    source_directories_ = {};
    std::error_code ec;
    fs::path abs_entry = fs::weakly_canonical(fs::path(entry_path), ec);
    if (ec) abs_entry = fs::path(entry_path);
    root_dir_ = abs_entry.parent_path().string();
    if (project_.root.empty()) {
        for (auto dir = abs_entry.parent_path(); !dir.empty(); dir = dir.parent_path()) {
            if (fs::is_regular_file(dir / "keel.mod", ec)) {
                project_.root = dir.string();
                break;
            }
            if (dir == dir.parent_path()) break;
        }
    }
    return load_file(abs_entry.string(), out);
}

std::string ModuleLoader::resolve_import_path(const std::string& current_file,
                                              const std::vector<std::string>& import_path) const {
    if (import_path.empty()) return {};
    fs::path rel;
    for (const auto& part : import_path) rel /= part;
    const auto canonical = [](const fs::path& path) { return fs::weakly_canonical(fs::absolute(path)).string(); };
    const auto exists = [&](const fs::path& candidate) {
        return (source_directories_.may_contain(candidate.lexically_normal()) &&
                fs::is_regular_file(candidate)) ||
               (overlay_ && overlay_->contains(canonical(candidate)));
    };
    const bool extension_package = import_path.front() == "x" && import_path.size() > 1;
    const auto project_source = fs::path(project_.root) / "src";
    if (extension_package && project_.x_dependency) {
        for (const auto* extension : {".keel", ".bmeta"}) {
            for (const auto& candidate : {
                     project_source / (rel.string() + extension),
                     project_source / rel / (import_path.back() + extension)}) {
                if (exists(candidate)) return canonical(candidate);
            }
        }
    }
    if (import_path.front() == "std" || extension_package) {
        const fs::path source_root = keel_backend_source_root();
        const fs::path executable_dir = codegen::LlvmBackend::executable_directory();
        const fs::path installed_root = extension_package ? keel_backend_installed_root() : "";
        const auto resolve_ancestors = [&](fs::path dir, const fs::path& suffix) -> std::string {
            for (; !dir.empty(); dir = dir.parent_path()) {
                const auto candidate = dir / suffix;
                if (exists(candidate)) return canonical(candidate);
                if (dir == dir.parent_path()) break;
            }
            return {};
        };
        const auto resolve = [&](const fs::path& suffix) -> std::string {
            if (!installed_root.empty() && exists(installed_root / suffix))
                return canonical(installed_root / suffix);
            if (auto path = resolve_ancestors(fs::path(current_file).parent_path(), suffix); !path.empty())
                return path;
            if (extension_package && !project_.root.empty()) {
                if (auto path = resolve_ancestors(project_.root, suffix); !path.empty()) return path;
            } else if (exists(suffix)) {
                return canonical(suffix);
            }
            const auto installed = executable_dir.parent_path() / suffix;
            if (!extension_package && !executable_dir.empty() && exists(installed))
                return canonical(installed);
            const auto bundled = source_root / suffix;
            if (exists(bundled)) return canonical(bundled);
            return {};
        };
        for (const auto* extension : {".keel", ".bmeta"}) {
            if (auto path = resolve(rel / (import_path.back() + extension)); !path.empty())
                return path;
            if (extension_package) {
                if (auto path = resolve(rel.string() + extension); !path.empty())
                    return path;
            }
        }
        if (!extension_package) {
            for (const auto* extension : {".keel", ".bmeta"}) {
                if (auto path = resolve(rel.string() + extension); !path.empty())
                    return path;
            }
        }
        return {};
    }

    std::vector<fs::path> candidates{
        fs::path(current_file).parent_path() / rel,
        fs::path(root_dir_) / rel,
        fs::path(root_dir_) / import_path.back(),
    };
    if (!project_.root.empty()) {
        candidates.push_back(project_source / rel);
        candidates.push_back(project_source / import_path.back());
    }
    for (const auto* extension : {".keel", ".bmeta"}) {
        for (auto candidate : candidates) {
            candidate += extension;
            if (exists(candidate)) return canonical(candidate);
        }
    }

    return {};
}

bool ModuleLoader::load_file(const std::string& path, LoadedProgram& out, Span imported_at) {
    if (subscriber_.stop_requested()) return false;
    if (visited_.contains(path)) return true;
    if (visiting_.contains(path)) {
        diag_.error("E0150", imported_at, "cyclic import detected involving `" + path + "`");
        return false;
    }

    std::string contents;
    if (const auto open = overlay_ ? overlay_->find(path) : Overlay::const_iterator{};
        overlay_ && open != overlay_->end()) {
        contents = open->second;
    } else {
        std::ifstream ifs(path, std::ios::binary);
        if (!ifs) {
            diag_.error("E0151", imported_at, "cannot open source file `" + path + "`");
            return false;
        }
        std::ostringstream buf;
        buf << ifs.rdbuf();
        if (ifs.bad()) {
            diag_.error("E0151", imported_at, "cannot read source file `" + path + "`");
            return false;
        }
        contents = std::move(buf).str();
    }
    const uint64_t next_offset = out.sources.empty() ? 0 :
        uint64_t{out.source_offsets.back()} + out.sources.back()->text().size() + 1;
    if (next_offset + contents.size() > std::numeric_limits<uint32_t>::max()) {
        diag_.error("E0151", imported_at, "program exceeds the source span limit");
        return false;
    }
    const auto base = static_cast<uint32_t>(next_offset);
    out.source_offsets.push_back(base);
    out.sources.push_back(std::make_unique<SourceFile>(path, std::move(contents)));
    const auto& source = *out.sources.back();
    const ProgramSpans spans(out.ast);
    DiagEngine local;

    visiting_.insert(path);

    if (fs::path(path).extension() == ".bmeta") {
        sema::BmetaSummary summary;
        std::string error;
        const bool parsed = sema::BmetaReader::parse(source.text(), summary, error);
        if (!parsed) {
            local.error("E0151", {}, std::move(error));
        } else {
            (void)sema::BmetaReader::import(summary, out.ast, out.merged_file, local);
            out.imported_impls.insert(out.imported_impls.end(), summary.impls.begin(), summary.impls.end());
        }
        spans.relocate(out.ast, base);
        append_file_diagnostics(diag_, local, base);
        visiting_.erase(path);
        visited_.insert(path);
        out.loaded_paths.push_back(path);
        return parsed && !diag_.has_errors();
    }

    Lexer lexer(source, local);
    auto tokens = lexer.tokenize();
    FileAst parsed = sema::parse_ffi_file(source, std::move(tokens), out.ast, local);
    spans.relocate(out.ast, base);
    append_file_diagnostics(diag_, local, base);
    for (auto& annotation : parsed.package_annotations) annotation.span.offset += base;
    for (auto& import : parsed.imports) import.span.offset += base;

    if (visiting_.size() == 1) {
        out.merged_file.package_path = parsed.package_path;
        out.merged_file.package_annotations = parsed.package_annotations;
        out.merged_file.module_docs = std::move(parsed.module_docs);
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
        if (subscriber_.stop_requested()) return false;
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
        (void)load_file(resolved, out, imp.span);
    }

    visiting_.erase(path);
    visited_.insert(path);
    out.loaded_paths.push_back(path);

    out.merged_file.decls.insert(out.merged_file.decls.end(), parsed.decls.begin(), parsed.decls.end());
    return !diag_.has_errors();
}

}  // namespace keel::driver
