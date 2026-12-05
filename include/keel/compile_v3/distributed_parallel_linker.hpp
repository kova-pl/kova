#pragma once

#include "keel/compile_v3/remote_kbir_rpc.hpp"

#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>

#include <algorithm>
#include <cstdint>
#include <cstring>
#include <span>
#include <stdexcept>
#include <string>
#include <vector>

namespace keel::compile_v3 {

enum class RelocKind : uint32_t {
    Rel32CallOrJmp = 1,  // x86_64 PC-relative 32-bit displacement: target_vaddr - (patch_vaddr + 4)
    Abs64Addr = 2,       // x86_64 64-bit absolute address: target_vaddr + addend
};

struct alignas(8) RelocationEntry {
    uint32_t patch_offset = 0;
    uint32_t target_pkg_id = 0;
    RelocKind kind = RelocKind::Rel32CallOrJmp;
    int32_t addend = 0;
};
static_assert(sizeof(RelocationEntry) == 16);

struct alignas(8) SymbolExtentHeader {
    uint32_t pkg_id = 0;
    uint32_t code_bytes = 0;
    uint32_t slack_reserve_bytes = 64;
    uint32_t reloc_count = 0;
    uint64_t raw_code_fnv1a = 0;
};
static_assert(sizeof(SymbolExtentHeader) == 24);

struct alignas(8) PackageSlotAssignment {
    uint32_t pkg_id = 0;
    uint32_t code_bytes = 0;
    uint32_t allocated_slot_bytes = 0;
    uint32_t pad_reserved = 0;
    uint64_t vaddr = 0;
    uint64_t file_offset = 0;
};
static_assert(sizeof(PackageSlotAssignment) == 32);

[[nodiscard]] constexpr uint32_t align_up_u32(uint32_t val, uint32_t align) noexcept {
    return (val + align - 1U) & ~(align - 1U);
}

class GlobalAddressMap {
public:
    static constexpr uint32_t kSlotAlignment = 64;

    void plan_deterministic_layout(std::span<const SymbolExtentHeader> extents,
                                   uint64_t base_vaddr = 0x40000000ULL) {
        base_vaddr_ = base_vaddr;
        slots_.resize(extents.size());
        uint64_t cur_off = 0;
        for (size_t i = 0; i < extents.size(); ++i) {
            const auto& ex = extents[i];
            const uint32_t slot_sz =
                align_up_u32(ex.code_bytes + ex.slack_reserve_bytes, kSlotAlignment);
            slots_[i] = PackageSlotAssignment{
                .pkg_id = ex.pkg_id,
                .code_bytes = ex.code_bytes,
                .allocated_slot_bytes = slot_sz,
                .pad_reserved = 0,
                .vaddr = base_vaddr + cur_off,
                .file_offset = cur_off,
            };
            cur_off += slot_sz;
        }
        total_image_bytes_ = cur_off;
    }

    // Attempts O(1) incremental code growth inside pre-reserved slack without shifting downstream vaddrs!
    [[nodiscard]] bool try_incremental_resize_in_slack(uint32_t pkg_id, uint32_t new_code_bytes) noexcept {
        if (pkg_id >= slots_.size()) return false;
        auto& sl = slots_[pkg_id];
        if (new_code_bytes > sl.allocated_slot_bytes) {
            return false;
        }
        sl.code_bytes = new_code_bytes;
        return true;
    }

    [[nodiscard]] const PackageSlotAssignment& slot(uint32_t pkg_id) const {
        return slots_.at(pkg_id);
    }

    [[nodiscard]] std::span<const PackageSlotAssignment> slots() const noexcept {
        return slots_;
    }

    [[nodiscard]] uint64_t total_image_bytes() const noexcept {
        return total_image_bytes_;
    }

