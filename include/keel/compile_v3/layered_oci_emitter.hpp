#pragma once

#include "keel/compile_v3/remote_kbir_rpc.hpp"

#include <array>
#include <cstdio>
#include <cstdint>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <span>
#include <sstream>
#include <stdexcept>
#include <string>
#include <vector>

namespace keel::compile_v3 {

// Self-contained FIPS 180-4 SHA-256 streaming calculator (zero OpenSSL build dependency)
class Sha256Hasher {
public:
    Sha256Hasher() noexcept { reset(); }

    void reset() noexcept {
        state_ = {0x6a09e667U, 0xbb67ae85U, 0x3c6ef372U, 0xa54ff53aU,
                  0x510e527fU, 0x9b05688cU, 0x1f83d9abU, 0x5be0cd19U};
        bit_len_ = 0;
        buf_len_ = 0;
    }

    void update(std::span<const uint8_t> data) noexcept {
        for (uint8_t b : data) {
            buf_[buf_len_++] = b;
            if (buf_len_ == 64) {
                transform(buf_.data());
                bit_len_ += 512;
                buf_len_ = 0;
            }
        }
    }

    [[nodiscard]] std::array<uint8_t, 32> finalize() noexcept {
        const uint64_t total_bits = bit_len_ + static_cast<uint64_t>(buf_len_) * 8ULL;
        buf_[buf_len_++] = 0x80U;
        if (buf_len_ > 56) {
            while (buf_len_ < 64) buf_[buf_len_++] = 0;
            transform(buf_.data());
            buf_len_ = 0;
        }
        while (buf_len_ < 56) buf_[buf_len_++] = 0;
        for (int i = 7; i >= 0; --i) {
            buf_[buf_len_++] = static_cast<uint8_t>((total_bits >> (i * 8)) & 0xFFU);
        }
        transform(buf_.data());

        std::array<uint8_t, 32> out{};
        for (size_t i = 0; i < 8; ++i) {
            out[i * 4 + 0] = static_cast<uint8_t>((state_[i] >> 24U) & 0xFFU);
            out[i * 4 + 1] = static_cast<uint8_t>((state_[i] >> 16U) & 0xFFU);
            out[i * 4 + 2] = static_cast<uint8_t>((state_[i] >> 8U) & 0xFFU);
            out[i * 4 + 3] = static_cast<uint8_t>(state_[i] & 0xFFU);
        }
        return out;
    }

    [[nodiscard]] static std::string hex_digest(std::span<const uint8_t> bytes) {
        Sha256Hasher h;
        h.update(bytes);
        const auto raw = h.finalize();
        static constexpr char kHex[] = "0123456789abcdef";
        std::string s;
        s.reserve(64);
        for (uint8_t b : raw) {
            s.push_back(kHex[(b >> 4U) & 0xFU]);
            s.push_back(kHex[b & 0xFU]);
        }
        return s;
    }

private:
    static constexpr uint32_t rotr(uint32_t x, uint32_t n) noexcept {
        return (x >> n) | (x << (32U - n));
    }

