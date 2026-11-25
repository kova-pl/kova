#include "keel/sema/bmeta.hpp"

#include <algorithm>
#include <array>
#include <cstdint>
#include <iomanip>
#include <sstream>
#include <vector>

namespace keel::sema {
namespace {

// Self-contained deterministic 256-bit cryptographic digest (SHA-256) for .bmeta Early Cutoff.
std::array<uint8_t, 32> sha256_bytes(std::string_view data) noexcept {
    static constexpr uint32_t k[64] = {
        0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
        0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
        0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
        0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
        0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
        0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
        0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
        0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2
    };
    uint32_t h[8] = {
        0x6a09e667,0xbb67ae85,0x3c6ef372,0xa54ff53a,
        0x510e527f,0x9b05688c,0x1f83d9ab,0x5be0cd19
    };
    auto rotr = [](uint32_t x, uint32_t n) noexcept { return (x >> n) | (x << (32 - n)); };

    std::vector<uint8_t> msg(data.begin(), data.end());
    uint64_t bit_len = static_cast<uint64_t>(msg.size()) * 8ULL;
    msg.push_back(0x80);
    while ((msg.size() % 64) != 56) msg.push_back(0x00);
    for (int i = 7; i >= 0; --i) msg.push_back(static_cast<uint8_t>((bit_len >> (i * 8)) & 0xFF));

    for (size_t off = 0; off < msg.size(); off += 64) {
        uint32_t w[64];
        for (int i = 0; i < 16; ++i) {
            w[i] = (uint32_t(msg[off + i * 4]) << 24) | (uint32_t(msg[off + i * 4 + 1]) << 16) |
                   (uint32_t(msg[off + i * 4 + 2]) << 8) | uint32_t(msg[off + i * 4 + 3]);
        }
        for (int i = 16; i < 64; ++i) {
            uint32_t s0 = rotr(w[i - 15], 7) ^ rotr(w[i - 15], 18) ^ (w[i - 15] >> 3);
            uint32_t s1 = rotr(w[i - 2], 17) ^ rotr(w[i - 2], 19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16] + s0 + w[i - 7] + s1;
        }
        uint32_t a = h[0], b = h[1], c = h[2], d = h[3];
        uint32_t e = h[4], f = h[5], g = h[6], hh = h[7];
        for (int i = 0; i < 64; ++i) {
            uint32_t S1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25);
            uint32_t ch = (e & f) ^ ((~e) & g);
            uint32_t temp1 = hh + S1 + ch + k[i] + w[i];
            uint32_t S0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22);
            uint32_t maj = (a & b) ^ (a & c) ^ (b & c);
            uint32_t temp2 = S0 + maj;
            hh = g; g = f; f = e; e = d + temp1;
            d = c; c = b; b = a; a = temp1 + temp2;
        }
        h[0] += a; h[1] += b; h[2] += c; h[3] += d;
        h[4] += e; h[5] += f; h[6] += g; h[7] += hh;
    }

    std::array<uint8_t, 32> digest{};
    for (int i = 0; i < 8; ++i) {
        digest[i * 4 + 0] = static_cast<uint8_t>((h[i] >> 24) & 0xFF);
        digest[i * 4 + 1] = static_cast<uint8_t>((h[i] >> 16) & 0xFF);
        digest[i * 4 + 2] = static_cast<uint8_t>((h[i] >> 8) & 0xFF);
        digest[i * 4 + 3] = static_cast<uint8_t>(h[i] & 0xFF);
    }
    return digest;
}

std::string extract_json_str(std::string_view s, std::string_view key, size_t start = 0) {
    std::string pat = "\"" + std::string(key) + "\":\"";
    size_t pos = s.find(pat, start);
    if (pos == std::string_view::npos) return {};
    pos += pat.size();
    size_t end = s.find('"', pos);
    if (end == std::string_view::npos) return {};
    return std::string(s.substr(pos, end - pos));
}

