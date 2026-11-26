#pragma once

#include "keel/driver/loader.hpp"
#include "keel/sema/bmeta.hpp"

#include <ostream>
#include <sstream>
#include <tuple>

namespace keel::driver {

inline std::string json_string(std::string_view value) {
    constexpr char hex[] = "0123456789abcdef";
    std::string result = "\"";
    for (unsigned char ch : value) {
        if (ch == '"' || ch == '\\') {
            result += '\\';
            result += static_cast<char>(ch);
        } else if (ch < 32) {
            result += "\\u00";
            result += hex[ch >> 4];
            result += hex[ch & 15];
        } else {
            result += static_cast<char>(ch);
        }
    }
    return result + '"';
}

inline std::string_view severity_name(Severity severity) {
    switch (severity) {
        case Severity::Error: return "error";
        case Severity::Warning: return "warning";
        case Severity::Note: return "note";
    }
    return "error";
}

inline void emit_diagnostic_array(const LoadedProgram& program, const SourceFile& fallback,
                                  const DiagEngine& diagnostics, std::ostream& out, bool sort = false) {
    struct Entry {
        const Diagnostic* diagnostic;
        const SourceFile* source;
        Span span;
    };
    std::vector<Entry> entries;
    for (const auto& diagnostic : diagnostics.diagnostics()) {
        const auto location = program.locate(diagnostic.span);
        entries.push_back({&diagnostic, location.source ? location.source : &fallback, location.span});
    }
    if (sort) {
        std::ranges::sort(entries, {}, [](const auto& entry) {
            return std::tie(entry.source->path(), entry.span.offset, entry.span.length,
                            entry.diagnostic->code, entry.diagnostic->severity, entry.diagnostic->message,
                            entry.diagnostic->hint);
        });
    }

    out << '[';
    bool first = true;
    for (const auto& entry : entries) {
        const auto start = entry.source->line_col(entry.span.offset);
        const auto end = entry.source->line_col(entry.span.end());
        const auto& diagnostic = *entry.diagnostic;
        if (!first) out << ',';
        first = false;
        out << "\n    {\"code\": " << json_string(diagnostic.code)
            << ", \"severity\": " << json_string(severity_name(diagnostic.severity))
            << ", \"file\": " << json_string(entry.source->path()) << ", \"line\": " << start.line
            << ", \"col\": " << start.col << ", \"end_line\": " << end.line << ", \"end_col\": " << end.col
            << ", \"message\": " << json_string(diagnostic.message);
        if (!diagnostic.hint.empty()) out << ", \"hint\": " << json_string(diagnostic.hint);
        out << '}';
    }
    out << "\n  ]";
}

inline void emit_diagnostics(const LoadedProgram& program, const SourceFile& fallback,
                             const DiagEngine& diagnostics, bool json, std::ostream& out) {
    if (json) {
        out << "{\n  \"file\": " << json_string(fallback.path())
            << ",\n  \"error_count\": " << diagnostics.error_count() << ",\n  \"diagnostics\": ";
        emit_diagnostic_array(program, fallback, diagnostics, out);
        out << "\n}\n";
        return;
    }
    for (const auto& diagnostic : diagnostics.diagnostics()) {
        const auto location = program.locate(diagnostic.span);
        const auto& source = location.source ? *location.source : fallback;
        DiagEngine local;
        if (diagnostic.severity == Severity::Error)
            local.error(diagnostic.code, location.span, diagnostic.message, diagnostic.hint);
        else if (diagnostic.severity == Severity::Warning)
            local.warning(diagnostic.code, location.span, diagnostic.message, diagnostic.hint);
        local.emit_human(source, out);
    }
}

struct ToolSymbol {
    std::string kind;
    std::string name;
    std::string type;
    std::string signature;
    std::string doc;
    Span span;
    bool is_pub = false;
    uint8_t effects = 0;
    sema::LifecycleAnnotations lifecycle;
    std::vector<ToolSymbol> members;
};

inline std::string strip_doc_prefix(std::string_view comment) {
    std::string result;
    while (!comment.empty()) {
        auto line = comment.substr(0, comment.find('\n'));
        if (line.starts_with("//!") || line.starts_with("///")) line.remove_prefix(3);
        if (line.starts_with(' ')) line.remove_prefix(1);
        if (line.ends_with('\r')) line.remove_suffix(1);
        result += line;
        const auto newline = comment.find('\n');
        if (newline == std::string_view::npos) break;
        result += '\n';
        comment.remove_prefix(newline + 1);
    }
    return result;
}

class SemanticTooling {
public:
    SemanticTooling(const LoadedProgram& program, const sema::SemaResult* sema, const SourceFile& primary)
        : program_(program), sema_(sema), primary_(primary), package_(package_name(program.merged_file)) {
        for (const auto& comment : program.merged_file.module_docs) {
            if (!package_doc_.empty()) package_doc_ += '\n';
            package_doc_ += strip_doc_prefix(comment);
        }
        for (const auto id : program.merged_file.decls) {
            const auto& decl = program.ast.decls.get(id.index);
            const auto location = program.locate(decl.span);
            if (decl.package_name != package_ || (location.source && location.source != &primary_)) continue;
            if (auto symbol = describe(decl)) symbols_.push_back(std::move(*symbol));
        }
        std::ranges::sort(symbols_, {}, [](const auto& symbol) {
            return std::tie(symbol.name, symbol.kind, symbol.span.offset);
        });
    }

