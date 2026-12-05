#pragma once

#include <arpa/inet.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <sys/socket.h>
#include <unistd.h>

#include <cstdint>
#include <cstring>
#include <span>
#include <stdexcept>
#include <vector>

namespace keel::compile_v3 {

inline constexpr uint64_t kKbirRpcMagic = 0x5250435F4B424952ULL;  // "KBIR_CPR"

enum class RpcStatus : uint32_t {
    Ok = 0,
    BadMagic = 1,
    ChecksumMismatch = 2,
    MalformedPayload = 3,
};

struct alignas(8) KbirRpcRequestHeader {
    uint64_t magic = kKbirRpcMagic;
    uint32_t version = 1;
    uint32_t cgu_id = 0;
    uint32_t opt_level = 1;
    uint32_t payload_bytes = 0;
    uint64_t fnv1a_checksum = 0;
};
static_assert(sizeof(KbirRpcRequestHeader) == 32);

struct alignas(8) KbirRpcResponseHeader {
    uint64_t magic = kKbirRpcMagic;
    uint32_t status = static_cast<uint32_t>(RpcStatus::Ok);
    uint32_t cgu_id = 0;
    uint32_t code_bytes = 0;
    uint32_t worker_temp_files = 0;
    uint64_t code_checksum = 0;
    uint64_t worker_exec_ns = 0;
};
static_assert(sizeof(KbirRpcResponseHeader) == 40);

struct alignas(8) KbirLinearOp {
    int32_t scale = 1;
    int32_t bias = 0;
};
static_assert(sizeof(KbirLinearOp) == 8);

[[nodiscard]] inline uint64_t fnv1a_64(std::span<const uint8_t> data) noexcept {
    uint64_t h = 0xCBF29CE484222325ULL;
    for (uint8_t b : data) {
        h ^= static_cast<uint64_t>(b);
        h *= 0x100000001B3ULL;
    }
    return h;
}

inline bool socket_send_all(int fd, const void* buf, size_t len) noexcept {
    const auto* p = static_cast<const uint8_t*>(buf);
    size_t sent = 0;
    while (sent < len) {
        const ssize_t n = ::send(fd, p + sent, len - sent, MSG_NOSIGNAL);
        if (n <= 0) return false;
        sent += static_cast<size_t>(n);
    }
    return true;
}

inline bool socket_recv_all(int fd, void* buf, size_t len) noexcept {
    auto* p = static_cast<uint8_t*>(buf);
    size_t got = 0;
    while (got < len) {
        const ssize_t n = ::recv(fd, p + got, len - got, 0);
        if (n <= 0) return false;
        got += static_cast<size_t>(n);
    }
    return true;
}

inline void enable_tcp_nodelay(int fd) noexcept {
    int one = 1;
    (void)::setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
}

class StatelessKbirCodegenEngine {
public:
    // Directly emits standalone SysV x86_64 machine code in RAM for `int64_t fn(int64_t x)`
    // over a sequence of KbirLinearOp: acc = acc * scale + bias (zero disk touches, zero VFS!)
    [[nodiscard]] static std::vector<uint8_t> emit_x86_64_from_kbir(
        std::span<const uint8_t> kbir_payload) {
        if (kbir_payload.empty() || (kbir_payload.size() % sizeof(KbirLinearOp)) != 0) {
            return {};
        }
        const size_t n_ops = kbir_payload.size() / sizeof(KbirLinearOp);
        std::vector<uint8_t> code;
        code.reserve(16 + n_ops * 18);

        // mov rax, rdi  (48 89 F8)
        code.push_back(0x48);
        code.push_back(0x89);
        code.push_back(0xF8);

        for (size_t i = 0; i < n_ops; ++i) {
            KbirLinearOp op{};
            std::memcpy(&op, kbir_payload.data() + i * sizeof(KbirLinearOp), sizeof(KbirLinearOp));

            // imul rax, rax, imm32  (48 69 C0 <imm32>)
            code.push_back(0x48);
            code.push_back(0x69);
            code.push_back(0xC0);
            append_le32(code, static_cast<uint32_t>(op.scale));

            // add rax, imm32 (sign-extended: 48 05 <imm32>)
            code.push_back(0x48);
            code.push_back(0x05);
            append_le32(code, static_cast<uint32_t>(op.bias));

            // xor rax, rdi (48 31 F8) -> mix input bits like HIR arithmetic block
            code.push_back(0x48);
            code.push_back(0x31);
            code.push_back(0xF8);
        }

        // ret (C3)
        code.push_back(0xC3);
        return code;
    }

private:
    static void append_le32(std::vector<uint8_t>& out, uint32_t v) {
        out.push_back(static_cast<uint8_t>(v & 0xFFU));
        out.push_back(static_cast<uint8_t>((v >> 8U) & 0xFFU));
        out.push_back(static_cast<uint8_t>((v >> 16U) & 0xFFU));
        out.push_back(static_cast<uint8_t>((v >> 24U) & 0xFFU));
    }
};

class RemoteKbirRpcClient {
public:
    explicit RemoteKbirRpcClient(uint16_t port) {
        fd_ = ::socket(AF_INET, SOCK_STREAM, 0);
        if (fd_ < 0) throw std::runtime_error("socket failed");
        enable_tcp_nodelay(fd_);
        sockaddr_in addr{};
        addr.sin_family = AF_INET;
        addr.sin_port = htons(port);
        addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        if (::connect(fd_, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) != 0) {
            ::close(fd_);
            throw std::runtime_error("connect failed");
        }
    }

    ~RemoteKbirRpcClient() {
        if (fd_ >= 0) ::close(fd_);
    }

    RemoteKbirRpcClient(const RemoteKbirRpcClient&) = delete;
    RemoteKbirRpcClient& operator=(const RemoteKbirRpcClient&) = delete;

    RpcStatus call_codegen(
        uint32_t cgu_id,
        std::span<const uint8_t> kbir_slice,
        std::vector<uint8_t>& out_code,
        KbirRpcResponseHeader& out_hdr,
        bool corrupt_checksum_for_test = false) {
        KbirRpcRequestHeader req{};
        req.cgu_id = cgu_id;
        req.payload_bytes = static_cast<uint32_t>(kbir_slice.size());
        req.fnv1a_checksum = fnv1a_64(kbir_slice) ^ (corrupt_checksum_for_test ? 0x1ULL : 0x0ULL);

        if (!socket_send_all(fd_, &req, sizeof(req))) return RpcStatus::MalformedPayload;
        if (!kbir_slice.empty() && !socket_send_all(fd_, kbir_slice.data(), kbir_slice.size())) {
            return RpcStatus::MalformedPayload;
        }
        if (!socket_recv_all(fd_, &out_hdr, sizeof(out_hdr))) return RpcStatus::MalformedPayload;
        if (out_hdr.magic != kKbirRpcMagic) return RpcStatus::BadMagic;
        const auto st = static_cast<RpcStatus>(out_hdr.status);
        if (st != RpcStatus::Ok) return st;

        out_code.resize(out_hdr.code_bytes);
        if (out_hdr.code_bytes > 0 && !socket_recv_all(fd_, out_code.data(), out_code.size())) {
            return RpcStatus::MalformedPayload;
        }
        if (fnv1a_64(out_code) != out_hdr.code_checksum) {
            return RpcStatus::ChecksumMismatch;
        }
        return RpcStatus::Ok;
    }

private:
    int fd_ = -1;
};

}  // namespace keel::compile_v3
