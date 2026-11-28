#pragma once

#include "c_bindgen.hpp"

#include "keel/ir/ir.hpp"

namespace keel { struct AstContext; struct FnDecl; }
namespace keel::sema { struct FnSymbol; struct SemaResult; }

namespace keel::driver {

struct LoadedProgram;

class CHeader {
public:
    explicit CHeader(const sema::TypePool& types) : types_(types) {}

    std::string emit(const ir::IrModule& module) {
        for (const auto type : module.struct_types) {
            if (const auto* layout = record(type); layout && layout->is_repr_c) add_record(type);
        }
        for (const auto& fn : module.functions) {
            if (fn.export_symbol.empty()) continue;
            std::vector<sema::SemTypeId> types;
            std::vector<std::string> names;
            for (const auto& param : fn.params) {
                types.push_back(param.type);
                // KIR deserialization appends a binding ID after the source name.
                names.push_back(param.name.substr(0, param.name.rfind('.')));
            }
            add_export(fn.export_symbol, fn.ret_type, types, names);
        }
        return render();
    }

    std::string emit(const LoadedProgram& program, const sema::SemaResult& sema);

private:
    void add_export(const AstContext& ast, const FnDecl& fn, const sema::FnSymbol* signature);

    std::string render() const {
        std::ostringstream out;
        out << "#pragma once\n\n#include <stdbool.h>\n#include <stddef.h>\n#include <stdint.h>\n";
        if (!records_.empty()) out << '\n';
        for (const auto& [name, id] : records_) out << "typedef struct " << name << ' ' << name << ";\n";
        for (const auto& definition : definitions_) out << '\n' << definition;
        if (!exports_.empty()) out << '\n';
        for (const auto& [name, prototype] : exports_) {
            if (records_.contains(name)) throw std::runtime_error("C name collision: " + name);
            out << prototype << '\n';
        }
        return out.str();
    }

    const sema::TypePool& types_;
    std::map<std::string, sema::SemTypeId> records_;
    std::set<sema::SemTypeId> defined_;
    std::vector<std::string> definitions_;
    std::map<std::string, std::string> exports_;

    static void validate_name(std::string_view name) {
        if (!c_identifier(name)) throw std::runtime_error("invalid C identifier: " + std::string(name));
    }

    const sema::StructTypeSem* record(sema::SemTypeId type) const {
        return std::get_if<sema::StructTypeSem>(&types_.get(type).kind);
    }

    size_t natural_alignment(sema::SemTypeId type) const {
        const auto& types = types_;
        if (const auto* array = types.fixed_array(type)) return natural_alignment(array->element);
        if (const auto* layout = record(type)) {
            size_t alignment = layout->alignment;
            for (const auto& field : layout->fields) {
                alignment = std::max({alignment, size_t{field.alignment}, natural_alignment(field.type)});
            }
            return alignment;
        }
        if (types.raw_pointer(type) || type == types.string_type()) return alignof(void*);
        if (type == types.f64_type()) return alignof(double);
        if (type == types.f32_type()) return alignof(float);
        if (type == types.bool_type()) return alignof(bool);
        if (type == types.usize_type() || type == types.isize_type()) return alignof(size_t);
        if (type == types.char_type()) return alignof(uint32_t);
        switch (types.int_bit_width(type)) {
            case 64: return alignof(uint64_t);
            case 32: return alignof(uint32_t);
            case 16: return alignof(uint16_t);
            default: return 1;
        }
    }

    void declare_record(sema::SemTypeId type) {
        const auto& name = record(type)->name;
        validate_name(name);
        const auto [entry, inserted] = records_.try_emplace(name, type);
        if (!inserted && entry->second != type) throw std::runtime_error("C type name collision: " + name);
    }

    void add_record(sema::SemTypeId type) {
        declare_record(type);
        if (!defined_.insert(type).second) return;
        const auto& layout = *record(type);
        std::ostringstream out;
        out << "struct " << layout.name << " {\n";
        bool first = true;
        for (const auto& field : layout.fields) {
            validate_name(field.name);
            out << "    ";
            auto alignment = field.alignment;
            if (first) alignment = std::max(alignment, layout.alignment);
            if (alignment > 1 && alignment >= natural_alignment(field.type)) out << "_Alignas(" << alignment << ") ";
            out << declaration(field.type, field.name) << ";\n";
            first = false;
        }
        out << "};\n";
        definitions_.push_back(out.str());
    }

    std::string declaration(sema::SemTypeId type, std::string name, bool read_only = false,
                            bool indirect = false) {
        const auto& types = types_;
        if (const auto* pointer = types.raw_pointer(type)) {
            name = (read_only ? "* const " : "*") + name;
            if (types.fixed_array(pointer->pointee)) name = "(" + name + ")";
            return declaration(pointer->pointee, std::move(name), !pointer->is_mut, true);
        }
        if (const auto* array = types.fixed_array(type)) {
            return declaration(array->element, name + "[" + std::to_string(array->length) + "]", read_only);
        }
        if (type == types.string_type()) return std::string(read_only ? "const char * const " : "const char *") + name;
        std::string base;
        if (const auto* aggregate = record(type)) {
            if (indirect) declare_record(type);
            else add_record(type);
            base = aggregate->name;
        } else {
            const auto spelling = types.to_string(type);
            const auto found = std::ranges::find(c_scalars, spelling, &CTypeSpelling::second);
            if (found != std::end(c_scalars)) base = found->first;
            else if (type == types.char_type()) base = "uint32_t";
            else if (indirect) base = "void";
            else throw std::runtime_error("no C11 declarator for " + spelling);
        }
        return (read_only ? "const " : "") + base + (name.empty() ? "" : " " + name);
    }

    void add_export(const std::string& name, sema::SemTypeId result,
                    const std::vector<sema::SemTypeId>& types,
                    const std::vector<std::string>& names) {
        validate_name(name);
        for (const auto type : types) (void)declaration(type, {});
        std::string params;
        for (size_t i = 0; i < types.size(); ++i) {
            if (i) params += ", ";
            const auto& argument = names[i];
            params += declaration(types[i], c_identifier(argument) && !records_.contains(argument) ? argument : "");
        }
        if (params.empty()) params = "void";
        exports_.emplace(name, declaration(result, name + "(" + params + ")") + ";");
    }
};

}  // namespace keel::driver
