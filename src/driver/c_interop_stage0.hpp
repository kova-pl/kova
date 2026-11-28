#pragma once

#include "c_interop.hpp"
#include "keel/driver/loader.hpp"

namespace keel::driver {

inline std::string CHeader::emit(const LoadedProgram& program, const sema::SemaResult& sema) {
    const auto package = package_name(program.merged_file);
    for (const auto id : program.merged_file.decls) {
        const auto& decl = program.ast.decls.get(id.index);
        if (decl.package_name != package) continue;
        if (!program.sources.empty() && program.locate(decl.span).source != program.sources.front().get()) continue;
        if (const auto* record = std::get_if<StructDecl>(&decl.kind);
            record && record->is_pub && sema::representation(program.ast, record->annotations) == "c") {
            const auto qualified = package.empty() ? record->name : package + "." + record->name;
            if (const auto type = sema.symbols.lookup_type(qualified)) add_record(*type);
        } else if (const auto* fn = std::get_if<FnDecl>(&decl.kind)) {
            add_export(program.ast, *fn, sema.symbols.lookup_fn(fn->name));
        } else if (const auto* impl = std::get_if<ImplDecl>(&decl.kind)) {
            for (const auto method : impl->methods) {
                const auto& fn = std::get<FnDecl>(program.ast.decls.get(method.index).kind);
                const auto binding = std::ranges::find(sema.mono_fns, &fn, &sema::MonoFnInstance::ast_fn);
                if (binding != sema.mono_fns.end())
                    add_export(program.ast, fn, sema.symbols.lookup_fn(binding->mangled_name));
            }
        }
    }

    return render();
}

inline void CHeader::add_export(const AstContext& ast, const FnDecl& fn, const sema::FnSymbol* signature) {
    const auto name = sema::export_name(ast, fn);
    if (name.empty() || !signature) return;
    std::vector<std::string> names;
    for (const auto& param : fn.params) names.push_back(param.name);
    add_export(name, signature->ret_type, signature->param_types, names);
}

}  // namespace keel::driver
