#include "keelc_client.hpp"

#include "keel/common/sha256.hpp"
#include "keel/obs/agent_stream.hpp"
#include "keel/runtime/rt_os_crypto.h"
#include "keel/sema/json.hpp"

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cstdlib>
#include <fstream>
#include <iterator>
#include <random>
#include <stdexcept>
#include <thread>

#if defined(_WIN32)
#include <windows.h>
#else
#include <cerrno>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <spawn.h>
#include <sys/socket.h>
#include <sys/wait.h>
#include <unistd.h>
#if defined(__APPLE__)
#include <crt_externs.h>
#include <mach-o/dyld.h>
#else
extern char** environ;
#endif
#endif

namespace keel::ui_tool {
namespace fs = std::filesystem;

fs::path executable_directory(const char* argv0) {
    fs::path executable;
#if defined(_WIN32)
    std::wstring buffer(32768, L'\0');
    const auto length = GetModuleFileNameW(nullptr, buffer.data(), static_cast<DWORD>(buffer.size()));
    if (length && length < buffer.size()) executable = buffer.substr(0, length);
#elif defined(__APPLE__)
    uint32_t size = 0;
    _NSGetExecutablePath(nullptr, &size);
    std::string buffer(size, '\0');
    if (size && _NSGetExecutablePath(buffer.data(), &size) == 0) executable = buffer.c_str();
#else
    std::error_code error;
    executable = fs::read_symlink("/proc/self/exe", error);
#endif
    if (executable.empty()) executable = argv0;
    return fs::weakly_canonical(executable).parent_path();
}

std::string read_file(const fs::path& path) {
    std::ifstream input(path, std::ios::binary);
    if (!input) throw std::runtime_error("cannot read " + path.string());
    return {std::istreambuf_iterator<char>(input), std::istreambuf_iterator<char>()};
}

void write_file(const fs::path& path, std::string_view contents) {
    std::ofstream output(path, std::ios::binary | std::ios::trunc);
    output.write(contents.data(), static_cast<std::streamsize>(contents.size()));
    output.close();
    if (!output) throw std::runtime_error("cannot write " + path.string());
}

ScratchDirectory::ScratchDirectory(const fs::path& parent) {
    std::random_device random;
    for (int attempt = 0; attempt < 32; ++attempt) {
        auto candidate = parent / ("keel-ui-" + std::to_string(random()) + "-" + std::to_string(random()));
        if (fs::create_directory(candidate)) {
            path_ = std::move(candidate);
            return;
        }
    }
    throw std::runtime_error("cannot create keel-ui scratch directory");
}

ScratchDirectory::~ScratchDirectory() {
    std::error_code ignored;
    fs::remove_all(path_, ignored);
}

ProcessOutput run_process(const fs::path& executable, const Arguments& args, const fs::path& cwd) {
    const auto program = executable.string();
    const auto directory = cwd.string();
    std::vector<const char*> argv{program.c_str()};
    for (const auto& arg : args) argv.push_back(arg.c_str());
    argv.push_back(nullptr);
    struct Capture {
        keel_process_output_t output{};
        ~Capture() { keel_process_output_destroy(&output); }
    } capture;
    if (keel_process_run_at(argv.data(), cwd.empty() ? nullptr : directory.c_str(),
                            SIZE_MAX, 0, nullptr, &capture.output) != 0) {
        return {126, {}, "keel-ui: cannot run " + program + "\n"};
    }
    const auto copy = [](const keel_process_bytes_t& bytes) {
        return bytes.len ? std::string(reinterpret_cast<const char*>(bytes.data), bytes.len) : std::string{};
    };
    const auto& output = capture.output;
    return {output.signal_num ? 128 + output.signal_num : static_cast<int>(output.exit_code),
            copy(output.stdout_bytes), copy(output.stderr_bytes)};
}

KeelcClient::KeelcClient(const fs::path& tool_directory) {
    if (const auto* env = std::getenv("KEELC_BIN"); env && *env) executable_ = env;
    else executable_ = tool_directory /
#if defined(_WIN32)
        "keelc.exe";
#else
        "keelc";
#endif
}

ProcessOutput KeelcClient::run(const Arguments& args) const {
    return run_process(executable_, args);
}

ProcessOutput KeelcClient::check(const fs::path& entry, const fs::path& output,
                                std::string_view target, std::string_view filter, bool json) const {
    fs::remove(output);
    Arguments args{"check", entry.string(), "--emit-analysis=" + output.string()};
    if (!target.empty()) args.push_back("--target=" + std::string(target));
    if (!filter.empty()) args.push_back("--analysis-filter=" + std::string(filter));
    if (json) args.emplace_back("--format=json");
    return run(args);
}

struct KeelcAnalysisWorker::Session {
    using Clock = std::chrono::steady_clock;
    uint64_t id = 0;
    std::string pending;

#if defined(_WIN32)
    HANDLE child = nullptr, input = nullptr, output = nullptr, write_event = nullptr;

