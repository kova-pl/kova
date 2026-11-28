#pragma once

#include <chrono>
#include <cstdint>
#include <filesystem>
#include <map>
#include <memory>
#include <optional>
#include <string>
#include <string_view>
#include <vector>

namespace keel::ui_tool {

using Arguments = std::vector<std::string>;
using SourceOverlays = std::map<std::string, std::string>;

struct ProcessOutput {
    int status;
    std::string out, err;
    // Present only when the bare-filter retry recovered legacy view functions.
    std::optional<std::vector<int64_t>> legacy_bundled_sources = {};
};

std::filesystem::path executable_directory(const char* argv0);
ProcessOutput run_process(const std::filesystem::path& executable, const Arguments& args,
                          const std::filesystem::path& cwd = {});
std::string read_file(const std::filesystem::path& path);
void write_file(const std::filesystem::path& path, std::string_view contents);

class ScratchDirectory {
public:
    explicit ScratchDirectory(const std::filesystem::path& parent = std::filesystem::temp_directory_path());
    ~ScratchDirectory();
    ScratchDirectory(const ScratchDirectory&) = delete;
    ScratchDirectory& operator=(const ScratchDirectory&) = delete;

    const std::filesystem::path& path() const { return path_; }

private:
    std::filesystem::path path_;
};

class KeelcClient {
public:
    explicit KeelcClient(const std::filesystem::path& tool_directory);
    ProcessOutput run(const Arguments& args) const;
    ProcessOutput check(const std::filesystem::path& entry, const std::filesystem::path& output,
                        std::string_view target = {}, std::string_view filter = {},
                        bool json = false) const;
    const std::filesystem::path& executable() const { return executable_; }

private:
    std::filesystem::path executable_;
};

class KeelcAnalysisWorker {
public:
    explicit KeelcAnalysisWorker(const KeelcClient& client,
                                 std::chrono::milliseconds timeout = std::chrono::seconds(30));
    ~KeelcAnalysisWorker();
    ProcessOutput check(const std::filesystem::path& entry, const std::filesystem::path& output,
                        std::string_view filter, const SourceOverlays& overlays = {},
                        const std::vector<std::filesystem::path>& changed = {},
                        bool referenced_contracts = false);

private:
    struct Session;
    const KeelcClient& client_;
    std::chrono::milliseconds timeout_;
    std::unique_ptr<Session> session_;
    bool unavailable_ = false;
};

} // namespace keel::ui_tool