    void doc(std::ostream& out, bool json) const {
        if (json) {
            out << "{\"schema_major\":1,\"schema_minor\":0,\"kind\":\"bdoc\",\"payload\":{";
            write_symbols(out, true);
            out << "}}\n";
            return;
        }
        out << "# " << (package_.empty() ? primary_.path().substr(primary_.path().find_last_of("/\\") + 1) :
                                           package_) << "\n\n";
        if (!package_doc_.empty()) out << package_doc_ << "\n\n";
        for (const auto& symbol : symbols_) {
            if (!symbol.is_pub) continue;
            out << "## " << symbol.name << "\n\n```keel\n";
            for (const auto effect : effects(symbol.effects)) out << '@' << effect << '\n';
            out << symbol.signature << "\n```\n\n";
            if (!symbol.doc.empty()) out << symbol.doc << "\n\n";
            if (const auto& deprecated = symbol.lifecycle.deprecated) {
                out << "**Deprecated";
                if (deprecated->since) out << " since " << *deprecated->since;
                out << ".**";
                if (deprecated->note) out << ' ' << *deprecated->note;
                if (deprecated->replacement) out << " Use `" << *deprecated->replacement << "`.";
                out << "\n\n";
            }
            for (const auto& member : symbol.members) {
                if (member.is_pub) {
                    out << "- `" << member.signature << '`';
                    if (!member.doc.empty()) out << " — " << member.doc;
                    out << '\n';
                }
            }
            if (!symbol.members.empty()) out << '\n';
        }
    }

    std::optional<ToolSymbol> hover_symbol(std::string_view name) const {
        const auto local = std::ranges::find(symbols_, name, &ToolSymbol::name);
        if (local != symbols_.end()) return *local;
        for (const auto id : program_.merged_file.decls) {
            if (auto symbol = describe(program_.ast.decls.get(id.index));
                symbol && symbol->is_pub && symbol->name == name) return symbol;
        }
        return std::nullopt;
    }