    HANDLE open_stdin(SECURITY_ATTRIBUTES& inherit) {
        static std::atomic<uint64_t> sequence = 0;
        const auto name = L"\\\\.\\pipe\\keel-analysis-" + std::to_wstring(GetCurrentProcessId()) +
            L"-" + std::to_wstring(sequence.fetch_add(1, std::memory_order_relaxed));
        const auto writer = CreateNamedPipeW(name.c_str(),
            PIPE_ACCESS_OUTBOUND | FILE_FLAG_OVERLAPPED | FILE_FLAG_FIRST_PIPE_INSTANCE,
            PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
            1, 4096, 0, 0, nullptr);
        if (writer == INVALID_HANDLE_VALUE) return nullptr;
        input = writer;
        write_event = CreateEventW(nullptr, TRUE, FALSE, nullptr);
        if (!write_event) return nullptr;
        // Opening the client end also connects the new pipe instance.
        const auto reader = CreateFileW(name.c_str(), GENERIC_READ, 0, &inherit, OPEN_EXISTING,
                                       FILE_ATTRIBUTE_NORMAL, nullptr);
        return reader == INVALID_HANDLE_VALUE ? nullptr : reader;
    }

    bool start(const fs::path& compiler) {
        SECURITY_ATTRIBUTES inherit{sizeof(inherit), nullptr, TRUE};
        const auto child_read = open_stdin(inherit);
        HANDLE child_write = nullptr;
        const auto child_error = CreateFileW(L"NUL", GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE,
                                            &inherit, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr);
        bool ready = child_error != INVALID_HANDLE_VALUE && child_read &&
            CreatePipe(&output, &child_write, &inherit, 0) &&
            SetHandleInformation(output, HANDLE_FLAG_INHERIT, 0);
        if (ready) {
            STARTUPINFOW startup{};
            startup.cb = sizeof(startup);
            startup.dwFlags = STARTF_USESTDHANDLES;
            startup.hStdInput = child_read;
            startup.hStdOutput = child_write;
            startup.hStdError = child_error;
            PROCESS_INFORMATION process{};
            auto command = L"\"" + compiler.wstring() + L"\" check --analysis-worker";
            ready = CreateProcessW(nullptr, command.data(), nullptr, nullptr, TRUE, 0,
                                   nullptr, nullptr, &startup, &process);
            if (ready) {
                child = process.hProcess;
                CloseHandle(process.hThread);
            }
        }
        if (child_read) CloseHandle(child_read);
        if (child_write) CloseHandle(child_write);
        if (child_error != INVALID_HANDLE_VALUE) CloseHandle(child_error);
        return ready;
    }

