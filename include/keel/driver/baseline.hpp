#pragma once

#include "keel/common/json.hpp"

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cstdint>
#include <ctime>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <map>
#include <optional>
#include <set>
#include <sstream>
#include <string>
#include <string_view>
#include <system_error>
#include <tuple>
#include <utility>
#include <vector>

#if defined(_WIN32)
#include <process.h>
#include <windows.h>
#else
#include <unistd.h>
#endif

namespace keel::driver {

namespace baseline_detail {

namespace fs = std::filesystem;

inline std::string quote(std::string_view text) {
    std::string out = "\"";
    for (const unsigned char ch : text) {
        switch (ch) {
            case '"': out += "\\\""; break;
            case '\\': out += "\\\\"; break;
            case '\b': out += "\\b"; break;
            case '\f': out += "\\f"; break;
            case '\n': out += "\\n"; break;
            case '\r': out += "\\r"; break;
            case '\t': out += "\\t"; break;
            default:
                if (ch < 0x20) {
                    constexpr char hex[] = "0123456789abcdef";
                    out += "\\u00";
                    out += hex[(ch >> 4) & 0x0f];
                    out += hex[ch & 0x0f];
                } else {
                    out += static_cast<char>(ch);
                }
        }
    }
    out += '"';
    return out;
}

inline std::string trim(std::string_view text) {
    std::size_t begin = 0;
    while (begin < text.size() &&
           (text[begin] == ' ' || text[begin] == '\t' || text[begin] == '\r' || text[begin] == '\n')) {
        ++begin;
    }
    std::size_t end = text.size();
    while (end > begin &&
           (text[end - 1] == ' ' || text[end - 1] == '\t' || text[end - 1] == '\r' ||
            text[end - 1] == '\n')) {
        --end;
    }
    return std::string(text.substr(begin, end - begin));
}

inline std::string collapse_whitespace(std::string_view text) {
    std::string out;
    out.reserve(text.size());
    bool pending_space = false;
    for (const unsigned char ch : text) {
        if (ch == ' ' || ch == '\t' || ch == '\r' || ch == '\n') {
            pending_space = !out.empty();
            continue;
        }
        if (pending_space) out += ' ';
        pending_space = false;
        out += static_cast<char>(ch);
    }
    return out;
}

inline std::string today() {
    const auto now = std::chrono::system_clock::now();
    const std::time_t value = std::chrono::system_clock::to_time_t(now);
    std::tm local{};
#if defined(_WIN32)
    localtime_s(&local, &value);
#else
    localtime_r(&value, &local);
#endif
    char buffer[16];
    if (std::strftime(buffer, sizeof(buffer), "%Y-%m-%d", &local) == 0) return "unknown";
    return buffer;
}

inline bool atomic_write(const fs::path& path, std::string_view content, std::string& error) {
    static std::atomic<std::uint64_t> sequence{0};
    const auto id = sequence.fetch_add(1, std::memory_order_relaxed) + 1;
    const auto stamp = std::chrono::steady_clock::now().time_since_epoch().count();
#if defined(_WIN32)
    const auto process = static_cast<long long>(_getpid());
#else
    const auto process = static_cast<long long>(getpid());
#endif
    auto temporary = path;
    temporary += ".keel-baseline-" + std::to_string(process) + "-" +
        std::to_string(static_cast<unsigned long long>(stamp)) + "-" + std::to_string(id) + ".tmp";

    std::error_code ec;
    const auto parent = path.parent_path();
    if (!parent.empty()) {
        fs::create_directories(parent, ec);
        if (ec) {
            error = "cannot create " + parent.string() + ": " + ec.message();
            return false;
        }
    }
    {
        std::ofstream output(temporary, std::ios::binary | std::ios::trunc);
        output.write(content.data(), static_cast<std::streamsize>(content.size()));
        output.flush();
        if (!output) {
            error = "cannot write " + temporary.string();
            fs::remove(temporary, ec);
            return false;
        }
    }
#if defined(_WIN32)
    if (!MoveFileExW(temporary.c_str(), path.c_str(),
                     MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH)) {
        error = "cannot replace " + path.string();
        fs::remove(temporary, ec);
        return false;
    }
#else
    fs::rename(temporary, path, ec);
    if (ec) {
        error = "cannot replace " + path.string() + ": " + ec.message();
        fs::remove(temporary, ec);
        return false;
    }
#endif
    return true;
}

inline int json_integer(const common::Json& value, std::string_view key, int fallback = 0) {
    return static_cast<int>(value.at(key).number<int64_t>().value_or(fallback));
}

}  // namespace baseline_detail

struct BaselineEntry {
    std::string id;
    std::string rule;
    std::string file;
    std::string symbol;
    std::string status = "confirmed_ok";
    std::string reason;
    std::string confirmed_at;
};

struct BaselineLedger {
    int schema_version = 1;
    std::vector<BaselineEntry> entries;
    bool file_exists = false;

