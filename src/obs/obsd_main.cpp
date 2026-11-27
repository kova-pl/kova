#include "keel/obs/obsd_server.hpp"

#include <charconv>
#include <csignal>
#include <iostream>
#include <map>
#include <stdexcept>

namespace {

using keel::obs::MtlsEndpoint;
using keel::obs::ObsdConfig;

constexpr std::string_view usage =
    "Usage: keel-obsd --listen <host:port> --uds-dir <dir> --cert <pem> --key <pem>\n"
    "                 --ca <pem> --audit-log <jsonl> [--max-instances N] [--max-tokens N]\n"
    "       keel-obsd --help\n"
    "\n"
    "Use [host]:port for IPv6. Port 0 selects an ephemeral port.\n"
    "--max-instances  Limit cluster discovery to N sockets (default 64).\n"
    "--max-tokens     Cap the complete cluster overview JSON (default 16384 bytes).\n";

volatile std::sig_atomic_t stopping = 0;

void stop(int) { stopping = 1; }

template<class Number>
Number number(std::string_view text, std::string_view field) {
    Number value{};
    const auto [end, ec] = std::from_chars(text.data(), text.data() + text.size(), value);
    if (ec != std::errc{} || end != text.data() + text.size()) {
        throw std::invalid_argument("invalid " + std::string(field));
    }
    return value;
}

MtlsEndpoint endpoint(std::string_view address) {
    const auto delimiter = address.rfind(':');
    if (delimiter == address.npos || delimiter == 0) throw std::invalid_argument("expected --listen host:port");
    auto host = address.substr(0, delimiter);
    if (host.starts_with('[') && host.ends_with(']') && host.size() > 2) {
        host = host.substr(1, host.size() - 2);
    } else if (host.find_first_of("[]:") != host.npos) {
        throw std::invalid_argument("use --listen [host]:port for IPv6");
    }
    return {std::string(host), number<std::uint16_t>(address.substr(delimiter + 1), "listen port")};
}

ObsdConfig options(int argc, char** argv) {
    std::map<std::string_view, std::string_view> values;
    for (int i = 1; i < argc; ++i) {
        const std::string_view key = argv[i];
        if (key != "--listen" && key != "--uds-dir" && key != "--cert" && key != "--key" &&
            key != "--ca" && key != "--audit-log" && key != "--max-instances" && key != "--max-tokens") {
            throw std::invalid_argument("unknown option " + std::string(key));
        }
        if (++i == argc || std::string_view(argv[i]).empty() || std::string_view(argv[i]).starts_with("--")) {
            throw std::invalid_argument("missing value for " + std::string(key));
        }
        if (!values.emplace(key, argv[i]).second) throw std::invalid_argument("duplicate " + std::string(key));
    }
    const auto required = [&](std::string_view key) {
        const auto item = values.find(key);
        if (item == values.end()) throw std::invalid_argument("missing " + std::string(key));
        return std::string(item->second);
    };
    ObsdConfig config;
    config.listen = endpoint(required("--listen"));
    config.uds_dir = required("--uds-dir");
    config.tls = {required("--cert"), required("--key"), required("--ca")};
    config.audit_log = required("--audit-log");
    if (const auto it = values.find("--max-instances"); it != values.end()) {
        config.max_instances = number<std::size_t>(it->second, "--max-instances");
    }
    if (const auto it = values.find("--max-tokens"); it != values.end()) {
        config.max_tokens = number<std::size_t>(it->second, "--max-tokens");
    }
    return config;
}

} // namespace

int main(int argc, char** argv) {
    if (argc == 2 && std::string_view(argv[1]) == "--help") {
        std::cout << usage;
        return 0;
    }
    try {
        keel::obs::ObsdServer server(options(argc, argv));
        std::signal(SIGINT, stop);
        std::signal(SIGTERM, stop);
        std::cout << "keel-obsd listening on port " << server.port() << std::endl;
        while (!stopping) {
            server.serve_once(std::chrono::milliseconds(250));
        }
    } catch (const std::exception& error) {
        std::cerr << "keel-obsd: " << error.what() << '\n';
        return 1;
    }
}