    void transform(const uint8_t block[64]) noexcept {
        static constexpr std::array<uint32_t, 64> k = {
            0x428a2f98U, 0x71374491U, 0xb5c0fbcfU, 0xe9b5dba5U, 0x3956c25bU, 0x59f111f1U, 0x923f82a4U, 0xab1c5ed5U,
            0xd807aa98U, 0x12835b01U, 0x243185beU, 0x550c7dc3U, 0x72be5d74U, 0x80deb1feU, 0x9bdc06a7U, 0xc19bf174U,
            0xe49b69c1U, 0xefbe4786U, 0x0fc19dc6U, 0x240ca1ccU, 0x2de92c6fU, 0x4a7484aaU, 0x5cb0a9dcU, 0x76f988daU,
            0x983e5152U, 0xa831c66dU, 0xb00327c8U, 0xbf597fc7U, 0xc6e00bf3U, 0xd5a79147U, 0x06ca6351U, 0x14292967U,
            0x27b70a85U, 0x2e1b2138U, 0x4d2c6dfcU, 0x53380d13U, 0x650a7354U, 0x766a0abbU, 0x81c2c92eU, 0x92722c85U,
            0xa2bfe8a1U, 0xa81a664bU, 0xc24b8b70U, 0xc76c51a3U, 0xd192e819U, 0xd6990624U, 0xf40e3585U, 0x106aa070U,
            0x19a4c116U, 0x1e376c08U, 0x2748774cU, 0x34b0bcb5U, 0x391c0cb3U, 0x4ed8aa4aU, 0x5b9cca4fU, 0x682e6ff3U,
            0x748f82eeU, 0x78a5636fU, 0x84c87814U, 0x8cc70208U, 0x90befffaU, 0xa4506cebU, 0xbef9a3f7U, 0xc67178f2U};

        uint32_t w[64]{};
        for (int i = 0; i < 16; ++i) {
            w[i] = (static_cast<uint32_t>(block[i * 4 + 0]) << 24U) |
                   (static_cast<uint32_t>(block[i * 4 + 1]) << 16U) |
                   (static_cast<uint32_t>(block[i * 4 + 2]) << 8U) |
                   static_cast<uint32_t>(block[i * 4 + 3]);
        }
        for (int i = 16; i < 64; ++i) {
            const uint32_t s0 = rotr(w[i - 15], 7U) ^ rotr(w[i - 15], 18U) ^ (w[i - 15] >> 3U);
            const uint32_t s1 = rotr(w[i - 2], 17U) ^ rotr(w[i - 2], 19U) ^ (w[i - 2] >> 10U);
            w[i] = w[i - 16] + s0 + w[i - 7] + s1;
        }

        uint32_t a = state_[0], b = state_[1], c = state_[2], d = state_[3];
        uint32_t e = state_[4], f = state_[5], g = state_[6], h = state_[7];
        for (int i = 0; i < 64; ++i) {
            const uint32_t S1 = rotr(e, 6U) ^ rotr(e, 11U) ^ rotr(e, 25U);
            const uint32_t ch = (e & f) ^ ((~e) & g);
            const uint32_t temp1 = h + S1 + ch + k[static_cast<size_t>(i)] + w[i];
            const uint32_t S0 = rotr(a, 2U) ^ rotr(a, 13U) ^ rotr(a, 22U);
            const uint32_t maj = (a & b) ^ (a & c) ^ (b & c);
            const uint32_t temp2 = S0 + maj;
            h = g;
            g = f;
            f = e;
            e = d + temp1;
            d = c;
            c = b;
            b = a;
            a = temp1 + temp2;
        }
        state_[0] += a; state_[1] += b; state_[2] += c; state_[3] += d;
        state_[4] += e; state_[5] += f; state_[6] += g; state_[7] += h;
    }

    std::array<uint32_t, 8> state_{};
    std::array<uint8_t, 64> buf_{};
    uint64_t bit_len_ = 0;
    size_t buf_len_ = 0;
};

// Deterministic POSIX ustar single/multi-file layer builder (mtime=0, uid=0, gid=0)
class DeterministicUstarBuilder {
public:
    void add_file(const std::string& rel_path, std::span<const uint8_t> content, uint32_t mode = 0755U) {
        if (rel_path.size() >= 100) {
            throw std::runtime_error("ustar rel_path exceeds 99 chars");
        }
        std::array<uint8_t, 512> hdr{};
        std::memcpy(hdr.data(), rel_path.data(), rel_path.size());
        write_octal(hdr.data() + 100, 8, mode);
        write_octal(hdr.data() + 108, 8, 0);  // uid = 0
        write_octal(hdr.data() + 116, 8, 0);  // gid = 0
        write_octal(hdr.data() + 124, 12, content.size());
        write_octal(hdr.data() + 136, 12, 0);  // deterministic mtime = 0
        std::memset(hdr.data() + 148, ' ', 8);  // checksum placeholder
        hdr[156] = '0';                         // regular file
        std::memcpy(hdr.data() + 257, "ustar", 6);
        hdr[263] = '0';
        hdr[264] = '0';
        std::memcpy(hdr.data() + 265, "root", 4);
        std::memcpy(hdr.data() + 297, "root", 4);

        uint32_t csum = 0;
        for (uint8_t b : hdr) csum += b;
        std::snprintf(reinterpret_cast<char*>(hdr.data() + 148), 7, "%06o", csum);
        hdr[154] = '\0';
        hdr[155] = ' ';

        tar_.insert(tar_.end(), hdr.begin(), hdr.end());
        tar_.insert(tar_.end(), content.begin(), content.end());
        const size_t rem = content.size() % 512U;
        if (rem != 0) {
            tar_.insert(tar_.end(), 512U - rem, 0U);
        }
    }

