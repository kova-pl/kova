#pragma once

#include "keel/obs/mtls_transport.hpp"

namespace keel::obs {

struct ObsdConfig {
    MtlsEndpoint listen;
    MtlsCredentials tls;
    std::filesystem::path uds_dir;
    std::filesystem::path audit_log;
    std::size_t max_instances = 64;
    std::size_t max_tokens = 16384;
    std::chrono::milliseconds uds_timeout{100};
    // Optional audit write implementation. It receives the opened log fd and
    // returns the number of bytes written, or -1 on failure.
    std::function<std::ptrdiff_t(int, std::string_view)> audit_write;
};

class ObsdServer {
public:
    // The target stub and its Unix transport currently require POSIX.
    explicit ObsdServer(ObsdConfig config);
    ~ObsdServer();

    std::uint16_t port() const;
    // The caller owns the serving loop and calls serve_once serially.
    MtlsServerListener::Result serve_once(std::chrono::milliseconds timeout);

private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};

// Request the catalog of socket basenames usable as instance IDs. Manifest
// discovery needs no instance token. Use Client with a routed transport and
// the target's credentials for scheduler coverage and lease operations.
Response cluster_overview(Transport& transport, std::size_t max_tokens);

} // namespace keel::obs