    [[nodiscard]] const BaselineEntry* find(std::string_view id) const {
        for (const auto& entry : entries) {
            if (entry.id == id) return &entry;
        }
        return nullptr;
    }

    void upsert(BaselineEntry entry) {
        for (auto& existing : entries) {
            if (existing.id != entry.id) continue;
            existing = std::move(entry);
            return;
        }
        entries.push_back(std::move(entry));
    }

    void prune(const std::map<std::string, bool>& valid_ids,
               const std::set<std::string>& analyzed_files) {
        entries.erase(std::remove_if(entries.begin(), entries.end(),
                                     [&](const BaselineEntry& entry) {
                                         return analyzed_files.contains(entry.file) &&
                                             !valid_ids.contains(entry.id);
                                     }),
                      entries.end());
    }
};

// 12 lower-case hex characters from a 64-bit FNV-1a digest. The input is
// deliberately line-number-free so moving a finding up or down the file does
// not invalidate a developer's confirmation.
[[nodiscard]] inline std::string baseline_finding_id(std::string_view relative_path,
                                                     std::string_view rule,
                                                     std::string_view symbol,
                                                     std::string_view normalized_snippet) {
    std::string material;
    material.reserve(relative_path.size() + rule.size() + symbol.size() +
                     normalized_snippet.size() + 3);
    material.append(relative_path);
    material += '|';
    material.append(rule);
    material += '|';
    material.append(symbol);
    material += '|';
    material.append(normalized_snippet);

    std::uint64_t hash = 1469598103934665603ULL;
    for (const unsigned char byte : material) {
        hash ^= byte;
        hash *= 1099511628211ULL;
    }
    hash &= 0x0000ffffffffffffULL;

    std::ostringstream out;
    out << std::hex << std::setfill('0') << std::setw(12) << hash;
    return out.str();
}

[[nodiscard]] inline std::string baseline_normalized_snippet(std::string_view line) {
    return baseline_detail::collapse_whitespace(baseline_detail::trim(line));
}

[[nodiscard]] inline std::string baseline_path_string(const std::filesystem::path& path) {
    return path.generic_string();
}

[[nodiscard]] inline std::filesystem::path baseline_path_for_project(
    const std::filesystem::path& project_root,
    const std::vector<std::string>& targets) {
    namespace fs = std::filesystem;
    if (!project_root.empty()) return project_root / "keel.baseline.json";
    if (!targets.empty()) {
        const fs::path first(targets.front());
        if (first.has_parent_path()) return first.parent_path() / "keel.baseline.json";
    }
    return fs::current_path() / "keel.baseline.json";
}

[[nodiscard]] inline bool read_baseline(const std::filesystem::path& path,
                                        BaselineLedger& ledger,
                                        std::string& error) {
    namespace fs = std::filesystem;
    error.clear();
    ledger = BaselineLedger{};
    std::error_code ec;
    ledger.file_exists = fs::is_regular_file(path, ec);
    if (!ledger.file_exists) return true;

    std::ifstream input(path, std::ios::binary);
    if (!input) {
        error = "cannot open " + path.string();
        return false;
    }
    std::ostringstream text;
    text << input.rdbuf();
    const auto contents = text.str();
    try {
        const auto root = common::JsonReader(contents).read();
        if (!std::holds_alternative<common::Json::Object>(root.value)) {
            error = path.string() + ": baseline root must be a JSON object";
            return false;
        }
        ledger.schema_version = baseline_detail::json_integer(root, "schema_version", 1);
        if (ledger.schema_version != 1) {
            error = path.string() + ": unsupported baseline schema_version " +
                std::to_string(ledger.schema_version);
            return false;
        }
        for (const auto& item : root.at("entries").items()) {
            BaselineEntry entry;
            entry.id = item.at("id").text();
            entry.rule = item.at("rule").text();
            entry.file = item.at("file").text();
            entry.symbol = item.at("symbol").text();
            entry.status = item.at("status").text("confirmed_ok");
            entry.reason = item.at("reason").text();
            entry.confirmed_at = item.at("confirmed_at").text();
            if (entry.id.empty()) {
                error = path.string() + ": baseline entry is missing its id";
                return false;
            }
            ledger.entries.push_back(std::move(entry));
        }
    } catch (const std::exception& exception) {
        error = path.string() + ": " + exception.what();
        return false;
    }
    return true;
}

[[nodiscard]] inline std::string render_baseline(const BaselineLedger& ledger) {
    auto entries = ledger.entries;
    std::ranges::sort(entries, [](const BaselineEntry& left, const BaselineEntry& right) {
        return std::tie(left.file, left.rule, left.symbol, left.id) <
            std::tie(right.file, right.rule, right.symbol, right.id);
    });
    entries.erase(std::unique(entries.begin(), entries.end(), [](const BaselineEntry& left,
                                                                 const BaselineEntry& right) {
                      return left.id == right.id;
                  }),
                  entries.end());

    std::ostringstream out;
    out << "{\n";
    out << "  \"schema_version\": " << ledger.schema_version << ",\n";
    out << "  \"entries\": [";
    if (entries.empty()) {
        out << "]\n";
        out << "}\n";
        return out.str();
    }
    out << '\n';
    for (std::size_t i = 0; i < entries.size(); ++i) {
        const auto& entry = entries[i];
        out << "    {\n";
        out << "      \"id\": " << baseline_detail::quote(entry.id) << ",\n";
        out << "      \"rule\": " << baseline_detail::quote(entry.rule) << ",\n";
        out << "      \"file\": " << baseline_detail::quote(entry.file) << ",\n";
        out << "      \"symbol\": " << baseline_detail::quote(entry.symbol) << ",\n";
        out << "      \"status\": " << baseline_detail::quote(entry.status) << ",\n";
        out << "      \"reason\": " << baseline_detail::quote(entry.reason) << ",\n";
        out << "      \"confirmed_at\": " << baseline_detail::quote(entry.confirmed_at) << '\n';
        out << "    }";
        if (i + 1 != entries.size()) out << ',';
        out << '\n';
    }
    out << "  ]\n";
    out << "}\n";
    return out.str();
}

[[nodiscard]] inline bool write_baseline(const std::filesystem::path& path,
                                         const BaselineLedger& ledger,
                                         std::string& error) {
    return baseline_detail::atomic_write(path, render_baseline(ledger), error);
}

[[nodiscard]] inline BaselineEntry make_baseline_entry(std::string id,
                                                       std::string rule,
                                                       std::string file,
                                                       std::string symbol,
                                                       std::string reason) {
    BaselineEntry entry;
    entry.id = std::move(id);
    entry.rule = std::move(rule);
    entry.file = std::move(file);
    entry.symbol = std::move(symbol);
    entry.status = "confirmed_ok";
    entry.reason = std::move(reason);
    entry.confirmed_at = baseline_detail::today();
    return entry;
}

}  // namespace keel::driver
