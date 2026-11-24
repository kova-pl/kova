#include "keel/sema/bmeta.hpp"

#include <algorithm>
#include <iomanip>
#include <sstream>
#include <vector>

namespace keel::sema {
namespace {

uint64_t fnv1a_64(std::string_view data) noexcept {
    uint64_t h = 14695981039346656037ULL;
    for (unsigned char c : data) {
        h ^= c;
        h *= 1099511628211ULL;
    }
    return h;
}

}  // namespace

BmetaSummary BmetaEmitter::emit(const FileAst& file,
                                const AstContext& ast,
                                const SemaResult& sema) {
    BmetaSummary out;
    for (size_t i = 0; i < file.package_path.size(); ++i) {
        if (i > 0) out.package_name += '.';
        out.package_name += file.package_path[i];
    }

    // Collect canonical exported pub items sorted by name for deterministic hashing
    std::vector<std::string> pub_structs;
    std::vector<std::string> pub_enums;
    std::vector<std::string> pub_fns;

    for (auto did : file.decls) {
        const auto& d = ast.decls.get(did.index);
        if (auto* s = std::get_if<StructDecl>(&d.kind)) {
            if (!s->is_pub) continue;
            std::ostringstream ss;
            ss << "{\"name\":\"" << s->name << "\",\"has_private_fields\":";
            bool has_priv = false;
            for (const auto& f : s->fields) if (!f.is_pub) { has_priv = true; break; }
            ss << (has_priv ? "true" : "false") << ",\"pub_fields\":[";
            bool first = true;
            if (auto tid = sema.symbols.lookup_type(s->name)) {
                if (auto* st = std::get_if<StructTypeSem>(&sema.types.get(*tid).kind)) {
                    for (const auto& f : st->fields) {
                        if (!f.is_pub) continue;
                        if (!first) ss << ",";
                        first = false;
                        ss << "{\"name\":\"" << f.name << "\",\"type\":\"" << sema.types.to_string(f.type) << "\"}";
                    }
                }
            }
            ss << "]}";
            pub_structs.push_back(ss.str());
        } else if (auto* e = std::get_if<EnumDecl>(&d.kind)) {
            if (!e->is_pub) continue;
            std::ostringstream ss;
            ss << "{\"name\":\"" << e->name << "\",\"variants\":[";
            for (size_t i = 0; i < e->variants.size(); ++i) {
                if (i > 0) ss << ",";
                ss << "\"" << e->variants[i].name << "\"";
            }
            ss << "]}";
            pub_enums.push_back(ss.str());
        } else if (auto* fn = std::get_if<FnDecl>(&d.kind)) {
            if (!fn->is_pub) continue;
            std::ostringstream ss;
            const auto* sym = sema.symbols.lookup_fn(fn->name);
            bool is_pure = std::any_of(fn->annotations.begin(), fn->annotations.end(),
                                       [](const Annotation& a) { return a.name == "pure"; });
            ss << "{\"name\":\"" << fn->name << "\",\"pure\":" << (is_pure ? "true" : "false") << ",\"params\":[";
            if (sym) {
                for (size_t i = 0; i < sym->param_types.size(); ++i) {
                    if (i > 0) ss << ",";
                    ss << "\"" << sema.types.to_string(sym->param_types[i]) << "\"";
                }
                ss << "],\"ret\":\"" << sema.types.to_string(sym->ret_type) << "\"}";
            } else {
                ss << "],\"ret\":\"void\"}";
            }
            pub_fns.push_back(ss.str());
        }
    }

    std::sort(pub_structs.begin(), pub_structs.end());
    std::sort(pub_enums.begin(), pub_enums.end());
    std::sort(pub_fns.begin(), pub_fns.end());

    std::ostringstream payload;
    payload << "{\"package\":\"" << out.package_name << "\",\"structs\":[";
    for (size_t i = 0; i < pub_structs.size(); ++i) { if (i > 0) payload << ","; payload << pub_structs[i]; }
    payload << "],\"enums\":[";
    for (size_t i = 0; i < pub_enums.size(); ++i) { if (i > 0) payload << ","; payload << pub_enums[i]; }
    payload << "],\"fns\":[";
    for (size_t i = 0; i < pub_fns.size(); ++i) { if (i > 0) payload << ","; payload << pub_fns[i]; }
    payload << "]}";

    const std::string body = payload.str();
    out.semantic_fingerprint = fnv1a_64(body);

    std::ostringstream hex;
    hex << std::hex << std::setw(16) << std::setfill('0') << out.semantic_fingerprint;
    out.canonical_json = "{\"fingerprint\":\"" + hex.str() + "\",\"summary\":" + body + "}\n";
    return out;
}

}  // namespace keel::sema
