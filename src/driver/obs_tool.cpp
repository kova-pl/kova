#include "keel/build/options.hpp"
#include "keel/build/registry.hpp"
#include "keel/obs/obsd_server.hpp"
#include "keel/common/json.hpp"

#include <algorithm>
#include <array>
#include <charconv>
#include <cstdlib>
#include <fstream>
#include <iostream>
#include <iterator>
#include <map>
#include <stdexcept>

namespace keel::driver {
namespace {

using obs::Opcode;
using obs::Status;
constexpr std::string_view usage =
    "usage: keelc obs {overview|probe open|drill-down|causal-slice|probe close} --target <target> [--json]\n"
    "       Target a Unix socket or https://host[:port][/instance] with --cert <pem> --key <pem> --ca <pem>.\n"
    "       HTTPS overview without an instance lists the cluster. Use a socket basename to route to an instance.\n"
    "       Set KEEL_OBS_TOKEN for instance requests. Target and build ID can also come from\n"
    "       KEEL_OBS_TARGET and KEEL_OBS_BUILD_ID.\n"
    "       probe open --plan <json> --idempotency-key <key> [--ttl 15s] [--audit <file>]\n"
    "       drill-down --lease <id> --entity <id:generation> [--max-tokens <n>]\n"
    "       causal-slice --lease <id> --request-tag <id> [--max-tokens <n>]\n"
    "       probe close --lease <id>\n";

std::string env(const char* name) {
    const auto* value = std::getenv(name);
    return value ? value : "";
}

template<class T>
T number(std::string_view text) {
    T value{};
    const auto result = std::from_chars(text.data(), text.data() + text.size(), value);
    if (result.ec != std::errc{} || result.ptr != text.data() + text.size())
        throw std::invalid_argument("invalid numeric observability argument");
    return value;
}

template<size_t Size>
std::array<std::byte, Size> hex(std::string_view input, bool zero_pad = false) {
    if (input.empty() || (input.size() & 1) || input.size() > Size * 2 || (!zero_pad && input.size() != Size * 2))
        throw std::invalid_argument("invalid observability identity length");
    std::array<std::byte, Size> output{};
    for (size_t i = 0; i < input.size() / 2; ++i) {
        const auto* current = input.data() + i * 2;
        unsigned byte = 0;
        const auto result = std::from_chars(current, current + 2, byte, 16);
        if (result.ec != std::errc{} || result.ptr != current + 2)
            throw std::invalid_argument("observability identities must be hexadecimal");
        output[i] = static_cast<std::byte>(byte);
    }
    return output;
}

std::pair<obs::MtlsEndpoint, std::string> tls_target(std::string_view url) {
    url.remove_prefix(std::string_view("https://").size());
    const auto slash = url.find('/');
    auto authority = url.substr(0, slash);
    auto instance = slash == url.npos ? std::string_view{} : url.substr(slash + 1);
    if (url.find_first_of("@?#\\ \t\r\n") != url.npos || instance.find('/') != instance.npos)
        throw std::invalid_argument("expected https://host[:port][/instance]");

    std::string_view host, port;
    if (authority.starts_with('[')) {
        const auto end = authority.find(']');
        if (end == authority.npos) throw std::invalid_argument("missing ']' in IPv6 observability target");
        host = authority.substr(1, end - 1);
        port = authority.substr(end + 1);
    } else {
        const auto colon = authority.find(':');
        host = authority.substr(0, colon);
        if (colon != authority.npos) port = authority.substr(colon);
    }
    if (host.empty() || host.find_first_of("[]") != host.npos || (!port.empty() && !port.starts_with(':')))
        throw std::invalid_argument("expected https://host[:port][/instance]");
    const auto endpoint_port = port.empty() ? std::uint16_t{443} : number<std::uint16_t>(port.substr(1));
    if (!endpoint_port) throw std::invalid_argument("observability target port must be nonzero");
    return {{std::string(host), endpoint_port}, std::string(instance)};
}

std::array<std::byte, KEEL_OBS_BUILD_ID_BYTES> instance_id(obs::Transport& transport) {
    std::array<std::byte, obs::header_size> request;
    std::array<std::byte, obs::header_size + sizeof(keel_obs_manifest_t)> reply;
    (void)obs::encode_frame({Opcode::get_manifest, 0, 1, Status::ok, {}}, request);
    const auto count = transport.exchange(request, reply);
    if (count) {
        const auto frame = obs::decode_frame(std::span(reply).first(*count));
        if (frame && frame->opcode == Opcode::get_manifest && frame->request_id == 1 &&
            frame->status == Status::ok && frame->payload.size() == sizeof(keel_obs_manifest_t)) {
            std::array<std::byte, KEEL_OBS_BUILD_ID_BYTES> id;
            std::ranges::copy(frame->payload.first(id.size()), id.begin());
            return id;
        }
    }
    throw std::runtime_error("cannot read observability instance build ID");
}

int print_response(const obs::Response& response) {
    if (!response.json.empty()) std::cout << response.json << '\n';
    return response.status == Status::ok || response.status == Status::partial ? 0 : 1;
}

std::uint32_t parse_ttl(std::string_view text) {
    if (text.ends_with("ms")) return number<std::uint32_t>(text.substr(0, text.size() - 2));
    if (text.ends_with('s')) {
        const auto seconds = number<std::uint32_t>(text.substr(0, text.size() - 1));
        if (seconds <= UINT32_MAX / 1000) return seconds * 1000;
    }
    throw std::invalid_argument("TTL requires a duration in s or ms");
}

obs::Response open_probe(obs::Client& client, const std::string& file, std::string_view key, std::uint32_t ttl) {
    std::ifstream input(file, std::ios::binary);
    if (!input) throw std::runtime_error("cannot read observability lease plan");
    const std::string text{std::istreambuf_iterator<char>(input), std::istreambuf_iterator<char>()};
    const auto plan = common::JsonReader(text).read();
    const auto site_id = plan.at("site_id").number<std::uint32_t>();
    const auto* rows = std::get_if<common::Json::Array>(&plan.at("instructions").value);
    if (!site_id || !rows || rows->empty() || rows->size() > KEEL_OBS_PRED_MAX)
        throw std::invalid_argument("lease plan requires site_id and a bounded instructions array");
    const auto scalar = []<class T>(const common::Json& row, std::string_view field) -> T {
        if (row.at(field).source.empty()) return 0;
        return number<T>(row.at(field).source);
    };
    std::vector<obs::PredicateInstruction> instructions;
    for (const auto& row : *rows) {
        instructions.push_back({scalar.operator()<uint8_t>(row, "op"), scalar.operator()<uint8_t>(row, "dst"),
            scalar.operator()<uint8_t>(row, "src0"), scalar.operator()<uint8_t>(row, "src1"),
            scalar.operator()<uint32_t>(row, "field_idx"), scalar.operator()<int64_t>(row, "imm")});
    }
    return client.open_lease({*site_id, instructions}, ttl, hex<16>(build::blake3_hex(key).substr(0, 32)));
}

} // namespace

int run_obs_cli(int argc, char** argv) {
    if (argc < 3 || std::string_view(argv[2]) == "--help" || std::string_view(argv[2]) == "-h") {
        std::cout << usage;
        return argc < 3 ? 2 : 0;
    }
    try {
        std::string_view command = argv[2];
        int index = 3;
        if (command == "probe" && index < argc) command = argv[index++];
        const std::map<std::string_view, Opcode> commands{{"overview", Opcode::overview}, {"open", Opcode::open_lease},
            {"drill-down", Opcode::drill_down}, {"causal-slice", Opcode::causal_slice}, {"close", Opcode::close_lease}};
        if (!commands.contains(command)) throw std::invalid_argument("unknown observability command");
        std::map<std::string_view, std::string> values;
        for (; index < argc; ++index) {
            const std::string_view arg = argv[index];
            if (arg == "--json") continue;
            if (arg == "--help") {
                std::cout << usage;
                return 0;
            }
            const auto equals = arg.find('=');
            const auto key = arg.substr(0, equals);
            static constexpr std::string_view options[]{"--target", "--token", "--build-id", "--audit", "--lease",
                "--max-tokens", "--entity", "--request-tag", "--plan", "--ttl", "--idempotency-key",
                "--cert", "--key", "--ca"};
            if (std::ranges::find(options, key) == std::end(options) || values.contains(key))
                throw std::invalid_argument("invalid observability option " + std::string(key));
            if (equals != arg.npos) values[key] = arg.substr(equals + 1);
            else if (index + 1 < argc && !std::string_view(argv[index + 1]).starts_with("--")) values[key] = argv[++index];
            if (values[key].empty()) throw std::invalid_argument("missing value for " + std::string(key));
        }
        const auto value = [&](std::string_view key, std::string fallback = {}) {
            const auto found = values.find(key);
            return found == values.end() ? fallback : found->second;
        };
        const auto required = [&](std::string_view key) {
            auto result = value(key);
            if (result.empty()) throw std::invalid_argument("missing " + std::string(key));
            return result;
        };
        auto target = value("--target", env("KEEL_OBS_TARGET"));
        const auto budget = number<size_t>(value("--max-tokens", "1200"));
        std::unique_ptr<obs::Transport> transport;
        std::string audit_name;
        if (target.starts_with("https://")) {
            auto [endpoint, instance] = tls_target(target);
            if (instance.empty() && command != "overview")
                throw std::invalid_argument("HTTPS probe commands require an instance in the target URL");
            audit_name = instance + ".audit";
            transport = std::make_unique<obs::MtlsClientTransport>(std::move(endpoint),
                obs::MtlsCredentials{required("--cert"), required("--key"), required("--ca")}, instance);
            if (instance.empty()) return print_response(obs::cluster_overview(*transport, budget));
        } else {
            if (target.starts_with("unix://")) target.erase(0, 7);
            else if (target.contains("://")) throw std::invalid_argument("unsupported observability target scheme");
            if (target.empty()) throw std::invalid_argument("observability requires a Unix socket or HTTPS target");
            if (values.contains("--cert") || values.contains("--key") || values.contains("--ca"))
                throw std::invalid_argument("--cert, --key and --ca require an HTTPS target");
            audit_name = target + ".audit";
            transport = std::make_unique<obs::UnixTransport>(target);
        }
        obs::Credentials credentials;
        credentials.token = hex<KEEL_OBS_TOKEN_BYTES>(value("--token", env("KEEL_OBS_TOKEN")));
        const auto build_id = value("--build-id", env("KEEL_OBS_BUILD_ID"));
        credentials.build_id = build_id.empty() ? instance_id(*transport) : hex<KEEL_OBS_BUILD_ID_BYTES>(build_id, true);
        obs::Client client(*transport, credentials, value("--audit", std::move(audit_name)));
        const auto lease = [&] { return number<uint64_t>(required("--lease")); };
        obs::Response response{};
        switch (commands.at(command)) {
        case Opcode::overview:
            response = client.overview(budget);
            break;
        case Opcode::open_lease:
            response = open_probe(client, required("--plan"), required("--idempotency-key"), parse_ttl(value("--ttl", "15s")));
            break;
        case Opcode::drill_down: {
            const auto entity = required("--entity");
            const auto split = entity.find(':');
            if (split == entity.npos) throw std::invalid_argument("entity requires id:generation");
            const auto id = std::string_view(entity);
            response = client.drill_down(lease(), number<uint64_t>(id.substr(0, split)), number<uint32_t>(id.substr(split + 1)), budget);
            break;
        }
        case Opcode::causal_slice:
            response = client.causal_slice(lease(), number<uint64_t>(required("--request-tag")), budget);
            break;
        case Opcode::close_lease:
            response = client.close_lease(lease());
            break;
        default: return 2;
        }
        return print_response(response);
    } catch (const std::exception& error) {
        std::cerr << "error: " << error.what() << '\n';
        return 2;
    }
}

}  // namespace keel::driver
