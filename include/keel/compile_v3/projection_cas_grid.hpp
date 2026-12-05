#pragma once

#include "keel/compile_v3/spot_hedged_scheduler.hpp"

#include <fcntl.h>
#include <unistd.h>

#include <algorithm>
#include <cstdio>
#include <cstdint>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <span>
#include <string>
#include <vector>

namespace keel::compile_v3 {

inline constexpr uint64_t kProjCasMagic = 0x5341435F4A4F5250ULL;  // "PROJ_CAS"

struct alignas(8) ProjectedFieldAccess {
    uint32_t struct_type_id = 0;
    uint32_t field_name_id = 0;
    uint32_t byte_offset = 0;
    uint32_t reserved_pad = 0;
    uint64_t field_type_hash = 0;
};
static_assert(sizeof(ProjectedFieldAccess) == 24);

struct alignas(8) ProjectedFnSigAccess {
    uint32_t fn_symbol_id = 0;
    uint32_t reserved_pad = 0;
    uint64_t abi_sig_hash = 0;
};
static_assert(sizeof(ProjectedFnSigAccess) == 16);

struct alignas(8) ProjectionCasKey {
    uint64_t hi = 0;
    uint64_t lo = 0;

    [[nodiscard]] bool operator==(const ProjectionCasKey&) const noexcept = default;

    [[nodiscard]] std::string to_hex() const {
        char buf[33]{};
        std::snprintf(buf, sizeof(buf), "%016llx%016llx",
                      static_cast<unsigned long long>(hi),
                      static_cast<unsigned long long>(lo));
        return std::string(buf, 32);
    }
};
static_assert(sizeof(ProjectionCasKey) == 16);

class ProjectionCasKeyBuilder {
public:
    // Computes deterministic 128-bit ProjectionCasKey over ONLY the sorted fields (including ABI byte_offset!)
    // and function signatures actually referenced by a CGU.
    [[nodiscard]] static ProjectionCasKey compute_key(
        uint64_t local_hir_body_hash,
        std::span<const ProjectedFieldAccess> touched_fields,
        std::span<const ProjectedFnSigAccess> touched_fns) {
        std::vector<ProjectedFieldAccess> fields(touched_fields.begin(), touched_fields.end());
        std::sort(fields.begin(), fields.end(),
                  [](const ProjectedFieldAccess& a, const ProjectedFieldAccess& b) {
                      if (a.struct_type_id != b.struct_type_id) return a.struct_type_id < b.struct_type_id;
                      if (a.field_name_id != b.field_name_id) return a.field_name_id < b.field_name_id;
                      return a.byte_offset < b.byte_offset;
                  });

        std::vector<ProjectedFnSigAccess> fns(touched_fns.begin(), touched_fns.end());
        std::sort(fns.begin(), fns.end(),
                  [](const ProjectedFnSigAccess& a, const ProjectedFnSigAccess& b) {
                      return a.fn_symbol_id < b.fn_symbol_id;
                  });

        uint64_t h1 = 0xCBF29CE484222325ULL ^ local_hir_body_hash;
        uint64_t h2 = splitmix64_hash(local_hir_body_hash ^ 0xA5A55A5AA5A55A5AULL);

        auto mix_bytes = [&](const void* ptr, size_t len) {
            const auto* p = static_cast<const uint8_t*>(ptr);
            for (size_t i = 0; i < len; ++i) {
                h1 = (h1 ^ static_cast<uint64_t>(p[i])) * 0x100000001B3ULL;
                h2 = splitmix64_hash(h2 ^ (static_cast<uint64_t>(p[i]) + i));
            }
        };

        for (const auto& f : fields) mix_bytes(&f, sizeof(f));
        for (const auto& fn : fns) mix_bytes(&fn, sizeof(fn));
        return ProjectionCasKey{.hi = h1, .lo = h2};
    }
};

struct alignas(8) SpotRamRingWireHdr {
    uint64_t magic = kProjCasMagic;
    uint32_t op = 0;  // 1 = GET, 2 = PUT, 9 = SHUTDOWN
    uint32_t payload_bytes = 0;
    ProjectionCasKey key{};
};
static_assert(sizeof(SpotRamRingWireHdr) == 32);

struct GridLookupStats {
    uint32_t l1_linkat_hits = 0;
    uint32_t l2_spot_ram_hits = 0;
    uint32_t cache_misses_compiled = 0;
    size_t disk_bytes_written = 0;
};

class ProjectionCasGridClient {
public:
    ProjectionCasGridClient(std::filesystem::path l1_cas_dir,
                            std::vector<SpotWorkerEndpoint> l2_spot_nodes)
        : l1_dir_(std::move(l1_cas_dir)),
          ring_(std::move(l2_spot_nodes), 1.25) {
        std::filesystem::create_directories(l1_dir_);
    }

