#pragma once
// Kovar Compiler Optimization Phase 2 (C2-04 / KOV-736):
// Precompiled Frozen `std.kbm3` Read-Only `mmap` Symbol Image & Prelinked SDK Guard,
// eliminating cold-start `std/**` source scanning and 40-module repeated compilation.

#include <bit>
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <fcntl.h>
#include <span>
#include <string_view>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>
#include <vector>

namespace keel::compile_v2 {

inline constexpr uint64_t kStdSdkMagicV1 = 0x00334D424B445453ULL;  // "STDKBM3\0"

enum class StdSdkMountStatus : uint8_t {
    Ok = 0,
    OpenFailed = 1,
    TooSmall = 2,
    BadMagic = 3,
    AbiEpochMismatch = 4,
    TargetTripleMismatch = 5,
    CorruptLayout = 6,
};

struct alignas(8) StdSdkHeader64 {
    uint64_t magic;               // 8B  [0..8)
    uint64_t abi_epoch;           // 8B  [8..16)
    uint64_t target_triple_hash;  // 8B  [16..24)
    uint64_t payload_hash;        // 8B  [24..32)
    uint32_t total_bytes;         // 4B  [32..36)
    uint32_t module_count;        // 4B  [36..40)
    uint32_t sym_count;           // 4B  [40..44)
    uint32_t table_cap;           // 4B  [44..48) power of two
    uint32_t table_offset;        // 4B  [48..52)
    uint32_t str_offset;          // 4B  [52..56)
    uint32_t str_bytes;           // 4B  [56..60)
    uint32_t reserved;            // 4B  [60..64)
};
static_assert(sizeof(StdSdkHeader64) == 64, "StdSdkHeader64 must be 64 bytes");

struct alignas(8) StdSymSlot24 {
    uint64_t qname_hash;  // 0 == empty slot
    uint32_t qname_off;
    uint32_t qname_len;
    uint32_t sig_off;
    uint32_t sig_len;
};
static_assert(sizeof(StdSymSlot24) == 24, "StdSymSlot24 must be 24 bytes");

[[nodiscard]] inline uint64_t std_hash64(std::string_view sv) noexcept {
    uint64_t h = 0x517CC1B727220A95ULL ^ (sv.size() * 0x9E3779B97F4A7C15ULL);
    for (unsigned char c : sv) {
        h = (h ^ c) * 0x94D049BB133111EBULL;
    }
    h ^= h >> 31;
    return h == 0 ? 1ULL : h;
}

class StdSdkImageBuilder {
public:
    StdSdkImageBuilder(uint64_t abi_epoch, std::string_view target_triple, uint32_t module_count)
        : abi_epoch_(abi_epoch), target_hash_(std_hash64(target_triple)), module_count_(module_count) {
        str_pool_.push_back('\0');
    }

    void add_export(std::string_view qualified_name, std::string_view signature) {
        const uint32_t qoff = intern(qualified_name);
        const uint32_t soff = intern(signature);
        entries_.push_back(StdSymSlot24{
            .qname_hash = std_hash64(qualified_name),
            .qname_off = qoff,
            .qname_len = static_cast<uint32_t>(qualified_name.size()),
            .sig_off = soff,
            .sig_len = static_cast<uint32_t>(signature.size()),
        });
    }

    [[nodiscard]] std::vector<uint8_t> finish() const {
        const uint32_t min_cap = std::max<uint32_t>(16U, static_cast<uint32_t>(entries_.size() * 2U));
        const uint32_t cap = std::bit_ceil(min_cap);
        std::vector<StdSymSlot24> table(cap, StdSymSlot24{});
        const uint32_t mask = cap - 1U;
        for (const auto& e : entries_) {
            uint32_t idx = static_cast<uint32_t>(e.qname_hash) & mask;
            while (table[idx].qname_hash != 0ULL) {
                idx = (idx + 1U) & mask;
            }
            table[idx] = e;
        }

        auto align8 = [](size_t n) constexpr noexcept -> size_t { return (n + 7ULL) & ~7ULL; };
        const size_t tbl_off = sizeof(StdSdkHeader64);
        const size_t tbl_bytes = table.size() * sizeof(StdSymSlot24);
        const size_t sp_off = align8(tbl_off + tbl_bytes);
        const size_t total = align8(sp_off + str_pool_.size());

        std::vector<uint8_t> out(total, 0);
        std::memcpy(out.data() + tbl_off, table.data(), tbl_bytes);
        std::memcpy(out.data() + sp_off, str_pool_.data(), str_pool_.size());

        StdSdkHeader64 hdr{};
        hdr.magic = kStdSdkMagicV1;
        hdr.abi_epoch = abi_epoch_;
        hdr.target_triple_hash = target_hash_;
        hdr.total_bytes = static_cast<uint32_t>(total);
        hdr.module_count = module_count_;
        hdr.sym_count = static_cast<uint32_t>(entries_.size());
        hdr.table_cap = cap;
        hdr.table_offset = static_cast<uint32_t>(tbl_off);
        hdr.str_offset = static_cast<uint32_t>(sp_off);
        hdr.str_bytes = static_cast<uint32_t>(str_pool_.size());
        hdr.payload_hash = std_hash64(std::string_view(
            reinterpret_cast<const char*>(out.data() + sizeof(StdSdkHeader64)),
            total - sizeof(StdSdkHeader64)));
        std::memcpy(out.data(), &hdr, sizeof(StdSdkHeader64));
        return out;
    }

private:
    uint32_t intern(std::string_view sv) {
        if (sv.empty()) return 0;
        const auto off = static_cast<uint32_t>(str_pool_.size());
        str_pool_.insert(str_pool_.end(), sv.begin(), sv.end());
        str_pool_.push_back('\0');
        return off;
    }