    void inspect(std::ostream& out, const DiagEngine& diagnostics, std::string_view snapshot_id) const {
        out << "{\"schema_major\":1,\"schema_minor\":0,\"kind\":\"inspect\",\"snapshot_id\":"
            << json_string(snapshot_id) << ",\"payload\":{";
        write_symbols(out, false);
        out << ",\"context_keys\":[";
        bool first = true;
        if (sema_) {
            const std::map<std::string, sema::SemTypeId> keys(sema_->global_keys.begin(), sema_->global_keys.end());
            for (const auto& [name, type] : keys) {
                const auto* key = sema_->types.key(type);
                if (!key) continue;
                if (!first) out << ',';
                first = false;
                out << "{\"name\":" << json_string(name) << ",\"id\":" << json_string(std::to_string(key->nominal_id))
                    << ",\"type\":" << json_string(sema::spell_type(sema_->types, key->payload)) << '}';
            }
        }
        out << "],\"diagnostics\":";
        emit_diagnostic_array(program_, primary_, diagnostics, out, true);
        out << "}}\n";
    }

private:
    const LoadedProgram& program_;
    const sema::SemaResult* sema_;
    const SourceFile& primary_;
    std::string package_;
    std::string package_doc_;
    std::vector<ToolSymbol> symbols_;

    static std::vector<std::string_view> effects(uint8_t mask) {
        std::vector<std::string_view> result;
        if (mask & Pure) result.push_back("pure");
        if (mask & NoAlloc) result.push_back("no_alloc");
        if (mask & NoSuspend) result.push_back("no_suspend");
        return result;
    }

    std::string type_params(const std::vector<TypeParam>& params) const {
        if (params.empty()) return {};
        std::string result = "[";
        for (const auto& param : params) {
            if (result.size() > 1) result += ", ";
            if (param.const_type.valid()) result += "const ";
            result += param.name;
            if (param.const_type.valid()) result += ": " + sema::spell_type(program_.ast, param.const_type);
            for (size_t i = 0; i < param.bounds.size(); ++i) {
                result += i ? " + " : ": ";
                result += sema::spell_type(program_.ast, param.bounds[i]);
            }
        }
        return result + "]";
    }

    ToolSymbol function(const DeclNode& decl, const FnDecl& fn, bool trait_method = false) const {
        const auto is_pub = fn.is_pub || trait_method;
        const auto* signature = sema_ && !trait_method && fn.type_params.empty() ? sema_->symbols.lookup_fn(fn.name) : nullptr;
        ToolSymbol result{};
        result.kind = "function";
        result.name = fn.name;
        result.is_pub = is_pub;
        result.span = decl.span;
        result.doc = strip_doc_prefix(decl.doc_comment);
        result.effects = signature ? signature->effects : effect_mask(fn.annotations);
        result.lifecycle = sema::lifecycle_annotations(program_.ast, fn.annotations);
        result.signature = fn.is_comptime ? "comptime " : fn.is_generator ? "gen " : "";
        if (fn.is_extern && !fn.extern_abi.empty()) result.signature += "extern \"" + fn.extern_abi + "\" ";
        result.signature += "fn " + fn.name + type_params(fn.type_params) + "(";
        result.type = "fn(";
        for (size_t i = 0; i < fn.params.size(); ++i) {
            if (i) {
                result.type += ", ";
                result.signature += ", ";
            }
            const auto& param = fn.params[i];
            if (param.is_mut) result.signature += "mut ";
            if (param.is_move) result.signature += "move ";
            if (param.is_own) result.signature += "own ";
            result.signature += param.name;
            const auto type = signature && i < signature->param_types.size()
                ? sema::spell_type(sema_->types, signature->param_types[i])
                : param.type.valid() ? sema::spell_type(program_.ast, param.type) : "Self";
            result.type += type;
            if (param.type.valid()) result.signature += ": " + type;
        }
        const auto ret = signature && !fn.is_generator ? sema::spell_type(sema_->types, signature->ret_type)
                                                       : sema::spell_type(program_.ast, fn.ret_type);
        result.signature += ") -> " + ret;
        result.type += ") -> " + ret;
        return result;
    }