    [[nodiscard]] std::vector<uint8_t> finish() const {
        std::vector<uint8_t> out = tar_;
        out.insert(out.end(), 1024U, 0U);  // 2 empty 512B blocks = POSIX EOF
        return out;
    }

private:
    static void write_octal(uint8_t* dst, size_t width, uint64_t val) noexcept {
        char tmp[32]{};
        std::snprintf(tmp, sizeof(tmp), "%0*llo", static_cast<int>(width - 1),
                      static_cast<unsigned long long>(val));
        std::memcpy(dst, tmp, width - 1);
        dst[width - 1] = '\0';
    }

    std::vector<uint8_t> tar_;
};

struct OciLayerInput {
    std::string container_rel_path;
    std::vector<uint8_t> file_bytes;
    uint32_t mode = 0755U;
    // Optional pre-materialized SDK/lockfile layer descriptor (skips re-tarring & re-hashing unchanged base layers!)
    std::string cached_layer_sha256;
    size_t cached_layer_size = 0;
};

struct OciEmitSummary {
    std::array<std::string, 4> layer_sha256;
    std::array<size_t, 4> layer_sizes{};
    std::string config_sha256;
    std::string manifest_sha256;
    size_t newly_written_blob_bytes = 0;
};

class LayeredOciImageEmitter {
public:
    // Emits a compliant 4-layer OCI Image Layout v1.1, reusing already-materialized frozen base layer blobs in O(1)
    [[nodiscard]] static OciEmitSummary emit_4layer_layout(
        const std::filesystem::path& out_dir,
        const std::array<OciLayerInput, 4>& layers_in,
        const std::string& entrypoint_path = "/usr/bin/app_service") {
        namespace fs = std::filesystem;
        const fs::path blob_dir = out_dir / "blobs" / "sha256";
        fs::create_directories(blob_dir);

        if (!fs::exists(out_dir / "oci-layout")) {
            write_bytes_file(out_dir / "oci-layout",
                             as_span("{\"imageLayoutVersion\":\"1.0.0\"}\n"));
        }

        OciEmitSummary sum{};
        for (size_t i = 0; i < 4; ++i) {
            if (!layers_in[i].cached_layer_sha256.empty() &&
                fs::exists(blob_dir / layers_in[i].cached_layer_sha256)) {
                sum.layer_sha256[i] = layers_in[i].cached_layer_sha256;
                sum.layer_sizes[i] = layers_in[i].cached_layer_size;
                continue;
            }
            DeterministicUstarBuilder ub;
            ub.add_file(layers_in[i].container_rel_path, layers_in[i].file_bytes, layers_in[i].mode);
            const auto tar_bytes = ub.finish();
            sum.layer_sha256[i] = Sha256Hasher::hex_digest(tar_bytes);
            sum.layer_sizes[i] = tar_bytes.size();
            const fs::path bp = blob_dir / sum.layer_sha256[i];
            if (!fs::exists(bp)) {
                write_bytes_file(bp, tar_bytes);
                sum.newly_written_blob_bytes += tar_bytes.size();
            }
        }

        std::ostringstream cfg;
        cfg << "{\"architecture\":\"amd64\",\"os\":\"linux\","
            << "\"config\":{\"Entrypoint\":[\"" << entrypoint_path << "\"]},"
            << "\"rootfs\":{\"type\":\"layers\",\"diff_ids\":[";
        for (size_t i = 0; i < 4; ++i) {
            if (i > 0) cfg << ",";
            cfg << "\"sha256:" << sum.layer_sha256[i] << "\"";
        }
        cfg << "]}}\n";
        const std::string cfg_str = cfg.str();
        sum.config_sha256 = Sha256Hasher::hex_digest(as_span(cfg_str));
        write_bytes_file(blob_dir / sum.config_sha256, as_span(cfg_str));
        sum.newly_written_blob_bytes += cfg_str.size();

        std::ostringstream mf;
        mf << "{\"schemaVersion\":2,"
           << "\"mediaType\":\"application/vnd.oci.image.manifest.v1+json\","
           << "\"config\":{\"mediaType\":\"application/vnd.oci.image.config.v1+json\","
           << "\"digest\":\"sha256:" << sum.config_sha256 << "\",\"size\":" << cfg_str.size() << "},"
           << "\"layers\":[";
        for (size_t i = 0; i < 4; ++i) {
            if (i > 0) mf << ",";
            mf << "{\"mediaType\":\"application/vnd.oci.image.layer.v1.tar\","
               << "\"digest\":\"sha256:" << sum.layer_sha256[i] << "\","
               << "\"size\":" << sum.layer_sizes[i] << "}";
        }
        mf << "]}\n";
        const std::string mf_str = mf.str();
        sum.manifest_sha256 = Sha256Hasher::hex_digest(as_span(mf_str));
        write_bytes_file(blob_dir / sum.manifest_sha256, as_span(mf_str));
        sum.newly_written_blob_bytes += mf_str.size();

        std::ostringstream idx;
        idx << "{\"schemaVersion\":2,"
            << "\"mediaType\":\"application/vnd.oci.image.index.v1+json\","
            << "\"manifests\":[{\"mediaType\":\"application/vnd.oci.image.manifest.v1+json\","
            << "\"digest\":\"sha256:" << sum.manifest_sha256 << "\","
            << "\"size\":" << mf_str.size() << "}]}\n";
        write_bytes_file(out_dir / "index.json", as_span(idx.str()));
        return sum;
    }