    [[nodiscard]] uint64_t base_vaddr() const noexcept {
        return base_vaddr_;
    }

private:
    uint64_t base_vaddr_ = 0x40000000ULL;
    uint64_t total_image_bytes_ = 0;
    std::vector<PackageSlotAssignment> slots_;
};

class RemoteInPlaceRelocator {
public:
    // Applies REL32 / ABS64 relocations directly on the remote worker and pads remaining slack with 0xCC (INT3).
    [[nodiscard]] static std::vector<uint8_t> relocate_package_slot(
        uint32_t pkg_id,
        std::span<const uint8_t> raw_code,
        std::span<const RelocationEntry> relocs,
        std::span<const PackageSlotAssignment> global_slots) {
        if (pkg_id >= global_slots.size()) throw std::out_of_range("pkg_id out of range");
        const auto& my_slot = global_slots[pkg_id];
        if (raw_code.size() > my_slot.allocated_slot_bytes) {
            throw std::runtime_error("code exceeds allocated slack slot");
        }

        std::vector<uint8_t> out(my_slot.allocated_slot_bytes, 0xCCU);  // INT3 trap slack fill
        std::memcpy(out.data(), raw_code.data(), raw_code.size());

        for (const auto& rel : relocs) {
            const uint64_t target_vaddr =
                (rel.target_pkg_id < global_slots.size() ? global_slots[rel.target_pkg_id].vaddr : throw std::out_of_range("target_pkg_id out of range")) + static_cast<int64_t>(rel.addend);
            const uint64_t patch_vaddr = my_slot.vaddr + rel.patch_offset;

            if (rel.kind == RelocKind::Rel32CallOrJmp) {
                if (rel.patch_offset + 4U > raw_code.size()) {
                    throw std::runtime_error("REL32 patch out of bounds");
                }
                const int64_t disp64 =
                    static_cast<int64_t>(target_vaddr) - static_cast<int64_t>(patch_vaddr + 4U);
                if (disp64 < INT32_MIN || disp64 > INT32_MAX) {
                    throw std::runtime_error("REL32 displacement overflow");
                }
                const int32_t disp32 = static_cast<int32_t>(disp64);
                std::memcpy(out.data() + rel.patch_offset, &disp32, sizeof(disp32));
            } else if (rel.kind == RelocKind::Abs64Addr) {
                if (rel.patch_offset + 8U > raw_code.size()) {
                    throw std::runtime_error("ABS64 patch out of bounds");
                }
                std::memcpy(out.data() + rel.patch_offset, &target_vaddr, sizeof(target_vaddr));
            }
        }
        return out;
    }
};

class ParallelPwriteImageAssembler {
public:
    explicit ParallelPwriteImageAssembler(const std::string& image_path, uint64_t total_bytes) {
        fd_ = ::open(image_path.c_str(), O_CREAT | O_RDWR, 0755);
        if (fd_ < 0) throw std::runtime_error("open image failed");
        if (::ftruncate(fd_, static_cast<off_t>(total_bytes)) != 0) {
            ::close(fd_);
            throw std::runtime_error("ftruncate image failed");
        }
    }

    ~ParallelPwriteImageAssembler() {
        if (fd_ >= 0) ::close(fd_);
    }

    ParallelPwriteImageAssembler(const ParallelPwriteImageAssembler&) = delete;
    ParallelPwriteImageAssembler& operator=(const ParallelPwriteImageAssembler&) = delete;

    // Thread-safe lockless OS pwrite directly into pre-partitioned package file offset!
    void write_relocated_slot(uint64_t file_offset, std::span<const uint8_t> slot_bytes) const {
        size_t written = 0;
        while (written < slot_bytes.size()) {
            const ssize_t n = ::pwrite(
                fd_, slot_bytes.data() + written, slot_bytes.size() - written,
                static_cast<off_t>(file_offset + written));
            if (n <= 0) throw std::runtime_error("pwrite failed");
            written += static_cast<size_t>(n);
        }
    }

private:
    int fd_ = -1;
};

}  // namespace keel::compile_v3