    ~Session() {
        if (input) CloseHandle(input);
        if (output) CloseHandle(output);
        if (write_event) CloseHandle(write_event);
        if (child) {
            if (WaitForSingleObject(child, 100) == WAIT_TIMEOUT) {
                TerminateProcess(child, 1);
                WaitForSingleObject(child, INFINITE);
            }
            CloseHandle(child);
        }
    }

    bool send(std::string_view request, Clock::time_point deadline) {
        while (!request.empty()) {
            if (Clock::now() >= deadline) return false;
            OVERLAPPED operation{};
            operation.hEvent = write_event;
            if (!ResetEvent(write_event)) return false;
            DWORD sent = 0;
            const auto size = static_cast<DWORD>(std::min<size_t>(request.size(), 4096));
            if (!WriteFile(input, request.data(), size, nullptr, &operation)) {
                if (GetLastError() != ERROR_IO_PENDING) return false;
                const auto remaining = std::chrono::ceil<std::chrono::milliseconds>(deadline - Clock::now());
                const auto timeout = static_cast<DWORD>(std::clamp<int64_t>(remaining.count(), 0, INFINITE - 1));
                if (WaitForSingleObject(write_event, timeout) != WAIT_OBJECT_0) {
                    CancelIoEx(input, &operation);
                    // Drain completion before releasing the request buffer and OVERLAPPED.
                    GetOverlappedResult(input, &operation, &sent, TRUE);
                    return false;
                }
            }
            if (!GetOverlappedResult(input, &operation, &sent, FALSE) || sent == 0) return false;
            request.remove_prefix(sent);
        }
        return true;
    }

    bool receive(Clock::time_point deadline) {
        char buffer[4096];
        while (Clock::now() < deadline) {
            DWORD ready = 0;
            if (!PeekNamedPipe(output, nullptr, 0, nullptr, &ready, nullptr)) return false;
            if (ready) {
                DWORD received = 0;
                if (!ReadFile(output, buffer, std::min<DWORD>(ready, sizeof(buffer)), &received, nullptr) ||
                    received == 0) return false;
                pending.append(buffer, received);
                return true;
            }
            std::this_thread::sleep_for(std::chrono::milliseconds(2));
        }
        return false;
    }
#else
    pid_t child = -1;
    int channel = -1;

    bool start(const fs::path& compiler) {
        int io[2];
        if (socketpair(AF_UNIX, SOCK_STREAM, 0, io) != 0) return false;
        channel = io[0];
        bool ready = fcntl(channel, F_SETFL, O_NONBLOCK) == 0 &&
                     fcntl(channel, F_SETFD, FD_CLOEXEC) == 0;
#if defined(__APPLE__)
        const int no_sigpipe = 1;
        ready = ready && setsockopt(channel, SOL_SOCKET, SO_NOSIGPIPE, &no_sigpipe, sizeof(no_sigpipe)) == 0;
#endif
        posix_spawn_file_actions_t actions;
        if (ready && posix_spawn_file_actions_init(&actions) == 0) {
            ready = posix_spawn_file_actions_addclose(&actions, channel) == 0 &&
                posix_spawn_file_actions_adddup2(&actions, io[1], STDIN_FILENO) == 0 &&
                posix_spawn_file_actions_adddup2(&actions, io[1], STDOUT_FILENO) == 0 &&
                posix_spawn_file_actions_addclose(&actions, io[1]) == 0 &&
                posix_spawn_file_actions_addopen(&actions, STDERR_FILENO, "/dev/null", O_WRONLY, 0) == 0;
            if (ready) {
                auto program = compiler.string();
                char check[] = "check", worker[] = "--analysis-worker";
                char* argv[] = {program.data(), check, worker, nullptr};
#if defined(__APPLE__)
                auto** environment = *_NSGetEnviron();
#else
                auto** environment = environ;
#endif
                ready = posix_spawnp(&child, program.c_str(), &actions, nullptr, argv, environment) == 0;
                if (!ready) child = -1;
            }
            posix_spawn_file_actions_destroy(&actions);
        } else {
            ready = false;
        }
        close(io[1]);
        return ready;
    }

