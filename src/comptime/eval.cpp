#include "keel/comptime/eval.hpp"
#include "annotation_pipeline.hpp"
#include "vm.hpp"
#include "recipes.hpp"

#include <cstdlib>
#include <limits>

namespace keel::comptime {
void ComptimeEngine::run_annotation_pipeline(FileAst& file) {
    Vm vm(ast_, diag_, cfg_);
    AnnotationPipeline(ast_, diag_, cfg_).run(file, [&](FileAst& active) {
        vm.index(active);
        vm.fold_constants(ast_);
    }, [&](ExprId id, const std::string& package) { return vm.fold(ast_, id, package); },
    [&](ExprId id, const std::string& package) { return vm.annotation_value(id, package); });
    if (!diag_.has_errors()) RecipeExpansion(ast_, diag_).run(file);
}

std::vector<std::string> ComptimeEngine::meta_fields(const FileAst& file, const std::string& struct_name) const {
    std::vector<std::string> out;
    for (auto did : file.decls) {
        const auto& d = ast_.decls.get(did.index);
        if (auto* s = std::get_if<StructDecl>(&d.kind)) {
            if (s->name == struct_name) {
                for (const auto& f : s->fields) out.push_back(f.name);
                return out;
            }
        }
    }
    return out;
}

ComptimeValue ComptimeEngine::eval_fn(const FileAst& file, const std::string& fn_name,
                                      const std::vector<ComptimeValue>& args) {
    Vm vm(ast_, diag_, cfg_);
    vm.index(file);
    return vm.run_function(fn_name, args);
}

bool ComptimeEngine::MetaBuilder::set_field(const std::string& name, std::string& err) {
    bool known = false;
    for (const auto& f : required_fields) {
        if (f == name) { known = true; break; }
    }
    if (!known) {
        err = "meta.builder[" + struct_name + "]: unknown field `" + name + "`";
        return false;
    }
    if (!initialized_fields.insert(name).second) {
        err = "meta.builder[" + struct_name + "]: duplicate initialization of field `" + name + "`";
        return false;
    }
    return true;
}

bool ComptimeEngine::MetaBuilder::finish(std::string& err) const {
    for (const auto& f : required_fields) {
        if (!initialized_fields.contains(f)) {
            err = "meta.builder[" + struct_name + "]: missing initialization for field `" + f + "`";
            return false;
        }
    }
    return true;
}

ComptimeEngine::MetaBuilder ComptimeEngine::make_builder(const FileAst& file,
                                                         const std::string& struct_name) const {
    MetaBuilder b;
    b.struct_name = struct_name;
    b.required_fields = meta_fields(file, struct_name);
    return b;
}

std::string ComptimeEngine::expand_derive_copy_from(const FileAst& file,
                                                    const std::string& struct_name) const {
    auto fields = meta_fields(file, struct_name);
    if (fields.empty()) return {};
    std::string out = "impl " + struct_name + " {\n    pub fn copy_from(self) " + struct_name + " {\n        return " + struct_name + " {\n";
    for (const auto& f : fields) {
        out += "            " + f + ": self." + f + ",\n";
    }
    out += "        }\n    }\n}\n";
    return out;
}

bool ComptimeEngine::validate_sql_identifier(std::string_view ident) noexcept {
    if (ident.empty()) return false;
    unsigned char first = static_cast<unsigned char>(ident[0]);
    if (!((first >= 'a' && first <= 'z') || (first >= 'A' && first <= 'Z') || first == '_')) return false;
    for (size_t i = 1; i < ident.size(); ++i) {
        unsigned char ch = static_cast<unsigned char>(ident[i]);
        bool ok = (ch >= 'a' && ch <= 'z') || (ch >= 'A' && ch <= 'Z') ||
                  (ch >= '0' && ch <= '9') || ch == '_';
        if (!ok) return false;
    }
    return true;
}

std::string ComptimeEngine::build_static_sql_select(const FileAst& file,
                                                    const std::string& struct_name,
                                                    std::string_view table_name,
                                                    std::string& err) const {
    if (!validate_sql_identifier(table_name)) {
        err = "invalid SQL table identifier `" + std::string(table_name) + "`";
        return {};
    }
    auto fields = meta_fields(file, struct_name);
    if (fields.empty()) {
        err = "struct `" + struct_name + "` has no fields for SQL projection";
        return {};
    }
    std::string sql = "SELECT ";
    for (size_t i = 0; i < fields.size(); ++i) {
        if (!validate_sql_identifier(fields[i])) {
            err = "invalid SQL column identifier `" + fields[i] + "`";
            return {};
        }
        if (i > 0) sql += ", ";
        sql += fields[i];
    }
    sql += " FROM " + std::string(table_name);
    return sql;
}

}  // namespace keel::comptime