    // Looks up `key` across L1 (local hardlink `linkat`) -> L2 (Consistent-Hash Spot RAM Ring over TCP).
    // Returns true and populates `out_code` (or hardlinks `materialize_target` with 0 byte copies) on hit!
    [[nodiscard]] bool lookup_and_materialize(const ProjectionCasKey& key,
                                              const std::filesystem::path& materialize_target,
                                              std::vector<uint8_t>* out_code,
                                              GridLookupStats& stats) {
        namespace fs = std::filesystem;
        const fs::path l1_blob = l1_dir_ / key.to_hex();

        // Tier 1: L1 Local NVMe CAS -> Zero-Copy POSIX `linkat()` hardlink (zero byte reads when materializing to disk!)
        if (fs::exists(l1_blob)) {
            if (!materialize_target.empty()) {
                ::unlink(materialize_target.c_str());
                if (::linkat(AT_FDCWD, l1_blob.c_str(), AT_FDCWD, materialize_target.c_str(), 0) == 0) {
                    ++stats.l1_linkat_hits;
                    if (out_code != nullptr) read_file_into(l1_blob, *out_code);
                    return true;
                }
            } else {
                ++stats.l1_linkat_hits;
                if (out_code != nullptr) read_file_into(l1_blob, *out_code);
                return true;
            }
        }

        // Tier 2: L2 Same-AZ Consistent-Hash Spot RAM Ring over TCP!
        auto [primary_idx, secondary_idx] = ring_.acquire_primary_and_secondary(key.hi ^ key.lo);
        (void)secondary_idx;
        const auto ep = ring_.worker_info(primary_idx);
        ring_.release_inflight(primary_idx);

        std::vector<uint8_t> fetched;
        std::vector<uint8_t>& dst = (out_code != nullptr) ? *out_code : fetched;
        if (query_l2_ram_node(ep.port, key, dst)) {
            ++stats.l2_spot_ram_hits;
            populate_l1_and_link(l1_blob, materialize_target, dst, stats);
            return true;
        }
        return false;
    }

    void store_compiled_artifact(const ProjectionCasKey& key,
                                 const std::filesystem::path& materialize_target,
                                 std::span<const uint8_t> code,
                                 GridLookupStats& stats) {
        const auto l1_blob = l1_dir_ / key.to_hex();
        populate_l1_and_link(l1_blob, materialize_target, code, stats);

        auto [primary_idx, secondary_idx] = ring_.acquire_primary_and_secondary(key.hi ^ key.lo);
        (void)secondary_idx;
        const auto ep = ring_.worker_info(primary_idx);
        ring_.release_inflight(primary_idx);
        (void)put_l2_ram_node(ep.port, key, code);
    }

private:
    static void read_file_into(const std::filesystem::path& p, std::vector<uint8_t>& out) {
        std::ifstream f(p, std::ios::binary | std::ios::ate);
        const auto sz = static_cast<size_t>(f.tellg());
        out.resize(sz);
        f.seekg(0);
        if (sz > 0) f.read(reinterpret_cast<char*>(out.data()), static_cast<std::streamsize>(sz));
    }

    static void populate_l1_and_link(const std::filesystem::path& l1_blob,
                                     const std::filesystem::path& materialize_target,
                                     std::span<const uint8_t> code,
                                     GridLookupStats& stats) {
        if (!std::filesystem::exists(l1_blob)) {
            std::ofstream f(l1_blob, std::ios::binary | std::ios::trunc);
            f.write(reinterpret_cast<const char*>(code.data()), static_cast<std::streamsize>(code.size()));
            stats.disk_bytes_written += code.size();
        }
        if (!materialize_target.empty()) {
            ::unlink(materialize_target.c_str());
            (void)::linkat(AT_FDCWD, l1_blob.c_str(), AT_FDCWD, materialize_target.c_str(), 0);
        }
    }

    static bool query_l2_ram_node(uint16_t port, const ProjectionCasKey& key, std::vector<uint8_t>& out_code) {
        int fd = ::socket(AF_INET, SOCK_STREAM, 0);
        if (fd < 0) return false;
        enable_tcp_nodelay(fd);
        sockaddr_in addr{};
        addr.sin_family = AF_INET;
        addr.sin_port = htons(port);
        addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        if (::connect(fd, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) != 0) {
            ::close(fd);
            return false;
        }
        SpotRamRingWireHdr req{.magic = kProjCasMagic, .op = 1, .payload_bytes = 0, .key = key};
        if (!socket_send_all(fd, &req, sizeof(req))) {
            ::close(fd);
            return false;
        }
        SpotRamRingWireHdr resp{};
        if (!socket_recv_all(fd, &resp, sizeof(resp)) || resp.magic != kProjCasMagic || resp.op != 200) {
            ::close(fd);
            return false;
        }
        out_code.resize(resp.payload_bytes);
        const bool ok = (resp.payload_bytes == 0) || socket_recv_all(fd, out_code.data(), out_code.size());
        ::close(fd);
        return ok;
    }

    static bool put_l2_ram_node(uint16_t port, const ProjectionCasKey& key, std::span<const uint8_t> code) {
        int fd = ::socket(AF_INET, SOCK_STREAM, 0);
        if (fd < 0) return false;
        enable_tcp_nodelay(fd);
        sockaddr_in addr{};
        addr.sin_family = AF_INET;
        addr.sin_port = htons(port);
        addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        if (::connect(fd, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) != 0) {
            ::close(fd);
            return false;
        }
        SpotRamRingWireHdr req{
            .magic = kProjCasMagic,
            .op = 2,
            .payload_bytes = static_cast<uint32_t>(code.size()),
            .key = key,
        };
        const bool ok = socket_send_all(fd, &req, sizeof(req)) &&
                        (code.empty() || socket_send_all(fd, code.data(), code.size()));
        SpotRamRingWireHdr ack{};
        (void)socket_recv_all(fd, &ack, sizeof(ack));
        ::close(fd);
        return ok;
    }

    std::filesystem::path l1_dir_;
    BoundedLoadConsistentHashRing ring_;
};

}  // namespace keel::compile_v3
