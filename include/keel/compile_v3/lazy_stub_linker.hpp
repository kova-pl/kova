#pragma once

#include "keel/compile_v3/remote_kbir_rpc.hpp"

#include <sys/mman.h>

#include <atomic>
#include <cstdint>
#include <cstring>
#include <mutex>
#include <span>
#include <stdexcept>
#include <vector>

namespace keel::compile_v3 {

inline constexpr uint64_t kLazyCasMagic = 0x5341435F595A414CULL;  // "LAZY_CAS"

struct alignas(8) CasPackageManifestEntry {
    uint32_t pkg_id = 0;
    uint32_t code_bytes = 0;
    uint64_t cas_fnv1a_digest = 0;
};
static_assert(sizeof(CasPackageManifestEntry) == 16);

struct alignas(8) LazyCasFetchRequest {
    uint64_t magic = kLazyCasMagic;
    uint32_t pkg_id = 0;
    uint32_t flags = 0;  // 0 = fetch, 1 = inject_corrupt_for_test, 9 = shutdown
    uint64_t expected_digest = 0;
};
static_assert(sizeof(LazyCasFetchRequest) == 24);

struct alignas(8) LazyCasFetchResponse {
    uint64_t magic = kLazyCasMagic;
    uint32_t status = 0;  // 0 = Ok, 1 = NotFound, 2 = DigestMismatch
    uint32_t code_bytes = 0;
    uint64_t actual_digest = 0;
};
static_assert(sizeof(LazyCasFetchResponse) == 24);

class StubPltRuntime {
public:
    using PkgEntryFn = int64_t (*)(int64_t);

    StubPltRuntime(uint16_t cas_port, std::span<const CasPackageManifestEntry> manifest)
        : manifest_(manifest.begin(), manifest.end()),
          slots_(manifest.size()) {
        for (auto& s : slots_) {
            s.fn_ptr.store(nullptr, std::memory_order_relaxed);
        }
        cas_fd_ = ::socket(AF_INET, SOCK_STREAM, 0);
        if (cas_fd_ < 0) throw std::runtime_error("CAS socket failed");
        enable_tcp_nodelay(cas_fd_);
        sockaddr_in addr{};
        addr.sin_family = AF_INET;
        addr.sin_port = htons(cas_port);
        addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        if (::connect(cas_fd_, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) != 0) {
            ::close(cas_fd_);
            throw std::runtime_error("CAS connect failed");
        }
    }

    ~StubPltRuntime() {
        for (const auto& m : mapped_pages_) {
            if (m.ptr != nullptr) {
                ::munmap(m.ptr, m.len);
            }
        }
        if (cas_fd_ >= 0) ::close(cas_fd_);
    }

    StubPltRuntime(const StubPltRuntime&) = delete;
    StubPltRuntime& operator=(const StubPltRuntime&) = delete;

    // Fast path: 1 lock-free atomic acquire load + indirect jump!
    // Cold path: fetches ONLY the missing package code block from Remote CAS, verifies digest, maps W^X, and patches PLT!
    [[nodiscard]] int64_t invoke(uint32_t pkg_id, int64_t arg) {
        if (pkg_id >= slots_.size()) {
            throw std::out_of_range("pkg_id out of range");
        }
        PkgEntryFn fn = slots_[pkg_id].fn_ptr.load(std::memory_order_acquire);
        if (fn == nullptr) {
            fn = materialize_on_demand(pkg_id, false);
        }
        return fn(arg);
    }

    // Verifies that corrupted CAS bytes are deterministically rejected before any W^X mapping!
    [[nodiscard]] bool verify_corrupt_cas_rejected(uint32_t pkg_id) {
        try {
            (void)materialize_on_demand(pkg_id, true);
            return false;
        } catch (const std::runtime_error&) {
            return true;
        }
    }

    [[nodiscard]] uint32_t fetched_packages() const noexcept {
        return fetched_pkgs_.load(std::memory_order_relaxed);
    }

    [[nodiscard]] size_t fetched_wire_bytes() const noexcept {
        return fetched_wire_bytes_.load(std::memory_order_relaxed);
    }

private:
    struct AtomicSlot {
        std::atomic<PkgEntryFn> fn_ptr{nullptr};
    };

    struct MappedRegion {
        void* ptr = nullptr;
        size_t len = 0;
    };

    PkgEntryFn materialize_on_demand(uint32_t pkg_id, bool inject_corrupt) {
        std::lock_guard<std::mutex> lk(mu_);
        if (!inject_corrupt) {
            PkgEntryFn existing = slots_[pkg_id].fn_ptr.load(std::memory_order_relaxed);
            if (existing != nullptr) return existing;
        }

        const auto& meta = manifest_[pkg_id];
        LazyCasFetchRequest req{
            .magic = kLazyCasMagic,
            .pkg_id = pkg_id,
            .flags = inject_corrupt ? 1U : 0U,
            .expected_digest = meta.cas_fnv1a_digest,
        };
        if (!socket_send_all(cas_fd_, &req, sizeof(req))) {
            throw std::runtime_error("CAS send failed");
        }

        LazyCasFetchResponse resp{};
        if (!socket_recv_all(cas_fd_, &resp, sizeof(resp)) || resp.magic != kLazyCasMagic ||
            resp.status != 0) {
            throw std::runtime_error("CAS response error");
        }

        std::vector<uint8_t> code(resp.code_bytes);
        if (resp.code_bytes > 0 && !socket_recv_all(cas_fd_, code.data(), code.size())) {
            throw std::runtime_error("CAS payload recv failed");
        }

        if (fnv1a_64(code) != meta.cas_fnv1a_digest) {
            throw std::runtime_error("CAS FNV-1a digest mismatch — refusing W^X map");
        }

        const size_t map_len = ((code.size() + 4095U) / 4096U) * 4096U;
        void* mem = ::mmap(nullptr, map_len, PROT_READ | PROT_WRITE,
                           MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        if (mem == MAP_FAILED) throw std::runtime_error("mmap failed");
        std::memcpy(mem, code.data(), code.size());
        __builtin___clear_cache(static_cast<char*>(mem), static_cast<char*>(mem) + code.size());
        if (::mprotect(mem, map_len, PROT_READ | PROT_EXEC) != 0) {
            ::munmap(mem, map_len);
            throw std::runtime_error("mprotect RX failed");
        }

        mapped_pages_.push_back(MappedRegion{mem, map_len});
        auto fn = reinterpret_cast<PkgEntryFn>(mem);
        slots_[pkg_id].fn_ptr.store(fn, std::memory_order_release);
        fetched_pkgs_.fetch_add(1, std::memory_order_relaxed);
        fetched_wire_bytes_.fetch_add(sizeof(req) + sizeof(resp) + code.size(),
                                      std::memory_order_relaxed);
        return fn;
    }

    std::vector<CasPackageManifestEntry> manifest_;
    std::vector<AtomicSlot> slots_;
    std::vector<MappedRegion> mapped_pages_;
    int cas_fd_ = -1;
    std::mutex mu_;
    std::atomic<uint32_t> fetched_pkgs_{0};
    std::atomic<size_t> fetched_wire_bytes_{0};
};

}  // namespace keel::compile_v3
