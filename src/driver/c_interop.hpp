#pragma once

#include "keel/driver/loader.hpp"
#include "keel/ir/ir.hpp"

#include <bit>
#include <charconv>
#include <filesystem>
#include <fstream>
#include <map>
#include <set>
#include <sstream>
#include <stdexcept>

namespace keel::driver {

inline bool identifier_start(char c) {
    return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || c == '_';
}

inline bool identifier_continue(char c) {
    return identifier_start(c) || (c >= '0' && c <= '9');
}

inline bool c_identifier(std::string_view name) {
    static const std::set<std::string_view> reserved = {
        "_Alignas", "_Alignof", "_Atomic", "_Bool", "_Complex", "_Generic", "_Imaginary",
        "_Noreturn", "_Static_assert", "_Thread_local", "auto", "bool", "break", "case", "char",
        "const", "continue", "default", "do", "double", "else", "enum", "extern", "false",
        "float", "for", "goto", "if", "inline", "int", "long", "register", "restrict",
        "return", "short", "signed", "sizeof", "static", "struct", "switch", "true", "typedef",
        "union", "unsigned", "void", "volatile", "while",
    };
    return !name.empty() && identifier_start(name.front()) &&
        std::ranges::all_of(name, identifier_continue) && !reserved.contains(name);
}

using CTypeSpelling = std::pair<std::string_view, std::string_view>;

inline constexpr CTypeSpelling c_scalars[] = {
    {"int8_t", "i8"}, {"int16_t", "i16"}, {"int32_t", "i32"}, {"int64_t", "i64"},
    {"uint8_t", "u8"}, {"uint16_t", "u16"}, {"uint32_t", "u32"}, {"uint64_t", "u64"},
    {"intptr_t", "isize"}, {"size_t", "usize"}, {"float", "f32"}, {"double", "f64"},
    {"bool", "bool"}, {"void", "void"},
};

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

