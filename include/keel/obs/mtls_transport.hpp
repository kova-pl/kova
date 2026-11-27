#pragma once

#include "keel/obs/obs_client.hpp"

#include <functional>

namespace keel::obs {

struct MtlsEndpoint {
    std::string host;
    std::uint16_t port = 0;
};

struct MtlsCredentials {
    std::string cert;
    std::string key;
    std::string ca;
};

// KeelObsWire v1 extensions used on the cluster connection. Local UDS frames
// retain zero flags and their existing payload layouts.
inline constexpr std::uint32_t obsd_instance_route = 1; // u8 name length, name, original request
inline constexpr std::uint32_t obsd_cluster_overview = 2; // Overview request with u64 token budget
inline constexpr std::uint32_t obsd_lease_duration = 4; // OpenLease reply with remaining ns in place of expiry

class MtlsClientTransport final : public Transport {
public:
    // The endpoint host is verified against the server certificate. A client
    // using Client selects an instance by its socket basename.
    MtlsClientTransport(MtlsEndpoint endpoint, MtlsCredentials credentials,
                        std::string instance_id = {},
                        std::chrono::milliseconds timeout = std::chrono::seconds(3));
    ~MtlsClientTransport() override;

    std::optional<std::size_t> exchange(std::span<const std::byte> request,
                                        std::span<std::byte> response) override;

private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};

class MtlsServerListener {
public:
    using Handler = std::function<std::optional<std::size_t>(
        std::string_view peer_cn, const Frame& request, std::span<std::byte> response)>;
    enum class Result { idle, rejected, served, io_error };

    // Port zero asks the OS to choose a port. Invalid TLS or listen
    // configuration throws std::runtime_error.
    MtlsServerListener(MtlsEndpoint endpoint, MtlsCredentials credentials,
                       std::chrono::milliseconds timeout = std::chrono::seconds(2));
    ~MtlsServerListener();
    std::uint16_t port() const;

    // Call serially. The handler runs only after mutual authentication and
    // frame validation and borrows its arguments for the duration of the call.
    Result serve_once(std::chrono::milliseconds accept_timeout, const Handler& handler);

private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};

} // namespace keel::obs