    struct PushStats {
        uint32_t skipped_blobs = 0;
        uint32_t uploaded_blobs = 0;
        size_t uploaded_wire_bytes = 0;
    };

    [[nodiscard]] static PushStats push_layout_to_registry(
        uint16_t registry_port,
        const std::filesystem::path& layout_dir,
        const OciEmitSummary& sum) {
        int fd = ::socket(AF_INET, SOCK_STREAM, 0);
        if (fd < 0) throw std::runtime_error("registry socket failed");
        enable_tcp_nodelay(fd);
        sockaddr_in addr{};
        addr.sin_family = AF_INET;
        addr.sin_port = htons(registry_port);
        addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        if (::connect(fd, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) != 0) {
            ::close(fd);
            throw std::runtime_error("registry connect failed");
        }

        PushStats st{};
        std::vector<std::string> digests = {
            sum.layer_sha256[0], sum.layer_sha256[1], sum.layer_sha256[2], sum.layer_sha256[3],
            sum.config_sha256, sum.manifest_sha256};

        for (const auto& hex : digests) {
            char head_msg[65];
            head_msg[0] = 'H';
            std::memcpy(head_msg + 1, hex.data(), 64);
            if (!socket_send_all(fd, head_msg, 65)) throw std::runtime_error("HEAD send failed");
            char exists = '0';
            if (!socket_recv_all(fd, &exists, 1)) throw std::runtime_error("HEAD recv failed");
            if (exists == '1') {
                ++st.skipped_blobs;
                continue;
            }
            const auto blob_bytes = read_bytes_file(layout_dir / "blobs" / "sha256" / hex);
            char put_hdr[69];
            put_hdr[0] = 'P';
            std::memcpy(put_hdr + 1, hex.data(), 64);
            const uint32_t sz = static_cast<uint32_t>(blob_bytes.size());
            std::memcpy(put_hdr + 65, &sz, 4);
            if (!socket_send_all(fd, put_hdr, 69) ||
                (!blob_bytes.empty() && !socket_send_all(fd, blob_bytes.data(), blob_bytes.size()))) {
                throw std::runtime_error("PUT send failed");
            }
            char ack = '0';
            if (!socket_recv_all(fd, &ack, 1) || ack != 'K') {
                throw std::runtime_error("PUT ack failed");
            }
            ++st.uploaded_blobs;
            st.uploaded_wire_bytes += 69U + blob_bytes.size();
        }
        ::close(fd);
        return st;
    }

private:
    static std::span<const uint8_t> as_span(const std::string& s) noexcept {
        return {reinterpret_cast<const uint8_t*>(s.data()), s.size()};
    }

    static void write_bytes_file(const std::filesystem::path& p, std::span<const uint8_t> data) {
        std::ofstream f(p, std::ios::binary | std::ios::trunc);
        if (!f) throw std::runtime_error("write_bytes_file failed");
        f.write(reinterpret_cast<const char*>(data.data()), static_cast<std::streamsize>(data.size()));
    }

    static std::vector<uint8_t> read_bytes_file(const std::filesystem::path& p) {
        std::ifstream f(p, std::ios::binary | std::ios::ate);
        if (!f) throw std::runtime_error("read_bytes_file failed");
        const auto sz = static_cast<size_t>(f.tellg());
        std::vector<uint8_t> buf(sz);
        f.seekg(0);
        if (sz > 0) f.read(reinterpret_cast<char*>(buf.data()), static_cast<std::streamsize>(sz));
        return buf;
    }
};

}  // namespace keel::compile_v3