bool extract_json_bool(std::string_view s, std::string_view key, size_t start = 0) {
    std::string pat = "\"" + std::string(key) + "\":";
    size_t pos = s.find(pat, start);
    if (pos == std::string_view::npos) return false;
    pos += pat.size();
    return s.substr(pos, 4) == "true";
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
            const auto* sym = sema.symbols.lookup_fn(fn->name);
            BmetaFnContract fc;
            fc.name = fn->name;
            for (const auto& a : fn->annotations) {
                if (a.name == "pure") fc.is_pure = true;
                if (a.name == "no_alloc") fc.is_no_alloc = true;
                if (a.name == "may_suspend") fc.is_may_suspend = true;
            }
            if (sym) {
                for (SemTypeId pt : sym->param_types) fc.param_types.push_back(sema.types.to_string(pt));
                fc.ret_type = sema.types.to_string(sym->ret_type);
            }
            out.pub_fns.push_back(fc);

            std::ostringstream ss;
            ss << "{\"name\":\"" << fc.name
               << "\",\"pure\":" << (fc.is_pure ? "true" : "false")
               << ",\"no_alloc\":" << (fc.is_no_alloc ? "true" : "false")
               << ",\"may_suspend\":" << (fc.is_may_suspend ? "true" : "false")
               << ",\"params\":[";
            for (size_t i = 0; i < fc.param_types.size(); ++i) {
                if (i > 0) ss << ",";
                ss << "\"" << fc.param_types[i] << "\"";
            }
            ss << "],\"ret\":\"" << fc.ret_type << "\"}";
            pub_fns.push_back(ss.str());
        }
    }

    std::sort(pub_structs.begin(), pub_structs.end());
    std::sort(pub_enums.begin(), pub_enums.end());
    std::sort(pub_fns.begin(), pub_fns.end());
    std::sort(out.pub_fns.begin(), out.pub_fns.end(),
              [](const BmetaFnContract& a, const BmetaFnContract& b) { return a.name < b.name; });

    std::ostringstream payload;
    payload << "{\"package\":\"" << out.package_name << "\",\"structs\":[";
    for (size_t i = 0; i < pub_structs.size(); ++i) { if (i > 0) payload << ","; payload << pub_structs[i]; }
    payload << "],\"enums\":[";
    for (size_t i = 0; i < pub_enums.size(); ++i) { if (i > 0) payload << ","; payload << pub_enums[i]; }
    payload << "],\"fns\":[";
    for (size_t i = 0; i < pub_fns.size(); ++i) { if (i > 0) payload << ","; payload << pub_fns[i]; }
    payload << "]}";

    const std::string body = payload.str();
    auto digest = sha256_bytes(body);
    uint64_t fp = 0;
    for (int i = 0; i < 8; ++i) fp = (fp << 8) | digest[i];
    out.semantic_fingerprint = fp;

    std::ostringstream hex256;
    hex256 << std::hex << std::setfill('0');
    for (uint8_t b : digest) hex256 << std::setw(2) << static_cast<unsigned>(b);
    out.semantic_hash_hex = hex256.str();

    std::ostringstream hex64;
    hex64 << std::hex << std::setw(16) << std::setfill('0') << out.semantic_fingerprint;
    out.canonical_json = "{\"fingerprint\":\"" + hex64.str() +
                         "\",\"sha256\":\"" + out.semantic_hash_hex +
                         "\",\"summary\":" + body + "}\n";
    return out;
}

bool BmetaReader::parse(std::string_view json, BmetaSummary& out, std::string& err) {
    out = BmetaSummary{};
    std::string fp_hex = extract_json_str(json, "fingerprint");
    if (fp_hex.empty()) {
        err = "invalid .bmeta: missing `fingerprint`";
        return false;
    }
    try {
        out.semantic_fingerprint = std::stoull(fp_hex, nullptr, 16);
    } catch (...) {
        err = "invalid .bmeta: malformed `fingerprint`";
        return false;
    }
    out.semantic_hash_hex = extract_json_str(json, "sha256");
    out.package_name = extract_json_str(json, "package");
    out.canonical_json = std::string(json);

    size_t fns_pos = json.find("\"fns\":[");
    if (fns_pos != std::string_view::npos) {
        size_t pos = fns_pos + 7;
        size_t end_arr = json.find(']', pos);
        // Walk each `{"name":...}` object inside `"fns":[...]`
        while (pos < json.size()) {
            size_t obj_start = json.find("{\"name\":", pos);
            if (obj_start == std::string_view::npos) break;
            size_t obj_end = json.find('}', obj_start);
            if (obj_end == std::string_view::npos) break;
            std::string_view obj = json.substr(obj_start, obj_end - obj_start + 1);
            BmetaFnContract fc;
            fc.name = extract_json_str(obj, "name");
            fc.is_pure = extract_json_bool(obj, "pure");
            fc.is_no_alloc = extract_json_bool(obj, "no_alloc");
            fc.is_may_suspend = extract_json_bool(obj, "may_suspend");
            fc.ret_type = extract_json_str(obj, "ret");
            if (!fc.name.empty()) out.pub_fns.push_back(std::move(fc));
            pos = obj_end + 1;
            if (end_arr != std::string_view::npos && pos > end_arr && json[pos] == '}') break;
        }
    }
    return true;
}

}  // namespace keel::sema
