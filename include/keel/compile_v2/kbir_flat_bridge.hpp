#pragma once
// Kovar Compiler Optimization Phase 2 (C2-01 / KOV-733):
// Zero-copy 8B-aligned flat binary KBIR & compact Sema symbol bridge,
// eliminating the dual-layer ASCII `KIR 2` + `.sema.json` serialization wall.

#include <cstddef>
#include <cstdint>
#include <cstring>
#include <span>
#include <string>
#include <string_view>
#include <vector>

namespace keel::compile_v2 {

inline constexpr uint64_t kKbirMagicV1 = 0x0000015249424BULL;  // "KBIR\x01\0\0\0" little-endian
inline constexpr uint16_t kKbirFormatVersion = 1;

enum class KbirVerifyStatus : uint8_t {
    Ok = 0,
    TooSmall = 1,
    BadMagic = 2,
    UnsupportedVersion = 3,
    UnalignedSection = 4,
    OutOfBoundsSection = 5,
    UnterminatedStringPool = 6,
    ChecksumMismatch = 7,
    InvalidStringSlice = 8,
};

struct alignas(8) KbirHeader64 {
    uint64_t magic;            // 8B  [0..8)
    uint16_t version;          // 2B  [8..10)
    uint16_t flags;            // 2B  [10..12)
    uint32_t total_bytes;      // 4B  [12..16)
    uint64_t payload_fnv1a64;  // 8B  [16..24)
    uint32_t struct_offset;    // 4B  [24..28)
    uint32_t struct_count;     // 4B  [28..32)
    uint32_t fn_offset;        // 4B  [32..36)
    uint32_t fn_count;         // 4B  [36..40)
    uint32_t op_offset;        // 4B  [40..44)
    uint32_t op_count;         // 4B  [44..48)
    uint32_t sym_offset;       // 4B  [48..52)
    uint32_t sym_count;        // 4B  [52..56)
    uint32_t str_offset;       // 4B  [56..60)
    uint32_t str_bytes;        // 4B  [60..64)
};
static_assert(sizeof(KbirHeader64) == 64, "KbirHeader64 must be exactly one 64-byte cache line");

struct alignas(8) KbirStructRec {
    uint32_t name_off;
    uint32_t name_len;
    uint32_t fields_sig_off;
    uint32_t fields_sig_len;
    uint64_t pkg_hash_lo;
};
static_assert(sizeof(KbirStructRec) == 24, "KbirStructRec must be 24 bytes (8B-aligned)");

struct alignas(8) KbirFnRec {
    uint32_t name_off;
    uint32_t name_len;
    uint32_t sig_off;
    uint32_t sig_len;
    uint32_t first_op_idx;
    uint32_t op_count;
    uint32_t flags;
    uint32_t line_no;
};
static_assert(sizeof(KbirFnRec) == 32, "KbirFnRec must be 32 bytes (8B-aligned)");

struct alignas(8) KbirOpRec16 {
    uint16_t opcode;
    uint16_t flags;
    uint32_t arg_a;
    uint32_t arg_b;
    uint32_t text_off;
};
static_assert(sizeof(KbirOpRec16) == 16, "KbirOpRec16 must be 16 bytes (8B-aligned)");

struct alignas(8) KbirSemaSym32 {
    uint32_t name_off;
    uint32_t name_len;
    uint32_t type_off;
    uint32_t type_len;
    uint32_t file_off;
    uint32_t line;
    uint32_t col;
    uint32_t sym_flags;
};
static_assert(sizeof(KbirSemaSym32) == 32, "KbirSemaSym32 must be 32 bytes (8B-aligned)");

[[nodiscard]] inline uint64_t fnv1a64_bytes(const uint8_t* data, size_t len) noexcept {
    uint64_t h = 0x9E3779B97F4A7C15ULL ^ (static_cast<uint64_t>(len) * 0xBF58476D1CE4E5B9ULL);
    size_t i = 0;
    for (; i + 8 <= len; i += 8) {
        uint64_t w = 0;
        std::memcpy(&w, data + i, 8);
        w ^= w >> 30;
        w *= 0xBF58476D1CE4E5B9ULL;
        h = (h ^ w) * 0x94D049BB133111EBULL;
    }
    uint64_t tail = 0;
    for (size_t rem = 0; i + rem < len; ++rem) {
        tail |= static_cast<uint64_t>(data[i + rem]) << (rem * 8);
    }
    if (i < len) {
        h = (h ^ tail) * 0x94D049BB133111EBULL;
    }
    return h ^ (h >> 31);
}

class KbirArenaBuilder {
public:
    void reserve(size_t structs, size_t fns, size_t ops, size_t syms, size_t str_cap) {
        structs_.reserve(structs);
        fns_.reserve(fns);
        ops_.reserve(ops);
        syms_.reserve(syms);
        str_pool_.reserve(str_cap + 1);
        if (str_pool_.empty()) {
            str_pool_.push_back('\0');
        }
    }