    ~Session() {
        if (channel >= 0) close(channel);
        if (child > 0) {
            // A failed or unresponsive worker must never block fallback.
            if (waitpid(child, nullptr, WNOHANG) == 0) kill(child, SIGKILL);
            while (waitpid(child, nullptr, 0) < 0 && errno == EINTR) {}
        }
    }

    bool wait_for(short events, Clock::time_point deadline) const {
        pollfd descriptor{channel, events, 0};
        for (;;) {
            const auto remaining = std::chrono::ceil<std::chrono::milliseconds>(deadline - Clock::now());
            if (remaining.count() <= 0) return false;
            const auto status = poll(&descriptor, 1, static_cast<int>(remaining.count()));
            if (status < 0 && errno == EINTR) continue;
            return status > 0 && (descriptor.revents & events);
        }
    }

    bool send(std::string_view request, Clock::time_point deadline) {
        while (!request.empty() && wait_for(POLLOUT, deadline)) {
#if defined(__APPLE__)
            const auto sent = ::send(channel, request.data(), request.size(), 0);
#else
            const auto sent = ::send(channel, request.data(), request.size(), MSG_NOSIGNAL);
#endif
            if (sent < 0 && (errno == EINTR || errno == EAGAIN)) continue;
            if (sent <= 0) return false;
            request.remove_prefix(static_cast<size_t>(sent));
        }
        return request.empty();
    }

    bool receive(Clock::time_point deadline) {
        char buffer[4096];
        while (wait_for(POLLIN, deadline)) {
            const auto received = recv(channel, buffer, sizeof(buffer), 0);
            if (received < 0 && (errno == EINTR || errno == EAGAIN)) continue;
            if (received <= 0) return false;
            pending.append(buffer, static_cast<size_t>(received));
            return true;
        }
        return false;
    }
#endif