    ToolSymbol field(const FieldDecl& decl, const sema::StructFieldSem* typed = nullptr) const {
        ToolSymbol result{};
        result.kind = "field";
        result.name = decl.name;
        result.type = typed ? sema::spell_type(sema_->types, typed->type) : sema::spell_type(program_.ast, decl.type);
        result.signature = result.name + ": " + result.type;
        result.lifecycle = sema::lifecycle_annotations(program_.ast, decl.annotations);
        result.span = decl.span;
        result.is_pub = decl.is_pub;
        return result;
    }

    std::optional<ToolSymbol> describe(const DeclNode& decl) const {
        return std::visit([&](const auto& value) -> std::optional<ToolSymbol> {
            using T = std::decay_t<decltype(value)>;
            if constexpr (std::is_same_v<T, FnDecl>) {
                if (value.from_metadata) return std::nullopt;
                return function(decl, value);
            } else if constexpr (std::is_same_v<T, StructDecl> || std::is_same_v<T, EnumDecl> ||
                                 std::is_same_v<T, TraitDecl> || std::is_same_v<T, TypeAliasDecl>) {
                ToolSymbol symbol{};
                symbol.name = value.name;
                symbol.type = value.name + type_params(value.type_params);
                symbol.doc = strip_doc_prefix(decl.doc_comment);
                symbol.is_pub = value.is_pub;
                symbol.span = decl.span;
                symbol.lifecycle = sema::lifecycle_annotations(program_.ast, value.annotations);
                if constexpr (std::is_same_v<T, StructDecl>) {
                    symbol.kind = "struct";
                    const auto name = package_.empty() ? value.name : package_ + "." + value.name;
                    const auto type = sema_ ? sema_->symbols.lookup_type(name) : std::nullopt;
                    const auto* layout = type ? std::get_if<sema::StructTypeSem>(&sema_->types.get(*type).kind) : nullptr;
                    for (size_t i = 0; i < value.fields.size(); ++i)
                        symbol.members.push_back(field(value.fields[i], layout && i < layout->fields.size() ? &layout->fields[i] : nullptr));
                } else if constexpr (std::is_same_v<T, EnumDecl>) {
                    symbol.kind = "enum";
                    for (const auto& variant : value.variants) {
                        ToolSymbol member{};
                        member.kind = "variant";
                        member.name = variant.name;
                        member.type = value.name;
                        member.signature = variant.name;
                        if (!variant.tuple_fields.empty()) {
                            member.signature += '(';
                            for (size_t i = 0; i < variant.tuple_fields.size(); ++i) {
                                if (i) member.signature += ", ";
                                member.signature += sema::spell_type(program_.ast, variant.tuple_fields[i]);
                            }
                            member.signature += ')';
                        }
                        for (const auto& item : variant.struct_fields) member.members.push_back(field(item));
                        member.is_pub = true;
                        member.span = variant.span;
                        member.lifecycle = sema::lifecycle_annotations(program_.ast, variant.annotations);
                        symbol.members.push_back(std::move(member));
                    }
                } else if constexpr (std::is_same_v<T, TraitDecl>) {
                    symbol.kind = "trait";
                    for (const auto id : value.methods) {
                        const auto& method = program_.ast.decls.get(id.index);
                        if (const auto* fn = std::get_if<FnDecl>(&method.kind))
                            symbol.members.push_back(function(method, *fn, true));
                    }
                } else {
                    symbol.kind = "type";
                }
                symbol.signature = symbol.kind + " " + symbol.type;
                if constexpr (std::is_same_v<T, TypeAliasDecl>) {
                    symbol.type = sema::spell_type(program_.ast, value.target);
                    symbol.signature += " = " + symbol.type;
                }
                return symbol;
            } else if constexpr (std::is_same_v<T, GlobalDecl>) {
                ToolSymbol symbol{};
                symbol.name = value.binding.name;
                const auto name = package_.empty() ? symbol.name : package_ + "." + symbol.name;
                const bool key = sema_ && sema_->global_keys.contains(name);
                symbol.kind = key ? "context_key" : value.is_const ? "const" : "global";
                symbol.type = key ? sema::spell_type(sema_->types, sema_->global_keys.at(name)) :
                    sema::spell_type(program_.ast, value.binding.type);
                symbol.signature = std::string(value.is_const ? "const " : "let ") + value.binding.name + ": " + symbol.type;
                symbol.span = decl.span;
                symbol.is_pub = value.is_pub;
                symbol.doc = strip_doc_prefix(decl.doc_comment);
                symbol.lifecycle = sema::lifecycle_annotations(program_.ast, value.annotations);
                return symbol;
            }
            return std::nullopt;
        }, decl.kind);
    }