    uint32_t intern_raw(std::string_view sv) {
        if (str_pool_.empty()) {
            str_pool_.push_back('\0');
        }
        if (sv.empty()) {
            return 0;
        }
        const auto off = static_cast<uint32_t>(str_pool_.size());
        str_pool_.insert(str_pool_.end(), sv.begin(), sv.end());
        str_pool_.push_back('\0');
        return off;
    }

    void add_struct(std::string_view name, std::string_view fields_sig, uint64_t pkg_hash_lo) {
        const uint32_t noff = intern_raw(name);
        const uint32_t foff = intern_raw(fields_sig);
        structs_.push_back(KbirStructRec{
            .name_off = noff,
            .name_len = static_cast<uint32_t>(name.size()),
            .fields_sig_off = foff,
            .fields_sig_len = static_cast<uint32_t>(fields_sig.size()),
            .pkg_hash_lo = pkg_hash_lo,
        });
    }

    uint32_t begin_function(std::string_view name, std::string_view sig, uint32_t flags, uint32_t line_no) {
        const uint32_t noff = intern_raw(name);
        const uint32_t soff = intern_raw(sig);
        const auto fn_idx = static_cast<uint32_t>(fns_.size());
        fns_.push_back(KbirFnRec{
            .name_off = noff,
            .name_len = static_cast<uint32_t>(name.size()),
            .sig_off = soff,
            .sig_len = static_cast<uint32_t>(sig.size()),
            .first_op_idx = static_cast<uint32_t>(ops_.size()),
            .op_count = 0,
            .flags = flags,
            .line_no = line_no,
        });
        return fn_idx;
    }

    void append_op(uint32_t fn_idx, uint16_t opcode, uint16_t flags, uint32_t a, uint32_t b, std::string_view operand_text = {}) {
        const uint32_t toff = operand_text.empty() ? 0U : intern_raw(operand_text);
        ops_.push_back(KbirOpRec16{
            .opcode = opcode,
            .flags = flags,
            .arg_a = a,
            .arg_b = b,
            .text_off = toff,
        });
        fns_[fn_idx].op_count += 1;
    }

    void add_sema_symbol(std::string_view name, std::string_view ty, uint32_t file_off,
                         uint32_t line, uint32_t col, uint32_t sym_flags) {
        const uint32_t noff = intern_raw(name);
        const uint32_t toff = intern_raw(ty);
        syms_.push_back(KbirSemaSym32{
            .name_off = noff,
            .name_len = static_cast<uint32_t>(name.size()),
            .type_off = toff,
            .type_len = static_cast<uint32_t>(ty.size()),
            .file_off = file_off,
            .line = line,
            .col = col,
            .sym_flags = sym_flags,
        });
    }