    std::string exchange(std::string_view request, std::chrono::milliseconds timeout) {
        const auto deadline = Clock::now() + timeout;
        if (!send(request, deadline)) return {};
        constexpr size_t max_line = 16 * 1024 * 1024;
        while (pending.size() < max_line) {
            if (const auto newline = pending.find('\n'); newline != std::string::npos) {
                auto line = pending.substr(0, newline);
                pending.erase(0, newline + 1);
                return line;
            }
            if (!receive(deadline)) break;
        }
        return {};
    }
};

KeelcAnalysisWorker::KeelcAnalysisWorker(const KeelcClient& client, std::chrono::milliseconds timeout)
    : client_(client), timeout_(timeout) {}
KeelcAnalysisWorker::~KeelcAnalysisWorker() = default;

ProcessOutput KeelcAnalysisWorker::check(const fs::path& entry, const fs::path& output,
                                         std::string_view filter, const SourceOverlays& overlays,
                                         const std::vector<fs::path>& changed, bool referenced_contracts) {
    const auto one_shot = [&] {
        auto result = client_.check(entry, output, {}, filter);
        if (result.status != 0 || (filter != "x.ui.view" && filter != "x.ui.view,x.ui.state") ||
            !fs::is_regular_file(output)) return result;
        try {
            const auto bytes = read_file(output);
            const auto document = sema::JsonReader(bytes).read();
            if (document.at("schema").text() != "keel.analysis.v1" ||
                !std::holds_alternative<sema::Json::Array>(document.at("functions").value) ||
                !document.at("functions").items().empty()) return result;

            // Keep the qualified export (including state roots) unless the
            // retry actually recovers legacy built-in function annotations.
            const ScratchDirectory scratch;
            const auto alternate = scratch.path() / "analysis.json";
            auto retry = client_.check(entry, alternate, {}, "view");
            if (retry.status != 0 || !fs::is_regular_file(alternate)) return result;
            const auto legacy_bytes = read_file(alternate);
            const auto legacy = sema::JsonReader(legacy_bytes).read();
            const auto bare_view = [](const auto& function) {
                return std::ranges::any_of(function.at("annotations").items(), [](const auto& annotation) {
                    return annotation.at("name").text() == "view" && annotation.at("qualified_name").text() == "view";
                });
            };
            if (legacy.at("schema").text() != "keel.analysis.v1" ||
                !std::ranges::any_of(legacy.at("functions").items(), bare_view)) return result;

            // Older exports have no bundled marker. Verify against the
            // compiler's installed library or this checkout's bundled files.
            std::vector<fs::path> roots{fs::weakly_canonical(client_.executable()).parent_path().parent_path()};
#ifdef KEEL_UI_SOURCE_ROOT
            roots.emplace_back(KEEL_UI_SOURCE_ROOT);
#endif
            const auto directory = fs::is_directory(entry) ? entry : entry.parent_path();
            auto& bundled = retry.legacy_bundled_sources.emplace();
            for (const auto& source : legacy.at("sources").items()) {
                const auto id = source.at("id").number<int64_t>();
                if (!id || source.at("package").text() != "x.ui" || source.at("from_dependency").flag()) continue;
                std::error_code error;
                const auto path = fs::canonical(directory / source.at("path").text(), error);
                if (error) continue;
                for (const auto& root : roots) {
                    const auto library = fs::canonical(root / "x/ui", error);
                    if (error) continue;
                    const auto relative = path.lexically_relative(library);
                    if (relative.empty() || *relative.begin() == "..") continue;
                    if (common::sha256_hex(read_file(path)) == source.at("content_sha256").text()) {
                        bundled.push_back(*id);
                        break;
                    }
                }
            }
            write_file(output, legacy_bytes);
            return retry;
        } catch (const std::runtime_error&) {
            // Let the lowerer report invalid analysis.
        }
        return result;
    };

    // The worker takes a source file as its entry.
    if (fs::is_directory(entry)) return one_shot();
    if (!session_ && !unavailable_) {
        session_ = std::make_unique<Session>();
        if (!session_->start(client_.executable())) {
            session_.reset();
            unavailable_ = true;
        }
    }
    if (session_) {
        fs::remove(output);
        using obs::JsonValue;
        JsonValue::Object sources;
        for (const auto& [path, text] : overlays)
            sources.emplace_back(fs::absolute(path).string(), JsonValue::string(text));
        JsonValue::Array invalidated;
        for (const auto& path : changed)
            invalidated.push_back(JsonValue::string(fs::absolute(path).string()));
        const auto output_path = fs::absolute(output).string();
        const auto id = ++session_->id;
        JsonValue::Object fields{{"id", JsonValue::integer(id)},
            {"entry", JsonValue::string(fs::absolute(entry).string())},
            {"filter", JsonValue::string(std::string(filter))}, {"output", JsonValue::string(output_path)},
            {"overlays", JsonValue::object(std::move(sources))}, {"changed", JsonValue::array(std::move(invalidated))}};
        if (referenced_contracts) fields.emplace_back("referenced_contracts", JsonValue::boolean(true));
        const auto request = JsonValue::object(std::move(fields));
        const auto line = session_->exchange(request.serialize() + '\n', timeout_);
        try {
            const auto response = sema::JsonReader(line).read();
            const auto& ok = response.at("ok");
            if (response.at("id").number<uint64_t>() == id && std::holds_alternative<bool>(ok.value)) {
                if (!ok.flag())
                    return {1, {}, line + '\n'};
                if (response.at("output").text() == output_path && fs::is_regular_file(output)) return {0, {}, {}};
            }
        } catch (const std::runtime_error&) {
            // Older compilers may print usage instead of an NDJSON response.
        }
        session_.reset();
        unavailable_ = true;
    }
    return one_shot();
}

} // namespace keel::ui_tool