    void write_symbol(std::ostream& out, const ToolSymbol& symbol, bool public_only) const {
        const auto location = program_.locate(symbol.span);
        const auto& file = location.source ? *location.source : primary_;
        const auto point = file.line_col(location.span.offset);
        out << "{\"kind\":" << json_string(symbol.kind) << ",\"name\":" << json_string(symbol.name)
            << ",\"public\":" << (symbol.is_pub ? "true" : "false") << ",\"type\":" << json_string(symbol.type)
            << ",\"signature\":" << json_string(symbol.signature) << ",\"doc\":" << json_string(symbol.doc)
            << ",\"file\":" << json_string(file.path()) << ",\"line\":" << point.line << ",\"col\":" << point.col
            << ",\"effect_mask\":" << static_cast<unsigned>(symbol.effects) << ",\"effects\":[";
        bool first = true;
        for (const auto effect : effects(symbol.effects)) {
            if (!first) out << ',';
            first = false;
            out << json_string(effect);
        }
        out << "],\"deprecated\":";
        if (const auto& deprecated = symbol.lifecycle.deprecated) {
            out << '{';
            first = true;
            for (const auto& [name, content] : {std::pair{"since", &deprecated->since},
                                               {"note", &deprecated->note}, {"replace_with", &deprecated->replacement}}) {
                if (!*content) continue;
                if (!first) out << ',';
                first = false;
                out << json_string(name) << ':' << json_string(**content);
            }
            out << '}';
        } else {
            out << "null";
        }
        if (symbol.lifecycle.must_use) out << ",\"must_use\":" << json_string(*symbol.lifecycle.must_use);
        out << ",\"members\":[";
        first = true;
        for (const auto& member : symbol.members) {
            if (public_only && !member.is_pub) continue;
            if (!first) out << ',';
            first = false;
            write_symbol(out, member, public_only);
        }
        out << "]}";
    }

    void write_symbols(std::ostream& out, bool public_only) const {
        out << "\"package\":" << json_string(package_) << ",\"package_doc\":" << json_string(package_doc_)
            << ",\"symbols\":[";
        bool first = true;
        for (const auto& symbol : symbols_) {
            if (public_only && !symbol.is_pub) continue;
            if (!first) out << ',';
            first = false;
            write_symbol(out, symbol, public_only);
        }
        out << ']';
    }
};

// The annotation pass owns placement and argument checks. The checker owns
// validation of the local lint names and their scope policies.
inline void append_annotation_diagnostics(DiagEngine& diagnostics, const DiagEngine& annotations) {
    for (const auto& diagnostic : annotations.diagnostics()) {
        if (diagnostic.code == "E0808" &&
            (diagnostic.message == "unknown policy rule `unused_variables`" ||
             diagnostic.message == "unknown policy rule `unused_mut`")) continue;
        if (diagnostic.severity == Severity::Error)
            diagnostics.error(diagnostic.code, diagnostic.span, diagnostic.message, diagnostic.hint);
        else if (diagnostic.severity == Severity::Warning)
            diagnostics.warning(diagnostic.code, diagnostic.span, diagnostic.message, diagnostic.hint);
    }
}

}  // namespace keel::driver