    uint64_t abi_epoch_;
    uint64_t target_hash_;
    uint32_t module_count_;
    std::vector<StdSymSlot24> entries_;
    std::vector<char> str_pool_;
};

class StdSdkMmapView {
public:
    StdSdkMmapView() = default;
    ~StdSdkMmapView() { close_map(); }

    StdSdkMmapView(const StdSdkMmapView&) = delete;
    StdSdkMmapView& operator=(const StdSdkMmapView&) = delete;

    StdSdkMountStatus mount_file(const char* path, uint64_t expected_abi_epoch, std::string_view expected_triple) noexcept {
        close_map();
        const int fd = ::open(path, O_RDONLY);
        if (fd < 0) return StdSdkMountStatus::OpenFailed;
        struct stat st{};
        if (::fstat(fd, &st) != 0 || st.st_size < static_cast<off_t>(sizeof(StdSdkHeader64))) {
            ::close(fd);
            return StdSdkMountStatus::TooSmall;
        }
        const auto len = static_cast<size_t>(st.st_size);
        void* addr = ::mmap(nullptr, len, PROT_READ, MAP_PRIVATE, fd, 0);
        ::close(fd);
        if (addr == MAP_FAILED) return StdSdkMountStatus::OpenFailed;

        StdSdkHeader64 hdr{};
        std::memcpy(&hdr, addr, sizeof(StdSdkHeader64));
        if (hdr.magic != kStdSdkMagicV1) {
            ::munmap(addr, len);
            return StdSdkMountStatus::BadMagic;
        }
        if (hdr.abi_epoch != expected_abi_epoch) {
            ::munmap(addr, len);
            return StdSdkMountStatus::AbiEpochMismatch;
        }
        if (hdr.target_triple_hash != std_hash64(expected_triple)) {
            ::munmap(addr, len);
            return StdSdkMountStatus::TargetTripleMismatch;
        }
        if (hdr.total_bytes != len || hdr.table_cap == 0 || (hdr.table_cap & (hdr.table_cap - 1U)) != 0U ||
            static_cast<uint64_t>(hdr.table_offset) + static_cast<uint64_t>(hdr.table_cap) * sizeof(StdSymSlot24) > len ||
            static_cast<uint64_t>(hdr.str_offset) + hdr.str_bytes > len ||
            static_cast<const uint8_t*>(addr)[hdr.str_offset + hdr.str_bytes - 1] != 0) {
            ::munmap(addr, len);
            return StdSdkMountStatus::CorruptLayout;
        }
        addr_ = static_cast<const uint8_t*>(addr);
        len_ = len;
        hdr_ = hdr;
        return StdSdkMountStatus::Ok;
    }

    void close_map() noexcept {
        if (addr_) {
            ::munmap(const_cast<uint8_t*>(addr_), len_);
            addr_ = nullptr;
            len_ = 0;
        }
    }

    [[nodiscard]] bool lookup(std::string_view qualified_name, std::string_view& out_sig) const noexcept {
        if (!addr_) return false;
        const auto* tbl = reinterpret_cast<const StdSymSlot24*>(addr_ + hdr_.table_offset);
        const char* sp = reinterpret_cast<const char*>(addr_ + hdr_.str_offset);
        const uint64_t h = std_hash64(qualified_name);
        const uint32_t mask = hdr_.table_cap - 1U;
        uint32_t idx = static_cast<uint32_t>(h) & mask;
        for (uint32_t probe = 0; probe < hdr_.table_cap; ++probe) {
            const auto& slot = tbl[idx];
            if (slot.qname_hash == 0ULL) return false;
            if (slot.qname_hash == h && slot.qname_len == qualified_name.size()) {
                std::string_view cand(sp + slot.qname_off, slot.qname_len);
                if (cand == qualified_name) {
                    out_sig = std::string_view(sp + slot.sig_off, slot.sig_len);
                    return true;
                }
            }
            idx = (idx + 1U) & mask;
        }
        return false;
    }

    [[nodiscard]] uint32_t symbol_count() const noexcept { return hdr_.sym_count; }
    [[nodiscard]] uint32_t module_count() const noexcept { return hdr_.module_count; }

private:
    const uint8_t* addr_ = nullptr;
    size_t len_ = 0;
    StdSdkHeader64 hdr_{};
};

}  // namespace keel::compile_v2