    std::string emit(const LoadedProgram& program, const sema::SemaResult& sema) {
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

private:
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

    void add_export(const AstContext& ast, const FnDecl& fn, const sema::FnSymbol* signature) {
        const auto name = sema::export_name(ast, fn);
        if (name.empty() || !signature) return;
        std::vector<std::string> names;
        for (const auto& param : fn.params) names.push_back(param.name);
        add_export(name, signature->ret_type, signature->param_types, names);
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

class CBindings {
public:
    explicit CBindings(const SourceFile& file) : file_(file) { tokenize(); }

    std::string emit() {
        while (!peek().text.empty()) {
            if (take("typedef")) parse_record();
            else if (peek().text == "struct" && peek(2).text == "{") parse_record(false);
            else parse_function();
        }

        std::ostringstream out;
        for (const auto& record : records_) {
            out << "@repr(.c)\npub struct " << keel_name(record.name) << " {\n";
            for (const auto& field : record.fields) {
                out << "    ";
                if (field.alignment > 1) out << "@align(" << field.alignment << ") ";
                out << "pub " << keel_name(field.declarator.name) << ": " << type(field) << '\n';
            }
            out << "}\n\n";
        }
        for (const auto& fn : functions_) {
            out << "pub extern \"c\" fn " << keel_name(fn.result.declarator.name) << '(';
            std::set<std::string_view> used;
            for (const auto& arg : fn.args) {
                if (!arg.declarator.name.text.empty()) used.insert(arg.declarator.name.text);
            }
            for (size_t i = 0; i < fn.args.size(); ++i) {
                if (i) out << ", ";
                const auto& arg = fn.args[i];
                auto name = std::string(arg.declarator.name.text);
                if (name.empty()) {
                    name = "arg" + std::to_string(i);
                    while (used.contains(name)) name += '_';
                } else {
                    name = keel_name(arg.declarator.name);
                }
                out << name << ": " << type(arg);
            }
            out << ") -> " << type(fn.result) << '\n';
        }
        return out.str();
    }

private:
    struct Lexeme { std::string_view text; uint32_t offset = 0; };
    struct Layer {
        enum Kind { Pointer, Array } kind;
        bool read_only = false;
        uint64_t count = 0;
    };
    struct Declarator { Lexeme name; std::vector<Layer> layers; bool parenthesized = false; };
    struct Base { Lexeme name; bool read_only = false; bool tagged = false; };
    struct Typed {
        Base base;
        Declarator declarator;
        unsigned alignment = 0;
    };
    struct Record { Lexeme name; std::vector<Typed> fields; };
    struct Function { Typed result; std::vector<Typed> args; };

    const SourceFile& file_;
    std::vector<Lexeme> tokens_;
    size_t pos_ = 0;
    std::vector<Record> records_;
    std::vector<Function> functions_;
    std::map<std::string_view, Lexeme> tags_;
    std::set<std::string_view> aliases_;
    std::set<std::string_view> defined_;

    [[noreturn]] void fail(Lexeme at, const std::string& message) const {
        const auto lc = file_.line_col(at.offset);
        throw std::runtime_error(file_.path() + ":" + std::to_string(lc.line) + ":" +
                                 std::to_string(lc.col) + ": " + message);
    }

    void tokenize() {
        const auto source = file_.text();
        for (size_t pos = 0; pos < source.size();) {
            const auto c = source[pos];
            if (c == ' ' || c == '\t' || c == '\r' || c == '\n') {
                ++pos;
                continue;
            }
            if (source.substr(pos, 2) == "//" || c == '#') {
                const auto end = source.find('\n', pos + 1);
                pos = end == std::string_view::npos ? source.size() : end;
                continue;
            }
            if (source.substr(pos, 2) == "/*") {
                const auto end = source.find("*/", pos + 2);
                if (end == std::string_view::npos) fail({{}, static_cast<uint32_t>(pos)}, "unclosed C comment");
                pos = end + 2;
                continue;
            }
            const auto start = pos++;
            if (identifier_continue(c)) {
                while (pos < source.size() && identifier_continue(source[pos])) ++pos;
            }
            tokens_.push_back({source.substr(start, pos - start), static_cast<uint32_t>(start)});
        }
        tokens_.push_back({{}, static_cast<uint32_t>(source.size())});
    }

    Lexeme peek(size_t lookahead = 0) const { return tokens_[std::min(pos_ + lookahead, tokens_.size() - 1)]; }

    bool take(std::string_view text) {
        if (peek().text != text) return false;
        ++pos_;
        return true;
    }

    void expect(std::string_view text) {
        if (!take(text)) fail(peek(), "expected C token '" + std::string(text) + "'");
    }

    Lexeme name() {
        const auto token = peek();
        if (!c_identifier(token.text)) fail(token, "expected a C identifier");
        ++pos_;
        return token;
    }

    std::string keel_name(Lexeme token) const {
        if (token.text == "_" || lookup_keyword(token.text) != TokenKind::Ident)
            fail(token, "name cannot be represented as a Keel identifier: " + std::string(token.text));
        return std::string(token.text);
    }

    Base base() {
        Base result;
        result.read_only = take("const");
        result.tagged = take("struct");
        result.name = peek();
        if (result.name.text.empty() || !identifier_start(result.name.text.front())) fail(peek(), "expected C type");
        ++pos_;
        result.read_only |= take("const");
        return result;
    }

    uint64_t positive_integer() {
        const auto token = peek();
        uint64_t value = 0;
        const auto end = token.text.data() + token.text.size();
        const auto parsed = std::from_chars(token.text.data(), end, value);
        if (parsed.ec != std::errc{} || parsed.ptr != end || value == 0)
            fail(token, "expected a positive decimal integer");
        ++pos_;
        return value;
    }

    Declarator declarator(bool optional = false) {
        std::vector<Layer> pointers;
        while (take("*")) pointers.push_back({Layer::Pointer, take("const")});
        Declarator result;
        if (take("(")) {
            result = declarator(optional);
            expect(")");
            result.parenthesized = true;
        } else if (c_identifier(peek().text)) {
            result.name = name();
        } else if (!optional) {
            fail(peek(), "expected a C declarator");
        }
        while (take("[")) {
            const auto count = positive_integer();
            expect("]");
            result.layers.push_back({Layer::Array, false, count});
        }
        result.layers.insert(result.layers.end(), pointers.rbegin(), pointers.rend());
        return result;
    }

    void parse_record(bool alias = true) {
        expect("struct");
        Lexeme tag;
        if (peek().text != "{") tag = name();
        if (!take("{")) {
            if (!alias) fail(peek(), "expected a struct definition");
            const auto type_name = name();
            expect(";");
            tags_[tag.text] = type_name;
            aliases_.insert(type_name.text);
            return;
        }
        Record record;
        while (!take("}")) {
            unsigned alignment = 0;
            if (take("_Alignas")) {
                expect("(");
                const auto at = peek();
                const auto value = positive_integer();
                if (value > 4096 || !std::has_single_bit(value))
                    fail(at, "alignment must be a power of two in 1..4096");
                alignment = static_cast<unsigned>(value);
                expect(")");
            }
            const auto field_base = base();
            do { record.fields.push_back({field_base, declarator(), alignment}); } while (take(","));
            expect(";");
        }
        record.name = alias ? name() : tag;
        expect(";");
        if (record.fields.empty()) fail(record.name, "C11 structs must have at least one field");
        if (!defined_.insert(record.name.text).second) fail(record.name, "duplicate C struct definition");
        if (!tag.text.empty()) tags_[tag.text] = record.name;
        aliases_.insert(record.name.text);
        records_.push_back(std::move(record));
    }

    void parse_function() {
        (void)take("extern");
        auto result = Typed{base(), declarator()};
        if (result.declarator.parenthesized) fail(result.declarator.name, "unsupported C function declarator");
        expect("(");
        Function fn{std::move(result), {}};
        if (peek().text == "void" && peek(1).text == ")") ++pos_;
        if (peek().text != ")") {
            do {
                auto arg = Typed{base(), declarator(true)};
                if (!arg.declarator.layers.empty() && arg.declarator.layers.front().kind == Layer::Array)
                    arg.declarator.layers.front() = {Layer::Pointer};
                fn.args.push_back(std::move(arg));
            } while (take(","));
        }
        expect(")");
        expect(";");
        if (!fn.result.declarator.layers.empty() && fn.result.declarator.layers.front().kind == Layer::Array)
            fail(fn.result.declarator.name, "C functions cannot return arrays");
        if (std::ranges::none_of(functions_, [&](const auto& old) {
                return old.result.declarator.name.text == fn.result.declarator.name.text;
            })) functions_.push_back(std::move(fn));
        else fail(fn.result.declarator.name, "duplicate C function prototype");
    }

    std::string type(const Typed& value, size_t index = 0, bool indirect = false) const {
        const auto& layers = value.declarator.layers;
        auto base = value.base.name;
        if (index < layers.size()) {
            if (const auto& layer = layers[index]; layer.kind == Layer::Array)
                return "[" + std::to_string(layer.count) + "]" + type(value, index + 1);
            if (index + 1 == layers.size() && base.text == "char" && value.base.read_only && !value.base.tagged)
                return "String";
            auto pointee = index + 1;
            while (pointee < layers.size() && layers[pointee].kind == Layer::Array) ++pointee;
            const bool read_only = pointee == layers.size() ? value.base.read_only : layers[pointee].read_only;
            return std::string(read_only ? "*" : "*mut ") + type(value, index + 1, true);
        }
        if (value.base.tagged) {
            const auto tag = tags_.find(base.text);
            if (tag == tags_.end()) {
                if (indirect) return "void";
                fail(base, "missing C struct definition");
            }
            base = tag->second;
        } else {
            const auto found = std::ranges::find(c_scalars, base.text, &CTypeSpelling::first);
            if (found != std::end(c_scalars)) {
                if (base.text == "void" && !indirect && !value.declarator.layers.empty())
                    fail(base, "void is not a C array element");
                return std::string(found->second);
            }
            if (base.text == "char") return "u8";
            if (base.text == "_Bool") return "bool";
            if (base.text == "int") return "i32";
            if (!aliases_.contains(base.text)) fail(base, "unsupported C type: " + std::string(base.text));
        }
        if (defined_.contains(base.text)) return keel_name(base);
        if (indirect) return "void";
        fail(base, "missing C struct definition");
    }
};

inline void write_interop_output(const std::filesystem::path& path, std::string_view content) {
    namespace fs = std::filesystem;
    // A sibling directory reserves a unique temporary path on the same filesystem.
    fs::path temporary;
    for (unsigned suffix = 0;; ++suffix) {
        temporary = path.string() + ".tmp." + std::to_string(suffix);
        if (fs::create_directory(temporary)) break;
    }
    struct Cleanup {
        fs::path path;
        ~Cleanup() { std::error_code ignored; fs::remove_all(path, ignored); }
    } cleanup{temporary};
    const auto staged = temporary / "output";
    std::ofstream out(staged, std::ios::binary);
    out << content;
    out.close();
    if (!out) throw std::runtime_error("cannot write " + path.string());
    fs::rename(staged, path);
}

}  // namespace keel::driver