    [[nodiscard]] std::vector<uint8_t> finish() const {
        auto align8 = [](size_t n) constexpr noexcept -> size_t { return (n + 7ULL) & ~7ULL; };
        const size_t st_off = sizeof(KbirHeader64);
        const size_t st_bytes = structs_.size() * sizeof(KbirStructRec);
        const size_t fn_off = align8(st_off + st_bytes);
        const size_t fn_bytes = fns_.size() * sizeof(KbirFnRec);
        const size_t op_off = align8(fn_off + fn_bytes);
        const size_t op_bytes = ops_.size() * sizeof(KbirOpRec16);
        const size_t sy_off = align8(op_off + op_bytes);
        const size_t sy_bytes = syms_.size() * sizeof(KbirSemaSym32);
        const size_t sp_off = align8(sy_off + sy_bytes);
        const size_t sp_raw = str_pool_.empty() ? 1ULL : str_pool_.size();
        const size_t total = align8(sp_off + sp_raw);

        std::vector<uint8_t> buf(total, 0);
        if (!structs_.empty()) std::memcpy(buf.data() + st_off, structs_.data(), st_bytes);
        if (!fns_.empty()) std::memcpy(buf.data() + fn_off, fns_.data(), fn_bytes);
        if (!ops_.empty()) std::memcpy(buf.data() + op_off, ops_.data(), op_bytes);
        if (!syms_.empty()) std::memcpy(buf.data() + sy_off, syms_.data(), sy_bytes);
        if (!str_pool_.empty()) {
            std::memcpy(buf.data() + sp_off, str_pool_.data(), str_pool_.size());
        } else {
            buf[sp_off] = 0;
        }

        KbirHeader64 hdr{};
        hdr.magic = kKbirMagicV1;
        hdr.version = kKbirFormatVersion;
        hdr.flags = 0;
        hdr.total_bytes = static_cast<uint32_t>(total);
        hdr.struct_offset = static_cast<uint32_t>(st_off);
        hdr.struct_count = static_cast<uint32_t>(structs_.size());
        hdr.fn_offset = static_cast<uint32_t>(fn_off);
        hdr.fn_count = static_cast<uint32_t>(fns_.size());
        hdr.op_offset = static_cast<uint32_t>(op_off);
        hdr.op_count = static_cast<uint32_t>(ops_.size());
        hdr.sym_offset = static_cast<uint32_t>(sy_off);
        hdr.sym_count = static_cast<uint32_t>(syms_.size());
        hdr.str_offset = static_cast<uint32_t>(sp_off);
        hdr.str_bytes = static_cast<uint32_t>(sp_raw);
        hdr.payload_fnv1a64 = fnv1a64_bytes(buf.data() + sizeof(KbirHeader64), total - sizeof(KbirHeader64));
        std::memcpy(buf.data(), &hdr, sizeof(KbirHeader64));
        return buf;
    }

private:
    std::vector<KbirStructRec> structs_;
    std::vector<KbirFnRec> fns_;
    std::vector<KbirOpRec16> ops_;
    std::vector<KbirSemaSym32> syms_;
    std::vector<char> str_pool_;
};

class KbirModuleView {
public:
    static KbirVerifyStatus open(std::span<const uint8_t> bytes, KbirModuleView& out, bool verify_checksum = true) noexcept {
        if (bytes.size() < sizeof(KbirHeader64)) return KbirVerifyStatus::TooSmall;
        if ((reinterpret_cast<uintptr_t>(bytes.data()) & 7U) != 0U) return KbirVerifyStatus::UnalignedSection;
        KbirHeader64 hdr{};
        std::memcpy(&hdr, bytes.data(), sizeof(KbirHeader64));
        if (hdr.magic != kKbirMagicV1) return KbirVerifyStatus::BadMagic;
        if (hdr.version != kKbirFormatVersion) return KbirVerifyStatus::UnsupportedVersion;
        if (hdr.total_bytes != bytes.size()) return KbirVerifyStatus::OutOfBoundsSection;

        auto check_sec = [&](uint64_t off, uint64_t cnt, uint64_t elem_sz) noexcept -> KbirVerifyStatus {
            if ((off & 7ULL) != 0ULL) return KbirVerifyStatus::UnalignedSection;
            if (off > bytes.size() || cnt > (bytes.size() - off) / elem_sz) return KbirVerifyStatus::OutOfBoundsSection;
            return KbirVerifyStatus::Ok;
        };
        if (auto s = check_sec(hdr.struct_offset, hdr.struct_count, sizeof(KbirStructRec)); s != KbirVerifyStatus::Ok) return s;
        if (auto s = check_sec(hdr.fn_offset, hdr.fn_count, sizeof(KbirFnRec)); s != KbirVerifyStatus::Ok) return s;
        if (auto s = check_sec(hdr.op_offset, hdr.op_count, sizeof(KbirOpRec16)); s != KbirVerifyStatus::Ok) return s;
        if (auto s = check_sec(hdr.sym_offset, hdr.sym_count, sizeof(KbirSemaSym32)); s != KbirVerifyStatus::Ok) return s;
        if ((hdr.str_offset & 7U) != 0U) return KbirVerifyStatus::UnalignedSection;
        if (hdr.str_bytes == 0 || static_cast<uint64_t>(hdr.str_offset) + hdr.str_bytes > bytes.size()) {
            return KbirVerifyStatus::OutOfBoundsSection;
        }
        if (bytes[hdr.str_offset + hdr.str_bytes - 1] != 0) return KbirVerifyStatus::UnterminatedStringPool;
        if (verify_checksum) {
            const uint64_t actual = fnv1a64_bytes(bytes.data() + sizeof(KbirHeader64), bytes.size() - sizeof(KbirHeader64));
            if (actual != hdr.payload_fnv1a64) return KbirVerifyStatus::ChecksumMismatch;
        }
        out.base_ = bytes.data();
        out.hdr_ = hdr;
        return KbirVerifyStatus::Ok;
    }

    [[nodiscard]] std::span<const KbirStructRec> structs() const noexcept {
        return {reinterpret_cast<const KbirStructRec*>(base_ + hdr_.struct_offset), hdr_.struct_count};
    }

    [[nodiscard]] std::span<const KbirFnRec> functions() const noexcept {
        return {reinterpret_cast<const KbirFnRec*>(base_ + hdr_.fn_offset), hdr_.fn_count};
    }

    [[nodiscard]] std::span<const KbirOpRec16> ops() const noexcept {
        return {reinterpret_cast<const KbirOpRec16*>(base_ + hdr_.op_offset), hdr_.op_count};
    }

    [[nodiscard]] std::span<const KbirSemaSym32> sema_symbols() const noexcept {
        return {reinterpret_cast<const KbirSemaSym32*>(base_ + hdr_.sym_offset), hdr_.sym_count};
    }

    [[nodiscard]] bool slice_str(uint32_t off, uint32_t len, std::string_view& out) const noexcept {
        if (len == 0) {
            out = {};
            return true;
        }
        if (static_cast<uint64_t>(off) + len >= hdr_.str_bytes) return false;
        const char* p = reinterpret_cast<const char*>(base_ + hdr_.str_offset + off);
        if (p[len] != '\0') return false;
        out = std::string_view(p, len);
        return true;
    }

private:
    const uint8_t* base_ = nullptr;
    KbirHeader64 hdr_{};
};

}  // namespace keel::compile_v2
