#pragma once

#include "json_string.hpp"

#if !KEEL_HOST_ONLY
#include "semantic_tooling.hpp"
#include "keel/driver/query_session.hpp"
#include "keel/frontend/formatter.hpp"
#endif

#include "keel/codegen/kir_backend.h"
#include "keel/driver/stage1_bridge.hpp"
#include "keel/common/json.hpp"

#include <algorithm>
#include <cctype>
#include <charconv>
#include <cstdint>
#include <filesystem>
#include <fstream>
#include <ios>
#include <istream>
#include <iterator>
#include <limits>
#include <map>
#include <memory>
#include <optional>
#include <ostream>
#include <set>
#include <string>
#include <string_view>
#include <tuple>
#include <unordered_map>
#include <utility>
#include <vector>

namespace keel::driver {

namespace fs = std::filesystem;

class LanguageServer {
public:
#if KEEL_HOST_ONLY
    LanguageServer(std::istream& input, std::ostream& output)
        : input_(input), output_(output) {}
#else
    LanguageServer(std::istream& input, std::ostream& output, SemanticQueryOptions options)
        : input_(input), output_(output), options_(std::move(options)),
          stage1_(has_stage1_analyzer()) {}
#endif

    int run() {
        while (const auto frame = read_frame()) {
            sema::Json message;
            try {
                message = sema::JsonReader(*frame).read();
            } catch (const std::runtime_error&) {
                error("null", -32700, "Parse error");
                continue;
            }
            if (dispatch(message)) return shutdown_ ? 0 : 1;
        }
        return shutdown_ ? 0 : 1;
    }

private:
    using Json = sema::Json;

    struct Position {
        std::size_t line = 0;
        std::size_t character = 0;
    };

    struct Range {
        Position start;
        Position end;
    };

    struct Document {
        std::string uri;
        int64_t version = 0;
    };

    struct CachedSnapshot {
        std::uint64_t revision = 0;
        std::string root;
        std::shared_ptr<Stage1Snapshot> snapshot;
    };

    struct Analysis {
        std::string root;
        std::shared_ptr<Stage1Snapshot> snapshot;
    };

    struct Text;

    struct WorkspaceFileState {
        std::uintmax_t size = 0;
        fs::file_time_type modified{};

        bool operator==(const WorkspaceFileState&) const = default;
    };

    struct WorkspaceSymbolEntry {
        std::string name;
        std::string qualified_name;
        std::string kind;
        std::string owner;
        std::string container;
        std::string file;
        int64_t offset = 0;
        int64_t length = 0;
    };

    struct WorkspaceIndex {
        std::uint64_t revision = 0;
        std::vector<WorkspaceSymbolEntry> symbols;
        std::map<std::string, std::shared_ptr<Text>> sources;
        std::map<std::string, WorkspaceFileState> disk_files;
    };

    struct IndexToken {
        std::string_view text;
        std::size_t offset = 0;
        std::size_t line = 0;
        bool identifier = false;
    };

    struct Occurrence {
        std::string file;
        int64_t offset = 0;
        int64_t length = 0;
        std::string name;
        std::string kind;
        std::string type;
        std::string target_file;
        int64_t target_offset = 0;
        std::string target_name;
        std::string target_kind;
        const Stage1Symbol* symbol = nullptr;
        bool reference = false;
    };

    struct VariantSpan {
        std::string name;
        std::size_t name_offset = 0;
        std::size_t name_length = 0;
        std::size_t start = 0;
        std::size_t end = 0;
    };

    struct Text {
        std::string data;
        std::vector<std::size_t> starts;

        explicit Text(std::string value) : data(std::move(value)) {
            starts.push_back(0);
            for (std::size_t i = 0; i < data.size(); ++i)
                if (data[i] == '\n') starts.push_back(i + 1);
        }

        static std::size_t width(unsigned char first) {
            if (first < 0xc0) return 1;
            if (first < 0xe0) return 2;
            if (first < 0xf0) return 3;
            return 4;
        }

        std::size_t line_col_offset(std::size_t line1, std::size_t col1) const {
            if (line1 == 0 || line1 > starts.size()) return data.size();
            const auto base = starts[line1 - 1];
            const auto offset = base + (col1 > 0 ? col1 - 1 : 0);
            return std::min(offset, data.size());
        }

        Position position(std::size_t offset) const {
            offset = std::min(offset, data.size());
            const auto it = std::upper_bound(starts.begin(), starts.end(), offset);
            const auto line = static_cast<std::size_t>(it - starts.begin()) - 1;
            std::size_t units = 0;
            for (std::size_t i = starts[line]; i < offset;) {
                const auto width_ = width(static_cast<unsigned char>(data[i]));
                units += width_ == 4 ? 2 : 1;
                i += std::min(width_, offset - i);
            }
            return {line, units};
        }

        std::optional<std::size_t> offset_at(Position point) const {
            if (point.line >= starts.size()) return data.size();
            const auto begin = starts[point.line];
            auto end = point.line + 1 < starts.size() ? starts[point.line + 1] : data.size();
            while (end > begin && (data[end - 1] == '\n' || data[end - 1] == '\r')) --end;
            std::size_t i = begin;
            std::size_t units = 0;
            while (i < end && units < point.character) {
                const auto width_ = width(static_cast<unsigned char>(data[i]));
                units += width_ == 4 ? 2 : 1;
                i += std::min(width_, end - i);
            }
            return i;
        }

        std::size_t units(std::size_t offset, std::size_t length) const {
            const auto limit = std::min(offset + length, data.size());
            std::size_t result = 0;
            for (std::size_t i = offset; i < limit;) {
                const auto width_ = width(static_cast<unsigned char>(data[i]));
                result += width_ == 4 ? 2 : 1;
                i += std::min(width_, limit - i);
            }
            return result;
        }
    };

    std::istream& input_;
    std::ostream& output_;
#if !KEEL_HOST_ONLY
    SemanticQueryOptions options_;
    SemanticQuerySession session_;
#endif
    SourceOverlay overlay_;
    std::map<std::string, Document> documents_;
    std::map<std::string, std::string> original_uris_;
    std::map<std::string, CachedSnapshot> cache_;
    std::optional<WorkspaceIndex> workspace_index_;
    std::string workspace_root_;
    std::uint64_t revision_ = 1;
#if !KEEL_HOST_ONLY
    bool stage1_;
#endif
    bool initialized_ = false;
    bool shutdown_ = false;

    // ── Transport ────────────────────────────────────────────────────────────

    std::optional<std::string> read_frame() {
        std::optional<std::size_t> length;
        std::string line;
        std::size_t header_bytes = 0;
        while (std::getline(input_, line)) {
            header_bytes += line.size() + 1;
            if (header_bytes > 8192) return std::nullopt;
            if (line.ends_with('\r')) line.pop_back();
            if (line.empty()) break;
            const auto colon = line.find(':');
            if (colon == std::string::npos) return std::nullopt;
            auto name = line.substr(0, colon);
            for (auto& c : name) c = static_cast<char>(std::tolower(static_cast<unsigned char>(c)));
            if (name != "content-length") continue;
            if (length) return std::nullopt;
            const auto first = line.find_first_not_of(" \t", colon + 1);
            if (first == std::string::npos) return std::nullopt;
            const auto last = line.find_last_not_of(" \t") + 1;
            std::size_t size{};
            const auto parsed = std::from_chars(line.data() + first, line.data() + last, size);
            if (parsed.ec != std::errc{} || parsed.ptr != line.data() + last || size > 64 * 1024 * 1024)
                return std::nullopt;
            length = size;
        }
        if (!length || !input_) return std::nullopt;
        std::string content(*length, '\0');
        if (!input_.read(content.data(), static_cast<std::streamsize>(*length))) return std::nullopt;
        return content;
    }

    void send(std::string_view payload) {
        output_ << "Content-Length: " << payload.size() << "\r\n\r\n" << payload << std::flush;
    }

    void reply(std::string_view id, const std::string& result) {
        send("{\"jsonrpc\":\"2.0\",\"id\":" + std::string(id) + ",\"result\":" + result + "}");
    }

    void error(std::string_view id, int code, std::string_view message) {
        send("{\"jsonrpc\":\"2.0\",\"id\":" + std::string(id) + ",\"error\":{\"code\":" +
             std::to_string(code) + ",\"message\":" + json_string(message) + "}}");
    }

    // ── Paths and URIs ───────────────────────────────────────────────────────

    static std::string path_for(std::string_view uri) {
        if (uri.starts_with("file://localhost/")) uri.remove_prefix(16);
        else if (uri.starts_with("file:///")) uri.remove_prefix(7);
        else return {};
        std::string decoded;
        for (std::size_t i = 0; i < uri.size(); ++i) {
            if (uri[i] != '%') {
                decoded += uri[i];
                continue;
            }
            if (i + 2 >= uri.size()) return {};
            unsigned byte{};
            const auto end = uri.data() + i + 3;
            const auto parsed = std::from_chars(uri.data() + i + 1, end, byte, 16);
            if (parsed.ec != std::errc{} || parsed.ptr != end || byte == 0) return {};
            decoded += static_cast<char>(byte);
            i += 2;
        }
#if defined(_WIN32)
        if (decoded.size() > 2 && decoded[2] == ':') decoded.erase(0, 1);
#endif
        std::error_code ec;
        const auto path = fs::weakly_canonical(fs::path(std::u8string(decoded.begin(), decoded.end())), ec);
        return ec ? std::string{} : path.generic_string();
    }

    static std::string percent_encode(std::string_view path) {
        constexpr char hex[] = "0123456789ABCDEF";
        std::string result;
        result.reserve(path.size());
        for (const unsigned char ch : path) {
            const bool safe = (ch >= 'A' && ch <= 'Z') || (ch >= 'a' && ch <= 'z') ||
                (ch >= '0' && ch <= '9') || ch == '-' || ch == '.' || ch == '_' || ch == '~' ||
                ch == '/' || ch == '!' || ch == '$' || ch == '&' || ch == '\'' || ch == '(' ||
                ch == ')' || ch == '*' || ch == '+' || ch == ',' || ch == ';' || ch == '=' ||
                ch == ':' || ch == '@';
            if (safe) {
                result += static_cast<char>(ch);
            } else {
                result += '%';
                result += hex[ch >> 4];
                result += hex[ch & 15];
            }
        }
        return result;
    }

    static std::string normalized(std::string_view path) {
        std::error_code ec;
        auto canonical = fs::weakly_canonical(fs::path(std::string(path)), ec);
        if (ec) canonical = fs::absolute(fs::path(std::string(path)), ec);
        return canonical.generic_string();
    }

    std::string uri_for(std::string_view path) const {
        const auto canonical = normalized(path);
        if (const auto it = original_uris_.find(canonical); it != original_uris_.end()) return it->second;
        std::string generic = canonical;
#if defined(_WIN32)
        if (!generic.empty() && generic[0] != '/') generic.insert(generic.begin(), '/');
#endif
        return "file://" + percent_encode(generic);
    }

    static std::string resolve_path(std::string_view root, std::string_view file) {
        fs::path path{std::string(file)};
        if (!path.is_absolute() && !root.empty()) path = fs::path(std::string(root)) / path;
        auto generic = path.lexically_normal().generic_string();
#if defined(_WIN32)
        if (generic.size() > 2 && generic[1] == ':' && generic[0] != '/') generic.insert(generic.begin(), '/');
#endif
        return generic;
    }

    static std::string compute_root(std::string_view entry, const Stage1Snapshot& snapshot) {
        const auto entry_text = fs::path(std::string(entry)).generic_string();
        for (const auto& file : snapshot.files) {
            if (file.path.empty()) continue;
            const auto suffix = fs::path(file.path).lexically_normal().generic_string();
            if (suffix.empty() || entry_text.size() < suffix.size()) continue;
            if (entry_text.compare(entry_text.size() - suffix.size(), suffix.size(), suffix) != 0) continue;
            if (entry_text.size() == suffix.size())
                return fs::path(entry_text).parent_path().generic_string();
            if (entry_text[entry_text.size() - suffix.size() - 1] != '/') continue;
            auto root = entry_text.substr(0, entry_text.size() - suffix.size());
            while (root.size() > 1 && root.back() == '/') root.pop_back();
            if (!root.empty()) return fs::path(root).lexically_normal().generic_string();
        }
        return fs::path(entry_text).parent_path().generic_string();
    }

    static bool is_bundled_path(std::string_view path) {
        std::string text(path);
        std::ranges::replace(text, '\\', '/');
        if (text.find("/std/") != std::string::npos || text.ends_with("/std")) return true;
        static const auto extensions = fs::weakly_canonical(
            fs::path(keel_backend_source_root()) / "x");
        const auto relative = fs::path(text).lexically_relative(extensions);
        return !relative.empty() && *relative.begin() != "..";
    }

    static std::optional<std::string> text_file(
        const std::string& path,
        std::size_t max_bytes = std::numeric_limits<std::size_t>::max()) {
        std::error_code error;
        const auto size = fs::file_size(path, error);
        if (error || size > max_bytes || size > std::numeric_limits<std::size_t>::max()) return std::nullopt;
        std::ifstream input(path, std::ios::binary);
        if (!input) return std::nullopt;
        std::string text(static_cast<std::size_t>(size), '\0');
        if (!text.empty()) {
            input.read(text.data(), static_cast<std::streamsize>(text.size()));
            if (input.gcount() != static_cast<std::streamsize>(text.size()) || input.bad())
                return std::nullopt;
        }
        return text;
    }

    std::optional<std::string> text_for(
        const std::string& path,
        std::size_t max_bytes = std::numeric_limits<std::size_t>::max()) const {
        if (const auto it = overlay_.find(path); it != overlay_.end()) {
            if (it->second.size() > max_bytes) return std::nullopt;
            return it->second;
        }
        return text_file(path, max_bytes);
    }

    // ── Stage-1 analysis cache ───────────────────────────────────────────────

    std::optional<Analysis> analyze(const std::string& path) {
        if (const auto it = cache_.find(path); it != cache_.end() && it->second.revision == revision_)
            return Analysis{it->second.root, it->second.snapshot};
        auto snapshot = analyze_with_stage1(path, &overlay_, true);
        if (!snapshot) return std::nullopt;
        auto shared = std::make_shared<Stage1Snapshot>(std::move(*snapshot));
        auto root = compute_root(path, *shared);
        cache_[path] = CachedSnapshot{revision_, root, shared};
        return Analysis{root, shared};
    }

#if !KEEL_HOST_ONLY
    bool probe_stage1(const std::string& path) {
        if (stage1_ && !analyze(path)) stage1_ = false;
        return stage1_;
    }
#endif

    // ── JSON fragments ───────────────────────────────────────────────────────

    static std::string position_json(Position point) {
        return "{\"line\":" + std::to_string(point.line) + ",\"character\":" +
            std::to_string(point.character) + "}";
    }

    static std::string range_json(const Range& range) {
        return "{\"start\":" + position_json(range.start) + ",\"end\":" + position_json(range.end) + "}";
    }

    static Range range_for(const Text& text, int64_t offset, int64_t length) {
        const auto begin = static_cast<std::size_t>(std::max<int64_t>(offset, 0));
        const auto end = static_cast<std::size_t>(std::max<int64_t>(offset + std::max<int64_t>(length, 0), 0));
        return {text.position(begin), text.position(end)};
    }

    static Range full_range(const Text& text) {
        return {{0, 0}, text.position(text.data.size())};
    }

    static Range symbol_range(const Text& text, const Stage1Symbol& symbol) {
        if (symbol.kind == "field" || symbol.kind == "variant")
            return range_for(text, symbol.offset, std::max<int64_t>(symbol.length, 1));
        Range range{text.position(static_cast<std::size_t>(std::max<int64_t>(symbol.offset, 0))),
                    text.position(static_cast<std::size_t>(std::max<int64_t>(symbol.offset + symbol.length, 0)))};
        if (symbol.end_line > 0 && symbol.end_col > 0) {
            const auto end = text.line_col_offset(static_cast<std::size_t>(symbol.end_line),
                                                  static_cast<std::size_t>(symbol.end_col));
            if (end >= static_cast<std::size_t>(std::max<int64_t>(symbol.offset, 0)))
                range.end = text.position(end);
        }
        if (range.end.line < range.start.line ||
            (range.end.line == range.start.line && range.end.character < range.start.character))
            range.end = range.start;
        return range;
    }

    static Range selection_range(const Text& text, const Stage1Symbol& symbol) {
        return range_for(text, symbol.offset, std::max<int64_t>(symbol.length, 1));
    }

    static std::string location_json(const std::string& uri, const Range& range) {
        return "{\"uri\":" + json_string(uri) + ",\"range\":" + range_json(range) + "}";
    }

    static int document_symbol_kind(std::string_view kind, bool method = false) {
        if (kind == "struct") return 23;
        if (kind == "enum") return 10;
        if (kind == "trait") return 11;
        if (kind == "type") return 26;
        if (kind == "const") return 14;
        if (kind == "field") return 8;
        if (kind == "variant") return 22;
        if (kind == "fn") return method ? 6 : 12;
        if (kind == "local" || kind == "param") return 13;
        if (kind == "impl") return 5;
        if (kind == "module" || kind == "namespace") return 3;
        return 13;
    }

    static int completion_kind(std::string_view kind, bool method = false) {
        if (kind == "fn") return method ? 2 : 3;
        if (kind == "struct") return 22;
        if (kind == "enum") return 13;
        if (kind == "trait") return 8;
        if (kind == "type") return 25;
        if (kind == "const") return 21;
        if (kind == "field") return 5;
        if (kind == "variant") return 20;
        if (kind == "local" || kind == "param") return 6;
        if (kind == "impl" || kind == "module") return 9;
        if (kind == "keyword") return 14;
        return 6;
    }

    static std::string markdown_doc(std::string_view doc) {
        return "{\"kind\":\"markdown\",\"value\":" + json_string(doc) + "}";
    }

    // ── Symbol helpers ───────────────────────────────────────────────────────

    static std::string_view trim(std::string_view text) {
        while (!text.empty() && std::isspace(static_cast<unsigned char>(text.front()))) text.remove_prefix(1);
        while (!text.empty() && std::isspace(static_cast<unsigned char>(text.back()))) text.remove_suffix(1);
        return text;
    }

    static bool identifier_start(unsigned char ch) {
        return std::isalpha(ch) || ch == '_';
    }

    static bool identifier_char(unsigned char ch) {
        return std::isalnum(ch) || ch == '_';
    }

    static std::optional<std::string> owner_base(std::string_view owner) {
        if (owner.empty()) return std::nullopt;
        if (const auto separator = owner.find(" for "); separator != std::string_view::npos)
            owner = trim(owner.substr(separator + 5));
        std::size_t i = 0;
        if (owner.front() == '[') {
            int depth = 0;
            for (; i < owner.size(); ++i) {
                if (owner[i] == '[') ++depth;
                else if (owner[i] == ']') {
                    --depth;
                    if (depth == 0) {
                        ++i;
                        break;
                    }
                }
            }
        }
        const auto begin = i;
        while (i < owner.size() && identifier_char(static_cast<unsigned char>(owner[i]))) ++i;
        if (i == begin) return std::nullopt;
        if (i < owner.size() && owner[i] == '.') return std::nullopt;
        return std::string(owner.substr(begin, i - begin));
    }

    static std::string base_type(std::string_view type) {
        auto text = trim(type);
        if (text.starts_with("dyn ")) text.remove_prefix(4);
        while (!text.empty() && (text.front() == '*' || text.front() == '&')) {
            text.remove_prefix(1);
            if (text.starts_with("mut ")) text.remove_prefix(4);
        }
        if (text.starts_with("[]")) {
            text.remove_prefix(2);
            if (text.starts_with("mut ")) text.remove_prefix(4);
        }
        if (const auto bracket = text.find('['); bracket != std::string_view::npos) text = text.substr(0, bracket);
        if (const auto space = text.find_last_of(" ."); space != std::string_view::npos) text = text.substr(space + 1);
        return std::string(trim(text));
    }

    static const Stage1Symbol* find_symbol_at(const Analysis& analysis, const std::string& file, int64_t offset) {
        for (const auto& symbol : analysis.snapshot->symbols) {
            if (resolve_path(analysis.root, symbol.file) != file) continue;
            if (symbol.offset != offset) continue;
            return &symbol;
        }
        return nullptr;
    }

    static const Stage1Symbol* find_symbol_containing(const Analysis& analysis, const std::string& path,
                                                       std::size_t offset) {
        for (const auto& symbol : analysis.snapshot->symbols) {
            if (resolve_path(analysis.root, symbol.file) != path) continue;
            const auto begin = static_cast<std::size_t>(std::max<int64_t>(symbol.offset, 0));
            const auto end = begin + static_cast<std::size_t>(std::max<int64_t>(symbol.length, 1));
            if (offset >= begin && offset <= end) return &symbol;
        }
        return nullptr;
    }

    static std::optional<Occurrence> occurrence_at(const Analysis& analysis, const std::string& path,
                                                    std::size_t offset) {
        for (const auto& reference : analysis.snapshot->references) {
            if (resolve_path(analysis.root, reference.file) != path) continue;
            const auto begin = static_cast<std::size_t>(std::max<int64_t>(reference.offset, 0));
            const auto end = begin + static_cast<std::size_t>(std::max<int64_t>(reference.length, 1));
            if (offset < begin || offset > end) continue;
            if (reference.target_file.empty() || reference.target_name.empty()) continue;
            Occurrence result;
            result.file = path;
            result.offset = reference.offset;
            result.length = reference.length;
            result.name = reference.name;
            result.kind = reference.target_kind;
            result.type = reference.type;
            result.target_file = resolve_path(analysis.root, reference.target_file);
            result.target_offset = reference.target_offset;
            result.target_name = reference.target_name;
            result.target_kind = reference.target_kind;
            result.symbol = find_symbol_at(analysis, result.target_file, result.target_offset);
            if (result.symbol) {
                result.target_name = result.symbol->name;
                result.target_kind = result.symbol->kind;
            }
            result.reference = true;
            return result;
        }
        if (const auto* symbol = find_symbol_containing(analysis, path, offset)) {
            Occurrence result;
            result.file = path;
            result.offset = symbol->offset;
            result.length = std::max<int64_t>(symbol->length, 1);
            result.name = symbol->name;
            result.kind = symbol->kind;
            result.type = symbol->type;
            result.target_file = path;
            result.target_offset = symbol->offset;
            result.target_name = symbol->name;
            result.target_kind = symbol->kind;
            result.symbol = symbol;
            return result;
        }
        return std::nullopt;
    }

    static std::string package_for(const Analysis& analysis, const std::string& file) {
        for (const auto& item : analysis.snapshot->files)
            if (resolve_path(analysis.root, item.path) == file) return item.package;
        return {};
    }

    static const Stage1File* file_for(const Analysis& analysis, const std::string& file) {
        for (const auto& item : analysis.snapshot->files)
            if (resolve_path(analysis.root, item.path) == file) return &item;
        return nullptr;
    }

    // ── Diagnostics ──────────────────────────────────────────────────────────

    void publish(const Document& document, const std::string& diagnostics) {
        send("{\"jsonrpc\":\"2.0\",\"method\":\"textDocument/publishDiagnostics\",\"params\":{\"uri\":" +
             json_string(document.uri) + ",\"version\":" + std::to_string(document.version) +
             ",\"diagnostics\":[" + diagnostics + "]}}");
    }

    static std::string diagnostic_json(const Text& text, std::string_view code, int severity,
                                        std::string_view message, int64_t offset, int64_t length) {
        return "{\"range\":" + range_json(range_for(text, offset, length)) + ",\"severity\":" +
            std::to_string(severity) + ",\"code\":" + json_string(code) + ",\"source\":\"keelc\",\"message\":" +
            json_string(message) + "}";
    }

    void diagnose_stage1() {
        for (const auto& [path, document] : documents_) {
            std::string diagnostics;
            if (const auto analysis = analyze(path)) {
                struct Entry {
                    int64_t offset;
                    std::string code;
                    int severity;
                    std::string message;
                    int64_t length;
                };
                std::vector<Entry> entries;
                for (const auto& item : analysis->snapshot->diagnostics) {
                    if (resolve_path(analysis->root, item.file) != path) continue;
                    auto message = item.message;
                    if (!item.hint.empty()) message += "\n" + item.hint;
                    entries.push_back({item.offset, item.code,
                                       item.severity == "error" ? 1 : item.severity == "warning" ? 2 : 3,
                                       std::move(message), item.length});
                }
                for (const auto& item : analysis->snapshot->lints) {
                    if (resolve_path(analysis->root, item.file) != path) continue;
                    entries.push_back({item.offset, item.code, 2, item.message, item.length});
                }
                std::ranges::sort(entries, {}, [](const Entry& entry) {
                    return std::tie(entry.offset, entry.code, entry.message);
                });
                if (const auto text = text_for(path)) {
                    const Text document_text(*text);
                    for (const auto& entry : entries) {
                        if (!diagnostics.empty()) diagnostics += ',';
                        diagnostics += diagnostic_json(document_text, entry.code, entry.severity, entry.message,
                                                       entry.offset, entry.length);
                    }
                }
#if KEEL_HOST_ONLY
            } else if (const auto text = text_for(path)) {
                diagnostics = diagnostic_json(Text(*text), "E0000", 1, stage1_analysis_error(), 0, 0);
#endif
            }
            publish(document, diagnostics);
        }
    }

#if !KEEL_HOST_ONLY
    // ── Fallback (Stage-0) implementation ────────────────────────────────────

    static std::size_t utf8_width(unsigned char first) {
        if (first < 0xc0) return 1;
        if (first < 0xe0) return 2;
        if (first < 0xf0) return 3;
        return 4;
    }

    static Position legacy_position(const SourceFile& file, uint32_t offset) {
        const auto point = file.line_col(offset);
        const auto line = file.line_text(point.line);
        std::size_t units = 0;
        for (std::size_t i = 0; i < std::min(line.size(), std::size_t{point.col - 1});) {
            const auto width = utf8_width(static_cast<unsigned char>(line[i]));
            units += width == 4 ? 2 : 1;
            i += width;
        }
        return {point.line - 1, units};
    }

    static std::optional<uint32_t> legacy_offset(const SourceFile& file, const Json& point) {
        const auto line = point.at("line").number<uint32_t>();
        const auto column = point.at("character").number<uint32_t>();
        if (!line || !column || *line >= file.line_col(static_cast<uint32_t>(file.text().size())).line)
            return std::nullopt;
        const auto text = file.line_text(*line + 1);
        std::size_t i = 0;
        uint32_t units = 0;
        while (i < text.size() && units < *column) {
            const auto width = utf8_width(static_cast<unsigned char>(text[i]));
            units += width == 4 ? 2 : 1;
            i += width;
        }
        if (units != *column || i > text.size()) return std::nullopt;
        return static_cast<uint32_t>(text.data() - file.text().data() + i);
    }

    static std::string legacy_range(const SourceFile& file, Span span) {
        return "{\"start\":" + position_json(legacy_position(file, span.offset)) +
               ",\"end\":" + position_json(legacy_position(file, span.end())) + "}";
    }

    void fallback_diagnose() {
        for (const auto& [path, document] : documents_) {
            const auto publication = session_.analyze(path, options_, {}, &overlay_);
            if (!publication.value) {
                publish(document, "");
                continue;
            }
            const auto& program = publication.value->program;
            std::string diagnostics;
            for (const auto& diagnostic : publication.value->diagnostics.diagnostics()) {
                const auto where = program.locate(diagnostic.span);
                if (!where.source || where.source->path() != path) continue;
                if (!diagnostics.empty()) diagnostics += ',';
                diagnostics += "{\"range\":" + legacy_range(*where.source, where.span) + ",\"severity\":" +
                    std::to_string(diagnostic.severity == Severity::Error ? 1 :
                                   diagnostic.severity == Severity::Warning ? 2 : 3) +
                    ",\"code\":" + json_string(diagnostic.code) + ",\"source\":\"keelc\",\"message\":" +
                    json_string(diagnostic.message) + "}";
            }
            publish(document, diagnostics);
        }
    }

    std::string fallback_hover(const std::string& path, const Json& point) {
        const auto publication = session_.analyze(path, options_, {}, &overlay_);
        if (!publication.value) return "null";
        const auto& program = publication.value->program;
        if (program.sources.empty()) return "null";
        const auto& file = *program.sources.front();
        const auto at = legacy_offset(file, point);
        if (!at || *at >= file.text().size()) return "null";
        const auto identifier = [](unsigned char c) { return std::isalnum(c) || c == '_'; };
        if (!identifier(file.text()[*at])) return "null";
        uint32_t begin = *at;
        uint32_t end = *at + 1;
        while (begin > 0 && identifier(file.text()[begin - 1])) --begin;
        while (end < file.text().size() && identifier(file.text()[end])) ++end;
        const Span span{begin, end - begin};
        const auto name = file.slice(span);
        const auto* semantics = publication.value->semantics ? &*publication.value->semantics : nullptr;
        auto symbol = SemanticTooling(program, semantics, file).hover_symbol(name);
        std::string signature;
        if (semantics) {
            for (uint32_t i = 0; i < program.ast.exprs.size(); ++i) {
                if (program.ast.exprs.get(i).span.offset != begin) continue;
                const auto* ident = std::get_if<IdentExpr>(&program.ast.exprs.get(i).kind);
                if (!ident || ident->path.size() != 1) continue;
                const auto type = semantics->type_of(ExprId{i});
                if (type == semantics->types.unknown_type() || type == semantics->types.error_type()) continue;
                if (!symbol || symbol->kind != "function" || !semantics->types.function(type)) {
                    signature = std::string(name) + ": " + sema::spell_type(semantics->types, type);
                    symbol.reset();
                }
                break;
            }
        }
        if (symbol) signature = symbol->signature;
        if (signature.empty()) return "null";
        std::string markdown = "```keel\n" + signature + "\n```";
        if (symbol && !symbol->doc.empty()) markdown += "\n\n" + symbol->doc;
        return "{\"contents\":{\"kind\":\"markdown\",\"value\":" + json_string(markdown) +
               "},\"range\":" + legacy_range(file, span) + "}";
    }

#endif

    std::optional<std::string> format_document(const std::string& path,
                                               const std::string& text) const {
#if !KEEL_HOST_ONLY
        if (!has_stage1_formatter()) {
            const SourceFile file(path, text);
            DiagEngine diagnostics;
            return Formatter::format(file, diagnostics);
        }
#endif
        const auto formatted = format_with_stage1(path, text);
        if (!formatted.ok) return std::nullopt;
        return formatted.output;
    }

#if !KEEL_HOST_ONLY
    std::string fallback_formatting(const std::string& path) const {
        const auto text = text_for(path);
        if (!text) return "[]";
        const auto formatted = format_document(path, *text);
        if (!formatted || *formatted == *text) return "[]";
        const SourceFile file(path, *text);
        return "[{\"range\":" + legacy_range(file, {0, static_cast<uint32_t>(text->size())}) +
               ",\"newText\":" + json_string(*formatted) + "}]";
    }

#endif

    // ── Hover ────────────────────────────────────────────────────────────────

    std::string hover(const std::string& path, const Json& point) {
        const auto analysis = analyze(path);
        if (!analysis) return "null";
        const auto text_value = text_for(path);
        if (!text_value) return "null";
        const Text text(*text_value);
        const auto line = point.at("line").number<std::size_t>();
        const auto character = point.at("character").number<std::size_t>();
        if (!line || !character) return "null";
        const auto offset = text.offset_at({*line, *character});
        if (!offset) return "null";
        const auto occurrence = occurrence_at(*analysis, path, *offset);
        if (!occurrence) return "null";

        const Stage1Symbol* symbol = occurrence->symbol;
        const std::string name = occurrence->reference ? occurrence->target_name : occurrence->name;
        std::string signature;
        std::string type;
        std::string doc;
        std::vector<std::string> effects;
        std::string deprecated;
        if (symbol) {
            signature = symbol->signature;
            type = symbol->type;
            doc = symbol->doc;
            effects = symbol->effects;
            deprecated = symbol->deprecated;
        }
        if (type.empty()) type = occurrence->type;
        if (signature.empty()) {
            signature = name;
            if (!type.empty()) signature += ": " + type;
        }
        if (signature.empty()) return "null";
        std::string markdown = "```keel\n" + signature + "\n```";
        if (!type.empty()) markdown += "\n\nType: `" + type + "`";
        if (!doc.empty()) markdown += "\n\n" + doc;
        if (!effects.empty()) {
            markdown += "\n\n**Effects:** ";
            bool first = true;
            for (const auto& effect : effects) {
                if (!first) markdown += ", ";
                first = false;
                markdown += "`@" + effect + "`";
            }
        }
        if (!deprecated.empty()) markdown += "\n\n**Deprecated:** " + deprecated;
        const auto range = range_for(text, occurrence->offset, std::max<int64_t>(occurrence->length, 1));
        return "{\"contents\":{\"kind\":\"markdown\",\"value\":" + json_string(markdown) +
               "},\"range\":" + range_json(range) + "}";
    }

    // ── Definition and references ────────────────────────────────────────────

    std::string definition(const std::string& path, const Json& point) {
        const auto analysis = analyze(path);
        if (!analysis) return "null";
        const auto text_value = text_for(path);
        if (!text_value) return "null";
        const Text text(*text_value);
        const auto line = point.at("line").number<std::size_t>();
        const auto character = point.at("character").number<std::size_t>();
        if (!line || !character) return "null";
        const auto offset = text.offset_at({*line, *character});
        if (!offset) return "null";
        const auto occurrence = occurrence_at(*analysis, path, *offset);
        if (!occurrence || occurrence->target_file.empty() || occurrence->target_name.empty()) return "null";
        const auto target_text_value = text_for(occurrence->target_file);
        Range range{};
        if (target_text_value) {
            const Text target_text(*target_text_value);
            const auto begin = static_cast<std::size_t>(std::max<int64_t>(occurrence->target_offset, 0));
            range = range_for(target_text, static_cast<int64_t>(begin),
                              std::max<int64_t>(static_cast<int64_t>(occurrence->target_name.size()), 1));
        } else {
            range.start = {static_cast<std::size_t>(std::max<int64_t>(occurrence->target_offset, 0)), 0};
            range.end = range.start;
        }
        return location_json(uri_for(occurrence->target_file), range);
    }

    std::string references(const std::string& path, const Json& params, bool include_declaration) {
        const auto analysis = analyze(path);
        if (!analysis) return "[]";
        const auto text_value = text_for(path);
        if (!text_value) return "[]";
        const Text text(*text_value);
        const auto& point = params.at("position");
        const auto line = point.at("line").number<std::size_t>();
        const auto character = point.at("character").number<std::size_t>();
        if (!line || !character) return "[]";
        const auto offset = text.offset_at({*line, *character});
        if (!offset) return "[]";
        const auto occurrence = occurrence_at(*analysis, path, *offset);
        if (!occurrence) return "[]";
        const auto target_file = occurrence->reference ? occurrence->target_file : path;
        const auto target_offset = occurrence->reference ? occurrence->target_offset : occurrence->offset;
        const auto target_name = occurrence->reference ? occurrence->target_name : occurrence->name;
        std::set<std::pair<std::string, int64_t>> seen;
        std::string output = "[";
        const auto append = [&](std::string_view uri, const Range& range, const std::string& file,
                                int64_t location_offset) {
            if (!seen.emplace(file, location_offset).second) return;
            if (output.size() > 1) output += ',';
            output += location_json(std::string(uri), range);
        };
        if (include_declaration) {
            if (const auto declaration_text = text_for(target_file)) {
                const Text target_text(*declaration_text);
                append(uri_for(target_file),
                       range_for(target_text, target_offset,
                                 std::max<int64_t>(static_cast<int64_t>(target_name.size()), 1)),
                       target_file, target_offset);
            }
        }
        for (const auto& reference : analysis->snapshot->references) {
            if (resolve_path(analysis->root, reference.target_file) != target_file) continue;
            if (reference.target_offset != target_offset) continue;
            const auto file = resolve_path(analysis->root, reference.file);
            const auto file_text = text_for(file);
            if (!file_text) continue;
            const Text reference_text(*file_text);
            append(uri_for(file), range_for(reference_text, reference.offset, reference.length), file,
                   reference.offset);
        }
        return output + "]";
    }

    // ── Completion ───────────────────────────────────────────────────────────

    static std::string completion_json(std::string_view label, int kind, std::string_view detail,
                                        std::string_view documentation) {
        std::string item = "{\"label\":" + json_string(label) + ",\"kind\":" + std::to_string(kind);
        if (!detail.empty()) item += ",\"detail\":" + json_string(detail);
        if (!documentation.empty())
            item += ",\"documentation\":{\"kind\":\"markdown\",\"value\":" + json_string(documentation) + "}";
        return item + "}";
    }

    static std::vector<VariantSpan> parse_variants(const Text& text, const Stage1Symbol& symbol) {
        std::vector<VariantSpan> result;
        const auto start = static_cast<std::size_t>(std::max<int64_t>(symbol.offset, 0));
        if (start >= text.data.size()) return result;
        std::size_t end = text.data.size();
        if (symbol.end_line > 0 && symbol.end_col > 0)
            end = std::min(end, text.line_col_offset(static_cast<std::size_t>(symbol.end_line),
                                                     static_cast<std::size_t>(symbol.end_col)));
        std::size_t open = start;
        while (open < end && text.data[open] != '{') ++open;
        if (open >= end) return result;
        std::size_t i = open + 1;
        while (i < end) {
            while (i < end && std::isspace(static_cast<unsigned char>(text.data[i]))) ++i;
            if (i + 1 < end && text.data[i] == '/' && text.data[i + 1] == '/') {
                while (i < end && text.data[i] != '\n') ++i;
                continue;
            }
            if (i >= end || text.data[i] == '}') break;
            if (text.data[i] == ',') {
                ++i;
                continue;
            }
            if (!identifier_start(static_cast<unsigned char>(text.data[i]))) {
                ++i;
                continue;
            }
            const auto name_begin = i;
            while (i < end && identifier_char(static_cast<unsigned char>(text.data[i]))) ++i;
            VariantSpan variant;
            variant.name = text.data.substr(name_begin, i - name_begin);
            variant.name_offset = name_begin;
            variant.name_length = i - name_begin;
            variant.start = name_begin;
            variant.end = i;
            std::size_t j = i;
            while (j < end && std::isspace(static_cast<unsigned char>(text.data[j]))) ++j;
            if (j < end && (text.data[j] == '(' || text.data[j] == '{')) {
                const char open_char = text.data[j];
                const char close_char = open_char == '(' ? ')' : '}';
                int depth = 0;
                std::size_t k = j;
                for (; k < end; ++k) {
                    if (text.data[k] == open_char) ++depth;
                    else if (text.data[k] == close_char) {
                        --depth;
                        if (depth == 0) {
                            ++k;
                            break;
                        }
                    }
                }
                variant.end = k;
                i = k;
            }
            result.push_back(std::move(variant));
        }
        return result;
    }

    std::string completion(const std::string& path, const Json& params) {
        const auto analysis = analyze(path);
        if (!analysis) return "[]";
        const auto text_value = text_for(path);
        if (!text_value) return "[]";
        const Text text(*text_value);
        const auto& point = params.at("position");
        const auto line = point.at("line").number<std::size_t>();
        const auto character = point.at("character").number<std::size_t>();
        if (!line || !character) return "[]";
        const auto position = text.offset_at({*line, *character});
        if (!position) return "[]";

        std::size_t dot = *position;
        while (dot > 0 && (text.data[dot - 1] == ' ' || text.data[dot - 1] == '\t')) --dot;
        if (dot > 0 && text.data[dot - 1] == '.') return member_completion(*analysis, path, text, dot - 1);
        return identifier_completion(*analysis, path);
    }

    std::string member_completion(const Analysis& analysis, const std::string& path, const Text& text,
                                  std::size_t dot) {
        std::size_t end = dot;
        while (end > 0 && std::isspace(static_cast<unsigned char>(text.data[end - 1]))) --end;
        std::size_t begin = end;
        while (begin > 0 && identifier_char(static_cast<unsigned char>(text.data[begin - 1]))) --begin;
        if (begin == end) return "[]";
        const auto receiver = text.data.substr(begin, end - begin);
        std::string type;
        for (const auto& reference : analysis.snapshot->references) {
            if (resolve_path(analysis.root, reference.file) != path) continue;
            if (reference.offset == static_cast<int64_t>(begin)) {
                type = reference.type;
                break;
            }
        }
        if (type.empty()) {
            if (const auto* symbol = find_symbol_at(analysis, path, static_cast<int64_t>(begin)))
                type = symbol->type;
        }

        std::string output = "[";
        std::set<std::string> seen;
        const auto append = [&](std::string_view label, int kind, std::string_view detail,
                                std::string_view documentation) {
            if (!seen.insert(std::string(label)).second) return;
            if (output.size() > 1) output += ',';
            output += completion_json(label, kind, detail, documentation);
        };

        if (const auto* file = file_for(analysis, path)) {
            for (const auto& import : file->imports) {
                const auto last = import.path.substr(import.path.find_last_of('.') + 1);
                if (!(import.alias == receiver || import.path == receiver || last == receiver)) continue;
                const auto imported = normalized(import.resolved_path);
                for (const auto& symbol : analysis.snapshot->symbols) {
                    if (!symbol.is_pub || symbol.kind == "local" || symbol.kind == "param") continue;
                    if (resolve_path(analysis.root, symbol.file) != imported) continue;
                    append(symbol.name, completion_kind(symbol.kind, !symbol.owner.empty()), symbol.signature,
                           symbol.doc);
                }
                return output + "]";
            }
        }

        if (!type.empty()) {
            const auto base = base_type(type);
            for (const auto& symbol : analysis.snapshot->symbols) {
                if (symbol.kind != "field" && symbol.kind != "fn") continue;
                const auto owner = owner_base(symbol.owner);
                if (!owner || *owner != base) continue;
                append(symbol.name, completion_kind(symbol.kind, true), symbol.signature, symbol.doc);
            }
            for (const auto& symbol : analysis.snapshot->symbols) {
                if (symbol.kind != "enum" || symbol.name != base) continue;
                const auto enum_text = text_for(resolve_path(analysis.root, symbol.file));
                if (!enum_text) continue;
                const Text source(*enum_text);
                for (const auto& variant : parse_variants(source, symbol))
                    append(variant.name, 20, std::string(symbol.name) + "." + variant.name, "");
            }
        }
        return output + "]";
    }

    std::string identifier_completion(const Analysis& analysis, const std::string& path) {
        std::string output = "[";
        std::set<std::string> seen;
        const auto append = [&](std::string_view label, int kind, std::string_view detail,
                                std::string_view documentation) {
            if (!seen.insert(std::string(label)).second) return;
            if (output.size() > 1) output += ',';
            output += completion_json(label, kind, detail, documentation);
        };
        std::set<std::string> imported_files;
        if (const auto* file = file_for(analysis, path)) {
            for (const auto& import : file->imports)
                imported_files.insert(normalized(import.resolved_path));
        }
        for (const auto& symbol : analysis.snapshot->symbols) {
            const auto symbol_file = resolve_path(analysis.root, symbol.file);
            const bool local = symbol_file == path;
            const bool imported = symbol.is_pub && imported_files.contains(symbol_file);
            if (!local && !imported) continue;
            if (!local && (symbol.kind == "local" || symbol.kind == "param" || symbol.kind == "impl")) continue;
            if (symbol.kind == "impl") continue;
            append(symbol.name, completion_kind(symbol.kind, !symbol.owner.empty()),
                   !symbol.signature.empty() ? symbol.signature : symbol.type, symbol.doc);
        }
        for (const std::string_view keyword : {
                 "as", "assert", "assert_msg", "break", "catch", "comptime", "const", "continue", "defer",
                 "dyn", "else", "enum", "extern", "false", "fn", "for", "if", "impl", "import", "in",
                 "let", "match", "move", "mut", "new", "orelse", "own", "package", "pub", "ref", "return",
                 "select", "sizeof", "alignof", "ptr_load", "ptr_store", "struct", "test", "trait", "true",
                 "try", "type", "unsafe", "while", "with"})
            append(keyword, 14, "", "");
        for (const std::string_view annotation : {
                 "@derive", "@unique", "@pure", "@no_alloc", "@no_suspend", "@repr", "@deprecated"})
            append(annotation, 14, "annotation", "");
        for (const std::string_view builtin : {
                 "void", "bool", "i8", "i16", "i32", "i64", "u8", "u16", "u32", "u64", "usize", "isize",
                 "f32", "f64", "String", "Bytes", "Result", "Option", "Vec", "HashMap"})
            append(builtin, 22, "built-in type", "");
        return output + "]";
    }

    // ── Signature help ───────────────────────────────────────────────────────

    static std::size_t enclosing_paren(const Text& text, std::size_t cursor) {
        std::vector<std::size_t> stack;
        std::size_t i = 0;
        while (i < cursor && i < text.data.size()) {
            const char ch = text.data[i];
            if (ch == '/' && i + 1 < text.data.size() && text.data[i + 1] == '/') {
                while (i < text.data.size() && text.data[i] != '\n') ++i;
                continue;
            }
            if (ch == '/' && i + 1 < text.data.size() && text.data[i + 1] == '*') {
                i += 2;
                while (i + 1 < text.data.size() && !(text.data[i] == '*' && text.data[i + 1] == '/')) ++i;
                i = std::min(i + 2, text.data.size());
                continue;
            }
            if (ch == '"' || ch == '\'') {
                const char quote = ch;
                ++i;
                while (i < text.data.size()) {
                    if (text.data[i] == '\\') {
                        i += 2;
                        continue;
                    }
                    if (text.data[i] == quote) {
                        ++i;
                        break;
                    }
                    ++i;
                }
                continue;
            }
            if (ch == '(') stack.push_back(i);
            else if (ch == ')' && !stack.empty()) stack.pop_back();
            ++i;
        }
        return stack.empty() ? std::string::npos : stack.back();
    }

    static std::size_t active_parameter(const Text& text, std::size_t open, std::size_t cursor) {
        std::size_t count = 0;
        int parens = 0;
        int brackets = 0;
        int braces = 0;
        std::size_t i = open + 1;
        while (i < cursor && i < text.data.size()) {
            const char ch = text.data[i];
            if (ch == '"' || ch == '\'') {
                const char quote = ch;
                ++i;
                while (i < cursor && i < text.data.size()) {
                    if (text.data[i] == '\\') {
                        i += 2;
                        continue;
                    }
                    if (text.data[i] == quote) {
                        ++i;
                        break;
                    }
                    ++i;
                }
                continue;
            }
            if (ch == '(') ++parens;
            else if (ch == ')') --parens;
            else if (ch == '[') ++brackets;
            else if (ch == ']') --brackets;
            else if (ch == '{') ++braces;
            else if (ch == '}') --braces;
            else if (ch == ',' && parens == 0 && brackets == 0 && braces == 0) ++count;
            ++i;
        }
        return count;
    }

    static std::vector<std::string> split_parameters(std::string_view signature) {
        std::vector<std::string> result;
        const auto open = signature.find('(');
        if (open == std::string_view::npos) return result;
        int depth = 0;
        std::size_t start = open + 1;
        for (std::size_t i = open + 1; i < signature.size(); ++i) {
            const char ch = signature[i];
            if (ch == '(' || ch == '[' || ch == '{') {
                ++depth;
            } else if (ch == ')' || ch == ']' || ch == '}') {
                if (depth == 0 && ch == ')') {
                    const auto part = std::string(trim(signature.substr(start, i - start)));
                    if (!part.empty()) result.push_back(part);
                    return result;
                }
                --depth;
            } else if (ch == ',' && depth == 0) {
                const auto part = std::string(trim(signature.substr(start, i - start)));
                if (!part.empty()) result.push_back(part);
                start = i + 1;
            }
        }
        return result;
    }

    const Stage1Symbol* callee_symbol(const Analysis& analysis, const std::string& path, const Text& text,
                                      std::size_t open) {
        std::size_t end = open;
        while (end > 0 && std::isspace(static_cast<unsigned char>(text.data[end - 1]))) --end;
        std::size_t begin = end;
        while (begin > 0 && identifier_char(static_cast<unsigned char>(text.data[begin - 1]))) --begin;
        if (begin == end) return nullptr;
        const auto name = text.data.substr(begin, end - begin);
        for (const auto& reference : analysis.snapshot->references) {
            if (resolve_path(analysis.root, reference.file) != path) continue;
            if (reference.offset != static_cast<int64_t>(begin)) continue;
            if (const auto* symbol = find_symbol_at(analysis, resolve_path(analysis.root, reference.target_file),
                                                    reference.target_offset))
                return symbol;
        }
        bool method = false;
        std::string receiver_type;
        std::size_t dot = begin;
        while (dot > 0 && std::isspace(static_cast<unsigned char>(text.data[dot - 1]))) --dot;
        if (dot > 0 && text.data[dot - 1] == '.') {
            method = true;
            std::size_t receiver_end = dot - 1;
            while (receiver_end > 0 && std::isspace(static_cast<unsigned char>(text.data[receiver_end - 1])))
                --receiver_end;
            std::size_t receiver_begin = receiver_end;
            while (receiver_begin > 0 && identifier_char(static_cast<unsigned char>(text.data[receiver_begin - 1])))
                --receiver_begin;
            for (const auto& reference : analysis.snapshot->references) {
                if (resolve_path(analysis.root, reference.file) != path) continue;
                if (reference.offset == static_cast<int64_t>(receiver_begin)) {
                    receiver_type = reference.type;
                    break;
                }
            }
        }
        if (method && !receiver_type.empty()) {
            const auto base = base_type(receiver_type);
            for (const auto& symbol : analysis.snapshot->symbols) {
                if (symbol.kind != "fn" || symbol.name != name) continue;
                const auto owner = owner_base(symbol.owner);
                if (owner && *owner == base) return &symbol;
            }
        }
        for (const auto& symbol : analysis.snapshot->symbols) {
            if (symbol.kind != "fn" || symbol.name != name) continue;
            if (resolve_path(analysis.root, symbol.file) == path) return &symbol;
        }
        for (const auto& symbol : analysis.snapshot->symbols) {
            if (symbol.kind != "fn" || symbol.name != name) continue;
            return &symbol;
        }
        for (const auto& symbol : analysis.snapshot->symbols) {
            if (symbol.kind == "struct" && symbol.name == name) return &symbol;
        }
        return nullptr;
    }

    std::string signature_help(const std::string& path, const Json& point) {
        const auto analysis = analyze(path);
        if (!analysis) return "null";
        const auto text_value = text_for(path);
        if (!text_value) return "null";
        const Text text(*text_value);
        const auto line = point.at("line").number<std::size_t>();
        const auto character = point.at("character").number<std::size_t>();
        if (!line || !character) return "null";
        const auto cursor = text.offset_at({*line, *character});
        if (!cursor) return "null";
        const auto open = enclosing_paren(text, *cursor);
        if (open == std::string::npos) return "null";
        const auto* symbol = callee_symbol(*analysis, path, text, open);
        if (!symbol) return "null";
        const auto signature = symbol->signature;
        if (signature.empty()) return "null";
        const bool method = !symbol->owner.empty();
        auto parameters = split_parameters(signature);
        if (method && !parameters.empty() &&
            (parameters.front() == "self" || parameters.front().starts_with("self:")))
            parameters.erase(parameters.begin());
        auto active = active_parameter(text, open, *cursor);
        if (!parameters.empty()) active = std::min<std::size_t>(active, parameters.size() - 1);
        std::string output = "{\"signatures\":[{\"label\":" + json_string(signature);
        if (!symbol->doc.empty()) output += ",\"documentation\":" + markdown_doc(symbol->doc);
        output += ",\"parameters\":[";
        bool first = true;
        for (const auto& parameter : parameters) {
            if (!first) output += ',';
            first = false;
            output += "{\"label\":" + json_string(parameter) + "}";
        }
        output += "]}],\"activeSignature\":0,\"activeParameter\":" + std::to_string(active) + "}";
        return output;
    }

    // ── Document symbols and workspace symbols ───────────────────────────────

    std::string document_symbols(const std::string& path) {
        const auto analysis = analyze(path);
        if (!analysis) return "[]";
        const auto text_value = text_for(path);
        if (!text_value) return "[]";
        const Text text(*text_value);

        std::string output = "[";
        bool first = true;
        for (const auto& symbol : analysis->snapshot->symbols) {
            if (resolve_path(analysis->root, symbol.file) != path) continue;
            if (symbol.kind == "field" || symbol.kind == "variant" || symbol.kind == "local" ||
                symbol.kind == "param")
                continue;
            if (symbol.kind == "fn" && !symbol.owner.empty()) {
                bool nested = false;
                for (const auto& parent : analysis->snapshot->symbols) {
                    if (parent.kind == "trait" && parent.name == symbol.owner) nested = true;
                    if (parent.kind == "impl") {
                        const auto base = owner_base(parent.name);
                        if (base && *base == symbol.owner) nested = true;
                    }
                }
                if (nested) continue;
            }
            if (!first) output += ',';
            first = false;
            output += document_symbol_json(*analysis, text, symbol);
        }
        return output + "]";
    }

    std::string document_symbol_json(const Analysis& analysis, const Text& text, const Stage1Symbol& symbol) {
        const bool method = symbol.kind == "fn" && !symbol.owner.empty();
        std::string children = "[";
        bool first = true;
        const auto child = [&](std::string&& item) {
            if (!first) children += ',';
            first = false;
            children += item;
        };
        if (symbol.kind == "struct" || symbol.kind == "trait" || symbol.kind == "impl") {
            const auto base = symbol.kind == "impl" ? owner_base(symbol.name)
                                                    : std::optional<std::string>(symbol.name);
            for (const auto& member : analysis.snapshot->symbols) {
                if (resolve_path(analysis.root, member.file) != resolve_path(analysis.root, symbol.file)) continue;
                if (symbol.kind == "struct" && member.kind == "field" && member.owner == symbol.name)
                    child(document_symbol_json(analysis, text, member));
                else if (symbol.kind == "trait" && member.kind == "fn" && member.owner == symbol.name)
                    child(document_symbol_json(analysis, text, member));
                else if (symbol.kind == "impl" && member.kind == "fn" && base) {
                    const auto owner = owner_base(member.owner);
                    if (owner && *owner == *base) child(document_symbol_json(analysis, text, member));
                }
            }
        } else if (symbol.kind == "enum") {
            for (const auto& variant : parse_variants(text, symbol)) {
                std::string fields = "[";
                bool first_field = true;
                for (const auto& member : analysis.snapshot->symbols) {
                    if (member.kind != "field") continue;
                    if (member.owner != symbol.name + "." + variant.name) continue;
                    if (!first_field) fields += ',';
                    first_field = false;
                    fields += document_symbol_json(analysis, text, member);
                }
                fields += "]";
                const Range selection = range_for(
                    text, static_cast<int64_t>(variant.name_offset),
                    std::max<int64_t>(static_cast<int64_t>(variant.name_length), 1));
                const Range range = range_for(text, static_cast<int64_t>(variant.start),
                                              static_cast<int64_t>(variant.end - variant.start));
                child("{\"name\":" + json_string(variant.name) + ",\"detail\":\"\",\"kind\":22" +
                      ",\"range\":" + range_json(range) + ",\"selectionRange\":" + range_json(selection) +
                      ",\"children\":" + fields + "}");
            }
        }
        children += "]";
        const auto range = symbol_range(text, symbol);
        const auto selection = selection_range(text, symbol);
        return "{\"name\":" + json_string(symbol.name) + ",\"detail\":" + json_string(symbol.type) +
            ",\"kind\":" + std::to_string(document_symbol_kind(symbol.kind, method)) +
            ",\"range\":" + range_json(range) + ",\"selectionRange\":" + range_json(selection) +
            ",\"children\":" + children + "}";
    }

    static bool fuzzy_match(std::string_view name, std::string_view query) {
        if (query.empty()) return true;
        std::string lower_name(name);
        std::string lower_query(query);
        std::ranges::transform(lower_name, lower_name.begin(),
                               [](unsigned char ch) { return static_cast<char>(std::tolower(ch)); });
        std::ranges::transform(lower_query, lower_query.begin(),
                               [](unsigned char ch) { return static_cast<char>(std::tolower(ch)); });
        if (lower_name.find(lower_query) != std::string::npos) return true;
        std::size_t index = 0;
        for (const char ch : lower_name)
            if (index < lower_query.size() && ch == lower_query[index]) ++index;
        return index == lower_query.size();
    }

    static constexpr std::size_t max_workspace_files = 20000;
    static constexpr std::size_t max_workspace_source_bytes = 256ULL * 1024 * 1024;
    static constexpr std::size_t max_workspace_symbols = 250000;
    static constexpr std::size_t max_workspace_tokens = 1000000;
    static constexpr std::size_t max_workspace_tokens_per_file = 250000;

    static bool index_template_tag(std::string_view word) {
        return word == "f" || word == "sql" || word == "cmd" || word == "log";
    }

    static std::size_t skip_index_quoted(std::string_view source, std::size_t& line, std::size_t start);
    static std::size_t skip_index_template_hole(std::string_view source, std::size_t& line, std::size_t start);
    static std::size_t skip_index_template(std::string_view source, std::size_t& line, std::size_t start);

    static std::size_t skip_index_quoted(std::string_view source, std::size_t& line, std::size_t start) {
        const char quote = source[start];
        std::size_t i = start + 1;
        while (i < source.size()) {
            if (source[i] == '\\' && i + 1 < source.size()) {
                if (source[i + 1] == '\n') ++line;
                i += 2;
                continue;
            }
            if (source[i] == '\n') ++line;
            if (source[i] == quote) return i + 1;
            if (quote == '"' && source[i] == '$' && i + 1 < source.size()) {
                if (source[i + 1] == '{') {
                    i = skip_index_template_hole(source, line, i + 2);
                    continue;
                }
                if (identifier_start(static_cast<unsigned char>(source[i + 1]))) {
                    i += 2;
                    while (i < source.size() && identifier_char(static_cast<unsigned char>(source[i]))) ++i;
                    continue;
                }
            }
            ++i;
        }
        return i;
    }

    static std::size_t skip_index_template_hole(std::string_view source, std::size_t& line, std::size_t start) {
        std::vector<char> delimiters;
        std::size_t i = start;
        while (i < source.size()) {
            const auto ch = static_cast<unsigned char>(source[i]);
            if (ch == '\n') {
                ++line;
                ++i;
                continue;
            }
            if (std::isspace(ch)) {
                ++i;
                continue;
            }
            if (ch == '/' && i + 1 < source.size() && source[i + 1] == '/') {
                while (i < source.size() && source[i] != '\n') ++i;
                continue;
            }
            if (ch == '/' && i + 1 < source.size() && source[i + 1] == '*') {
                int depth = 1;
                i += 2;
                while (i < source.size() && depth > 0) {
                    if (source[i] == '\n') ++line;
                    if (source[i] == '/' && i + 1 < source.size() && source[i + 1] == '*') {
                        ++depth;
                        i += 2;
                    } else if (source[i] == '*' && i + 1 < source.size() && source[i + 1] == '/') {
                        --depth;
                        i += 2;
                    } else {
                        ++i;
                    }
                }
                continue;
            }
            if (identifier_start(ch)) {
                const auto begin = i++;
                while (i < source.size() && identifier_char(static_cast<unsigned char>(source[i]))) ++i;
                if (i < source.size() && source[i] == '"' &&
                    index_template_tag(source.substr(begin, i - begin))) {
                    i = skip_index_template(source, line, i);
                }
                continue;
            }
            if (ch == '"' || ch == '\'') {
                i = skip_index_quoted(source, line, i);
                continue;
            }
            if (ch == '(' || ch == '[' || ch == '{') {
                delimiters.push_back(static_cast<char>(ch == '(' ? ')' : ch == '[' ? ']' : '}'));
                ++i;
                continue;
            }
            if (ch == ')' || ch == ']' || ch == '}') {
                if (delimiters.empty()) {
                    if (ch == '}') return i + 1;
                    ++i;
                    continue;
                }
                if (delimiters.back() == static_cast<char>(ch)) delimiters.pop_back();
                ++i;
                continue;
            }
            if (ch == ':' && delimiters.empty() &&
                (i + 1 >= source.size() || source[i + 1] != ':')) {
                ++i;
                while (i < source.size() && source[i] != '}' && source[i] != '\n') ++i;
                return i < source.size() && source[i] == '}' ? i + 1 : i;
            }
            ++i;
        }
        return i;
    }

    static std::size_t skip_index_template(std::string_view source, std::size_t& line, std::size_t start) {
        std::size_t i = start + 1;
        while (i < source.size()) {
            if (source[i] == '\\' && i + 1 < source.size()) {
                if (source[i + 1] == '\n') ++line;
                i += 2;
                continue;
            }
            if (source[i] == '\n') ++line;
            if (source[i] == '"') return i + 1;
            if (source[i] == '{') {
                if (i + 1 < source.size() && source[i + 1] == '{') {
                    i += 2;
                } else {
                    i = skip_index_template_hole(source, line, i + 1);
                }
                continue;
            }
            if (source[i] == '$' && i + 1 < source.size()) {
                if (source[i + 1] == '{') {
                    i = skip_index_template_hole(source, line, i + 2);
                    continue;
                }
                if (identifier_start(static_cast<unsigned char>(source[i + 1]))) {
                    i += 2;
                    while (i < source.size() && identifier_char(static_cast<unsigned char>(source[i]))) ++i;
                    continue;
                }
            }
            ++i;
        }
        return i;
    }

    static std::vector<IndexToken> index_tokens(std::string_view source, std::size_t token_limit) {
        std::vector<IndexToken> tokens;
        tokens.reserve(std::min({source.size() / 5, std::size_t{65536}, token_limit}));
        std::size_t line = 0;
        std::size_t i = 0;
        while (i < source.size() && tokens.size() < token_limit) {
            const auto ch = static_cast<unsigned char>(source[i]);
            if (ch == '\n') {
                ++line;
                ++i;
                continue;
            }
            if (std::isspace(ch)) {
                ++i;
                continue;
            }
            if (ch == '/' && i + 1 < source.size() && source[i + 1] == '/') {
                while (i < source.size() && source[i] != '\n') ++i;
                continue;
            }
            if (ch == '/' && i + 1 < source.size() && source[i + 1] == '*') {
                int depth = 1;
                i += 2;
                while (i < source.size() && depth > 0) {
                    if (source[i] == '\n') ++line;
                    if (source[i] == '/' && i + 1 < source.size() && source[i + 1] == '*') {
                        ++depth;
                        i += 2;
                    } else if (source[i] == '*' && i + 1 < source.size() && source[i + 1] == '/') {
                        --depth;
                        i += 2;
                    } else {
                        ++i;
                    }
                }
                continue;
            }
            if (ch == '"' || ch == '\'') {
                i = skip_index_quoted(source, line, i);
                continue;
            }
            if (identifier_start(ch)) {
                const auto begin = i++;
                while (i < source.size() && identifier_char(static_cast<unsigned char>(source[i]))) ++i;
                if (i < source.size() && source[i] == '"' &&
                    index_template_tag(source.substr(begin, i - begin))) {
                    i = skip_index_template(source, line, i);
                    continue;
                }
                tokens.push_back({source.substr(begin, i - begin), begin, line, true});
                continue;
            }
            tokens.push_back({source.substr(i, 1), i, line, false});
            ++i;
        }
        return tokens;
    }

    static bool index_direct_scope(
        std::size_t brace_depth,
        const std::optional<std::pair<std::string, std::size_t>>& container) {
        return container ? brace_depth == container->second : brace_depth == 0;
    }

    static std::size_t index_source_symbols(
        std::string_view source,
        const std::string& path,
        std::vector<WorkspaceSymbolEntry>& output,
        std::size_t token_limit) {
        const auto tokens = index_tokens(source, token_limit);
        struct Container {
            std::string kind;
            std::string name;
            std::size_t depth = 0;
        };
        struct Pending {
            std::string kind;
            std::string name;
        };
        std::vector<Container> containers;
        std::optional<Pending> pending;
        std::string package;
        std::size_t brace_depth = 0;
        std::size_t paren_depth = 0;
        bool expect_variant = false;
        std::string enum_variant;

        const auto current = [&]() -> const Container* {
            return containers.empty() ? nullptr : &containers.back();
        };
        const auto current_scope = [&]() -> std::optional<std::pair<std::string, std::size_t>> {
            if (const auto* container = current()) return std::pair{container->name, container->depth};
            return std::nullopt;
        };
        const auto add_symbol = [&](std::string kind, std::string_view name, std::string_view owner,
                                    std::size_t offset, std::size_t length) {
            if (name.empty() || output.size() >= max_workspace_symbols) return;
            WorkspaceSymbolEntry entry;
            entry.name = std::string(name);
            entry.kind = std::move(kind);
            entry.owner = std::string(owner);
            const auto member = entry.owner.empty() ? entry.name : entry.owner + "." + entry.name;
            entry.qualified_name = package.empty() ? member : package + "." + member;
            entry.container = entry.owner.empty() ? package : entry.owner;
            entry.file = path;
            entry.offset = static_cast<int64_t>(offset);
            entry.length = static_cast<int64_t>(std::max<std::size_t>(length, 1));
            output.push_back(std::move(entry));
        };

        for (std::size_t i = 0; i < tokens.size() && output.size() < max_workspace_symbols; ++i) {
            const auto& token = tokens[i];
            if (token.text == "{") {
                ++brace_depth;
                if (pending) {
                    containers.push_back({pending->kind, pending->name, brace_depth});
                    expect_variant = pending->kind == "enum";
                    pending.reset();
                } else if (const auto* container = current();
                           container && container->kind == "enum" &&
                           brace_depth == container->depth + 1 && !enum_variant.empty()) {
                    containers.push_back({"enum_payload", container->name + "." + enum_variant, brace_depth});
                    enum_variant.clear();
                    expect_variant = false;
                }
                continue;
            }
            if (token.text == "}") {
                if (brace_depth > 0) --brace_depth;
                while (!containers.empty() && containers.back().depth > brace_depth) {
                    expect_variant = false;
                    containers.pop_back();
                }
                if (containers.empty() || current()->kind != "enum") enum_variant.clear();
                continue;
            }
            if (token.text == "(" || token.text == "[") {
                ++paren_depth;
                continue;
            }
            if (token.text == ")" || token.text == "]") {
                if (paren_depth > 0) --paren_depth;
                continue;
            }
            const auto* container = current();
            if (container && (container->kind == "struct" || container->kind == "enum_payload") &&
                brace_depth == container->depth &&
                token.text == ":" && i > 0 && tokens[i - 1].identifier) {
                const auto& name = tokens[i - 1];
                add_symbol("field", name.text, container->name, name.offset, name.text.size());
                continue;
            }
            if (container && container->kind == "enum" && brace_depth == container->depth &&
                paren_depth == 0) {
                if (token.text == ",") {
                    expect_variant = true;
                    enum_variant.clear();
                    continue;
                }
                if (token.identifier && expect_variant) {
                    add_symbol("variant", token.text, container->name, token.offset, token.text.size());
                    enum_variant = std::string(token.text);
                    expect_variant = false;
                    continue;
                }
            }
            if (!token.identifier) continue;

            const auto direct = index_direct_scope(brace_depth, current_scope());
            if (token.text == "package" && brace_depth == 0 && containers.empty()) {
                package.clear();
                for (std::size_t next = i + 1; next < tokens.size() && tokens[next].line == token.line; ++next) {
                    if (tokens[next].identifier || tokens[next].text == ".")
                        package += tokens[next].text;
                }
                continue;
            }
            if (direct && token.text == "impl") {
                std::string first;
                std::string after_for;
                bool saw_for = false;
                int generic_depth = 0;
                for (std::size_t next = i + 1; next < tokens.size(); ++next) {
                    const auto& part = tokens[next];
                    if (part.text == "{") break;
                    if (part.line > token.line + 6) break;
                    if (part.text == "[" || part.text == "<") {
                        ++generic_depth;
                        continue;
                    }
                    if (part.text == "]" || part.text == ">") {
                        if (generic_depth > 0) --generic_depth;
                        continue;
                    }
                    if (!part.identifier) continue;
                    if (part.text == "for") {
                        saw_for = true;
                        continue;
                    }
                    if (saw_for) {
                        if (after_for.empty()) after_for = std::string(part.text);
                    } else if (generic_depth == 0 && first.empty()) {
                        first = std::string(part.text);
                    }
                }
                const auto name = saw_for ? after_for : first;
                if (!name.empty()) {
                    add_symbol("impl", name, {}, token.offset, name.size());
                    pending = Pending{"impl", name};
                }
                continue;
            }
            if (direct && (token.text == "struct" || token.text == "enum" || token.text == "trait")) {
                if (i + 1 < tokens.size() && tokens[i + 1].identifier) {
                    const auto& name = tokens[i + 1];
                    const auto* owner = current();
                    const auto owner_name = owner ? std::string_view(owner->name) : std::string_view{};
                    add_symbol(std::string(token.text), name.text, owner_name, name.offset, name.text.size());
                    pending = Pending{std::string(token.text), std::string(name.text)};
                }
                continue;
            }
            if (direct && (token.text == "type" || token.text == "const")) {
                if (i + 1 < tokens.size() && tokens[i + 1].identifier) {
                    const auto& name = tokens[i + 1];
                    add_symbol(std::string(token.text), name.text, {}, name.offset, name.text.size());
                }
                continue;
            }
            if (direct && token.text == "let" && i + 4 < tokens.size() &&
                tokens[i + 1].identifier && tokens[i + 2].text == ":" &&
                tokens[i + 3].text == "Key" && tokens[i + 4].text == "[") {
                const auto& name = tokens[i + 1];
                add_symbol("const", name.text, {}, name.offset, name.text.size());
                continue;
            }
            if (direct && token.text == "fn" && i + 2 < tokens.size() &&
                tokens[i + 1].identifier &&
                (tokens[i + 2].text == "(" || tokens[i + 2].text == "[")) {
                const auto& name = tokens[i + 1];
                const auto* container = current();
                const auto owner = container && (container->kind == "impl" || container->kind == "trait")
                    ? std::string_view(container->name)
                    : std::string_view{};
                add_symbol("fn", name.text, owner, name.offset, name.text.size());
                continue;
            }
        }
        return tokens.size();
    }

    std::vector<std::string> workspace_files() const {
        std::set<std::string> seen;
        std::vector<std::string> result;
        for (const auto& entry : documents_)
            if (seen.insert(entry.first).second) result.push_back(entry.first);
        if (!workspace_root_.empty()) {
            std::error_code error;
            fs::recursive_directory_iterator iterator(workspace_root_, fs::directory_options::skip_permission_denied,
                                                      error);
            for (const fs::recursive_directory_iterator end; iterator != end && !error; iterator.increment(error)) {
                const auto& entry = *iterator;
                if (entry.is_directory(error)) {
                    const auto name = entry.path().filename().string();
                    if (name == ".git" || name == "build" || name == "keel-out" || name == ".keel-cache" ||
                        name == "node_modules" || name == "target" || name == ".venv" || name == "dist")
                        iterator.disable_recursion_pending();
                    continue;
                }
                if (entry.path().extension() != ".keel") continue;
                const auto path = normalized(entry.path().generic_string());
                if (seen.insert(path).second) result.push_back(path);
                if (result.size() >= max_workspace_files) break;
            }
        }
        std::ranges::sort(result);
        return result;
    }

    static std::optional<WorkspaceFileState> workspace_file_state(const std::string& path) {
        std::error_code error;
        const auto size = fs::file_size(path, error);
        if (error) return std::nullopt;
        const auto modified = fs::last_write_time(path, error);
        if (error) return std::nullopt;
        return WorkspaceFileState{size, modified};
    }

    static bool workspace_index_current(const WorkspaceIndex& index) {
        for (const auto& [path, expected] : index.disk_files) {
            const auto current = workspace_file_state(path);
            if (!current || *current != expected) return false;
        }
        return true;
    }

    const WorkspaceIndex& workspace_symbol_index() {
        if (workspace_index_ && workspace_index_->revision == revision_ &&
            workspace_index_current(*workspace_index_))
            return *workspace_index_;
        WorkspaceIndex index;
        index.revision = revision_;
        std::size_t source_bytes = 0;
        std::size_t token_count = 0;
        for (const auto& path : workspace_files()) {
            if (index.symbols.size() >= max_workspace_symbols ||
                source_bytes >= max_workspace_source_bytes ||
                token_count >= max_workspace_tokens)
                break;
            const auto file_state = overlay_.contains(path)
                ? std::optional<WorkspaceFileState>{}
                : workspace_file_state(path);
            if (!overlay_.contains(path) && !file_state) continue;
            const auto remaining_source_bytes = max_workspace_source_bytes - source_bytes;
            const auto remaining_tokens = max_workspace_tokens - token_count;
            const auto text = text_for(path, remaining_source_bytes);
            if (!text || text->size() > max_workspace_source_bytes - source_bytes) continue;
            source_bytes += text->size();
            const auto token_limit = std::min(remaining_tokens, max_workspace_tokens_per_file);
            token_count += index_source_symbols(*text, path, index.symbols, token_limit);
            auto source = std::make_shared<Text>(std::move(*text));
            if (file_state) index.disk_files.emplace(path, *file_state);
            index.sources.emplace(path, std::move(source));
        }
        workspace_index_ = std::move(index);
        return *workspace_index_;
    }

    std::string workspace_symbols(const Json& params) {
        const auto query = params.at("query").text();
        const auto& index = workspace_symbol_index();
        std::string output = "[";
        bool first = true;
        std::set<std::string> seen;
        for (const auto& symbol : index.symbols) {
            if (!fuzzy_match(symbol.name, query) && !fuzzy_match(symbol.qualified_name, query)) continue;
            const auto key = symbol.qualified_name + "\n" + symbol.file + "\n" +
                std::to_string(symbol.offset);
            if (!seen.insert(key).second) continue;
            const auto source_entry = index.sources.find(symbol.file);
            if (source_entry == index.sources.end() || !source_entry->second) continue;
            const auto& source = *source_entry->second;
            if (!first) output += ',';
            first = false;
            output += "{\"name\":" + json_string(symbol.name) + ",\"kind\":" +
                std::to_string(document_symbol_kind(symbol.kind,
                                                    symbol.kind == "fn" && !symbol.owner.empty())) +
                ",\"containerName\":" + json_string(symbol.container) + ",\"location\":" +
                location_json(uri_for(symbol.file),
                              range_for(source, symbol.offset, std::max<int64_t>(symbol.length, 1))) + "}";
            if (seen.size() >= 300) break;
        }
        return output + "]";
    }

    // ── Rename ───────────────────────────────────────────────────────────────

    static bool valid_identifier(std::string_view name) {
        static const std::set<std::string_view> keywords = {
            "as", "assert", "assert_msg", "break", "catch", "comptime", "const", "continue", "defer", "dyn",
            "else", "enum", "extern", "false", "fn", "for", "if", "impl", "import", "in", "let",
            "match", "move", "mut", "new", "orelse", "own", "package", "pub", "ref", "return", "select",
            "sizeof", "alignof", "ptr_load", "ptr_store", "struct", "test", "trait", "true", "try", "type",
            "unsafe", "while", "with", "self", "Self", "context", "fuzz", "bench"};
        if (name.empty() || !identifier_start(static_cast<unsigned char>(name.front()))) return false;
        for (const char ch : name)
            if (!identifier_char(static_cast<unsigned char>(ch))) return false;
        return !keywords.contains(name);
    }

    std::optional<Occurrence> rename_target(const std::string& path, const Json& point) {
        const auto analysis = analyze(path);
        if (!analysis) return std::nullopt;
        const auto text_value = text_for(path);
        if (!text_value) return std::nullopt;
        const Text text(*text_value);
        const auto line = point.at("line").number<std::size_t>();
        const auto character = point.at("character").number<std::size_t>();
        if (!line || !character) return std::nullopt;
        const auto offset = text.offset_at({*line, *character});
        if (!offset) return std::nullopt;
        auto occurrence = occurrence_at(*analysis, path, *offset);
        if (!occurrence) return std::nullopt;
        if (occurrence->target_file.empty() || occurrence->target_name.empty()) return std::nullopt;
        if (occurrence->target_kind == "impl") return std::nullopt;
        if (occurrence->target_name == "self" || occurrence->target_name == "Self") return std::nullopt;
        if (is_bundled_path(occurrence->target_file)) return std::nullopt;
        const auto target_text = text_for(occurrence->target_file);
        if (!target_text) return std::nullopt;
        if (occurrence->target_offset < 0 ||
            static_cast<std::size_t>(occurrence->target_offset) > target_text->size() ||
            target_text->compare(static_cast<std::size_t>(occurrence->target_offset),
                                 occurrence->target_name.size(), occurrence->target_name) != 0)
            return std::nullopt;
        return occurrence;
    }

    std::string prepare_rename(const std::string& path, const Json& point) {
        const auto target = rename_target(path, point);
        if (!target) return "null";
        const auto text_value = text_for(path);
        if (!text_value) return "null";
        const Text text(*text_value);
        const auto range = range_for(text, target->offset, std::max<int64_t>(target->length, 1));
        return "{\"range\":" + range_json(range) + ",\"placeholder\":" + json_string(target->target_name) + "}";
    }

    std::string rename(const std::string& path, const Json& params, std::string_view id) {
        const auto target = rename_target(path, params.at("position"));
        if (!target) {
            error(id, -32600, "symbol is not renameable");
            return {};
        }
        const auto new_name = params.at("newName").text();
        if (!valid_identifier(new_name)) {
            error(id, -32602, "invalid identifier");
            return {};
        }
        std::map<std::string, std::map<int64_t, Range>> edits;
        const auto add_edit = [&](const std::string& file, int64_t offset, int64_t length) {
            const auto text_value = text_for(file);
            if (!text_value) return;
            const Text file_text(*text_value);
            edits[file][offset] = range_for(file_text, offset, std::max<int64_t>(length, 1));
        };
        add_edit(target->target_file, target->target_offset, static_cast<int64_t>(target->target_name.size()));

        std::set<std::string> analyzed;
        std::vector<std::string> paths = workspace_files();
        paths.push_back(path);
        paths.push_back(target->target_file);
        for (const auto& entry : paths) {
            if (!analyzed.insert(entry).second) continue;
            const auto analysis = analyze(entry);
            if (!analysis) continue;
            for (const auto& reference : analysis->snapshot->references) {
                if (resolve_path(analysis->root, reference.target_file) != target->target_file) continue;
                if (reference.target_offset != target->target_offset) continue;
                add_edit(resolve_path(analysis->root, reference.file), reference.offset, reference.length);
            }
        }
        std::string changes = "{";
        bool first_file = true;
        for (const auto& [file, file_edits] : edits) {
            if (!first_file) changes += ',';
            first_file = false;
            changes += json_string(uri_for(file)) + ":[";
            bool first_edit = true;
            for (const auto& [offset, range] : file_edits) {
                if (!first_edit) changes += ',';
                first_edit = false;
                changes += "{\"range\":" + range_json(range) + ",\"newText\":" + json_string(new_name) + "}";
            }
            changes += "]";
        }
        changes += "}";
        reply(id, "{\"changes\":" + changes + "}");
        return {};
    }

    // ── Code actions ─────────────────────────────────────────────────────────

    std::string code_actions(const std::string& path, const Json& params) {
        const auto analysis = analyze(path);
        if (!analysis) return "[]";
        const auto text_value = text_for(path);
        if (!text_value) return "[]";
        const Text text(*text_value);
        const auto& range = params.at("range");
        const auto start_line = range.at("start").at("line").number<std::size_t>();
        const auto start_character = range.at("start").at("character").number<std::size_t>();
        const auto end_line = range.at("end").at("line").number<std::size_t>();
        const auto end_character = range.at("end").at("character").number<std::size_t>();
        if (!start_line || !start_character || !end_line || !end_character) return "[]";
        const auto start = text.offset_at({*start_line, *start_character});
        const auto end = text.offset_at({*end_line, *end_character});
        if (!start || !end) return "[]";
        const auto begin = std::min(*start, *end);
        const auto finish = std::max(*start, *end);
        std::string output = "[";
        bool first = true;
        for (const auto& lint : analysis->snapshot->lints) {
            if (resolve_path(analysis->root, lint.file) != path) continue;
            const auto lint_begin = static_cast<std::size_t>(std::max<int64_t>(lint.offset, 0));
            const auto lint_end = lint_begin + static_cast<std::size_t>(std::max<int64_t>(lint.length, 0));
            if (lint_begin > finish || lint_end < begin) continue;
            if (lint.fix_title.empty()) continue;
            if (lint.fix_start < 0 || lint.fix_end < lint.fix_start ||
                static_cast<std::size_t>(lint.fix_end) > text.data.size()) continue;
            if (lint.fix_end == lint.fix_start && lint.fix_replacement.empty()) continue;
            if (!first) output += ',';
            first = false;
            const auto diagnostic = diagnostic_json(text, lint.code, 2, lint.message, lint.offset, lint.length);
            const auto fix_range = range_for(text, lint.fix_start, lint.fix_end - lint.fix_start);
            output += "{\"title\":" + json_string(lint.fix_title) + ",\"kind\":\"quickfix\""
                ",\"isPreferred\":true,\"diagnostics\":[" + diagnostic + "],\"edit\":{\"changes\":{" +
                json_string(uri_for(path)) + ":[{\"range\":" + range_json(fix_range) + ",\"newText\":" +
                json_string(lint.fix_replacement) + "}]}}}";
        }
        return output + "]";
    }

    // ── Semantic tokens ──────────────────────────────────────────────────────

    static bool keyword_token(std::string_view word) {
        static const std::set<std::string_view> keywords = {
            "as", "assert", "assert_msg", "break", "catch", "comptime", "const", "continue", "defer", "dyn",
            "else", "enum", "extern", "false", "fn", "for", "if", "impl", "import", "in", "let",
            "match", "move", "mut", "new", "orelse", "own", "package", "pub", "ref", "return", "select",
            "sizeof", "alignof", "ptr_load", "ptr_store", "struct", "test", "trait", "true", "try", "type",
            "unsafe", "while", "with", "self", "Self"};
        return keywords.contains(word);
    }

    struct TokenInfo {
        int type = -1;
        int modifiers = 0;
    };

    static TokenInfo token_for_symbol(const Stage1Symbol& symbol) {
        TokenInfo info;
        info.modifiers |= 1;
        if (is_bundled_path(symbol.file)) info.modifiers |= 4;
        if (!symbol.deprecated.empty()) info.modifiers |= 8;
        if (symbol.kind == "struct") info.type = 2;
        else if (symbol.kind == "enum") info.type = 3;
        else if (symbol.kind == "trait") info.type = 4;
        else if (symbol.kind == "type") info.type = 1;
        else if (symbol.kind == "field") info.type = 9;
        else if (symbol.kind == "local") info.type = 8;
        else if (symbol.kind == "param") info.type = 7;
        else if (symbol.kind == "const") {
            info.type = 8;
            info.modifiers |= 2;
        } else if (symbol.kind == "fn") {
            info.type = symbol.owner.empty() ? 5 : 6;
        } else if (symbol.kind == "variant") {
            info.type = 3;
        }
        return info;
    }

    static TokenInfo token_for_reference(const Stage1Reference& reference, const Stage1Symbol* symbol) {
        TokenInfo info;
        if (symbol) {
            info = token_for_symbol(*symbol);
            info.modifiers &= ~1;
            return info;
        }
        if (is_bundled_path(reference.target_file)) info.modifiers |= 4;
        if (reference.target_kind == "struct") info.type = 2;
        else if (reference.target_kind == "enum") info.type = 3;
        else if (reference.target_kind == "trait") info.type = 4;
        else if (reference.target_kind == "type") info.type = 1;
        else if (reference.target_kind == "field") info.type = 9;
        else if (reference.target_kind == "local") info.type = 8;
        else if (reference.target_kind == "param") info.type = 7;
        else if (reference.target_kind == "const") {
            info.type = 8;
            info.modifiers |= 2;
        } else if (reference.target_kind == "fn") info.type = 5;
        else if (reference.target_kind == "variant") info.type = 3;
        return info;
    }

    std::string semantic_tokens(const std::string& path) {
        const auto analysis = analyze(path);
        if (!analysis) return "{\"data\":[]}";
        const auto text_value = text_for(path);
        if (!text_value) return "{\"data\":[]}";
        const Text text(*text_value);

        std::unordered_map<std::size_t, TokenInfo> at_offset;
        std::unordered_map<std::string, TokenInfo> by_name;
        for (const auto& reference : analysis->snapshot->references) {
            if (resolve_path(analysis->root, reference.file) != path) continue;
            const auto* symbol = find_symbol_at(*analysis, resolve_path(analysis->root, reference.target_file),
                                                reference.target_offset);
            at_offset[static_cast<std::size_t>(std::max<int64_t>(reference.offset, 0))] =
                token_for_reference(reference, symbol);
        }
        for (const auto& symbol : analysis->snapshot->symbols) {
            if (symbol.name.empty()) continue;
            const auto info = token_for_symbol(symbol);
            if (resolve_path(analysis->root, symbol.file) == path)
                at_offset[static_cast<std::size_t>(std::max<int64_t>(symbol.offset, 0))] = info;
            by_name.emplace(symbol.name, info);
        }

        struct RawToken {
            std::size_t start;
            std::size_t end;
            int type;
            int modifiers;
        };
        std::vector<RawToken> raw;
        const auto data = std::string_view(text.data);
        std::size_t i = 0;
        const auto scan_string = [&](std::size_t begin, char quote) {
            std::size_t j = begin + 1;
            while (j < data.size()) {
                if (data[j] == '\\') {
                    j += 2;
                    continue;
                }
                if (data[j] == quote) return j + 1;
                ++j;
            }
            return data.size();
        };
        while (i < data.size()) {
            const unsigned char ch = static_cast<unsigned char>(data[i]);
            if (std::isspace(ch)) {
                ++i;
                continue;
            }
            if (ch == '/' && i + 1 < data.size() && data[i + 1] == '/') {
                std::size_t end = i;
                while (end < data.size() && data[end] != '\n') ++end;
                raw.push_back({i, end, 13, 0});
                i = end;
                continue;
            }
            if (ch == '/' && i + 1 < data.size() && data[i + 1] == '*') {
                std::size_t end = i + 2;
                while (end + 1 < data.size() && !(data[end] == '*' && data[end + 1] == '/')) ++end;
                end = std::min(end + 2, data.size());
                raw.push_back({i, end, 13, 0});
                i = end;
                continue;
            }
            if (ch == '"' || ch == '\'') {
                const auto end = scan_string(i, static_cast<char>(ch));
                raw.push_back({i, end, 11, 0});
                i = end;
                continue;
            }
            if (ch == '@' && i + 1 < data.size() &&
                identifier_start(static_cast<unsigned char>(data[i + 1]))) {
                std::size_t end = i + 1;
                while (end < data.size() && identifier_char(static_cast<unsigned char>(data[end]))) ++end;
                raw.push_back({i, end, 15, 0});
                i = end;
                continue;
            }
            if (std::isdigit(ch)) {
                std::size_t end = i + 1;
                while (end < data.size() &&
                       (std::isalnum(static_cast<unsigned char>(data[end])) || data[end] == '_' ||
                        data[end] == '.'))
                    ++end;
                raw.push_back({i, end, 12, 0});
                i = end;
                continue;
            }
            if (identifier_start(ch)) {
                std::size_t end = i;
                while (end < data.size() && identifier_char(static_cast<unsigned char>(data[end]))) ++end;
                const auto word = data.substr(i, end - i);
                if ((word == "f" || word == "sql" || word == "cmd" || word == "log") && end < data.size() &&
                    data[end] == '"') {
                    const auto string_end = scan_string(end, '"');
                    raw.push_back({i, string_end, 11, 0});
                    i = string_end;
                    continue;
                }
                TokenInfo info;
                if (keyword_token(word)) {
                    info.type = 10;
                } else if (const auto found = at_offset.find(i); found != at_offset.end()) {
                    info = found->second;
                } else if (const auto found = by_name.find(std::string(word)); found != by_name.end()) {
                    info = found->second;
                    info.modifiers &= ~1;
                }
                if (info.type >= 0) raw.push_back({i, end, info.type, info.modifiers});
                i = end;
                continue;
            }
            static const std::set<std::string_view> operators = {
                "->", "=>", "..=", "..", "==", "!=", "<=", ">=", "&&", "||", "+=", "-=", "*=", "/=", "%=",
                "&=", "|=", "^=", "<<", ">>"};
            std::size_t end = i + 1;
            for (const auto candidate : operators) {
                if (data.substr(i, candidate.size()) == candidate && candidate.size() > end - i)
                    end = i + candidate.size();
            }
            raw.push_back({i, end, 14, 0});
            i = end;
        }

        struct Encoded {
            std::size_t line;
            std::size_t character;
            std::size_t length;
            int type;
            int modifiers;
        };
        std::vector<Encoded> encoded;
        for (const auto& token : raw) {
            std::size_t cursor = token.start;
            while (cursor < token.end) {
                const auto point = text.position(cursor);
                const auto next = text.data.find('\n', cursor);
                const auto line_end = next == std::string::npos ? text.data.size() : next;
                const auto segment_end = std::min(token.end, line_end);
                if (segment_end > cursor)
                    encoded.push_back({point.line, point.character,
                                       text.units(cursor, segment_end - cursor), token.type, token.modifiers});
                if (segment_end >= token.end) break;
                cursor = segment_end + 1;
            }
        }
        std::ranges::sort(encoded, [](const Encoded& a, const Encoded& b) {
            return std::tie(a.line, a.character) < std::tie(b.line, b.character);
        });
        std::string array;
        std::size_t previous_line = 0;
        std::size_t previous_character = 0;
        for (const auto& token : encoded) {
            if (token.length == 0) continue;
            const auto delta_line = token.line - previous_line;
            const auto delta_character = delta_line == 0 ? token.character - previous_character : token.character;
            if (!array.empty()) array += ',';
            array += std::to_string(delta_line) + "," + std::to_string(delta_character) + "," +
                std::to_string(token.length) + "," + std::to_string(token.type) + "," +
                std::to_string(token.modifiers);
            previous_line = token.line;
            previous_character = token.character;
        }
        return "{\"data\":[" + array + "]}";
    }

    // ── Inlay hints and formatting ───────────────────────────────────────────

    std::string inlay_hints(const std::string& path, const Json& params) {
        const auto analysis = analyze(path);
        if (!analysis) return "[]";
        const auto text_value = text_for(path);
        if (!text_value) return "[]";
        const Text text(*text_value);
        const auto& range = params.at("range");
        const auto start_line = range.at("start").at("line").number<std::size_t>();
        const auto start_character = range.at("start").at("character").number<std::size_t>();
        const auto end_line = range.at("end").at("line").number<std::size_t>();
        const auto end_character = range.at("end").at("character").number<std::size_t>();
        if (!start_line || !start_character || !end_line || !end_character) return "[]";
        const auto start_offset = text.offset_at({*start_line, *start_character});
        const auto end_offset = text.offset_at({*end_line, *end_character});
        if (!start_offset || !end_offset) return "[]";

        std::string output = "[";
        bool first = true;
        for (const auto& symbol : analysis->snapshot->symbols) {
            if (symbol.kind != "local" || symbol.type.empty()) continue;
            if (resolve_path(analysis->root, symbol.file) != path) continue;
            if (symbol.name.empty() || symbol.name.front() == '_') continue;
            const auto begin = static_cast<std::size_t>(std::max<int64_t>(symbol.offset, 0));
            const auto end = begin + static_cast<std::size_t>(std::max<int64_t>(symbol.length, 1));
            if (begin < *start_offset || begin > *end_offset) continue;
            const auto previous = text.data.rfind('\n', begin);
            const auto line_begin = previous == std::string::npos ? std::size_t{0} : previous + 1;
            const auto prefix = std::string_view(text.data).substr(line_begin, begin - line_begin);
            if (prefix.find("let") == std::string_view::npos) continue;
            std::size_t after = end;
            while (after < text.data.size() && (text.data[after] == ' ' || text.data[after] == '\t')) ++after;
            if (after < text.data.size() && text.data[after] == ':') continue;
            if (!first) output += ',';
            first = false;
            output += "{\"position\":" + position_json(text.position(end)) + ",\"label\":" +
                json_string(": " + symbol.type) + ",\"kind\":1,\"paddingLeft\":false,\"paddingRight\":false}";
        }
        return output + "]";
    }

    std::string formatting(const std::string& path) {
        const auto text_value = text_for(path);
        if (!text_value) return "[]";
        const auto formatted = format_document(path, *text_value);
        if (!formatted || *formatted == *text_value) return "[]";
        const Text text(*text_value);
        return "[{\"range\":" + range_json(full_range(text)) + ",\"newText\":" + json_string(*formatted) + "}]";
    }

    // ── Dispatch ─────────────────────────────────────────────────────────────

    void open_document(const Json& document) {
        const auto uri = document.at("uri").text();
        const auto path = path_for(uri);
        if (path.empty()) return;
        original_uris_[path] = uri;
        overlay_[path] = document.at("text").text();
        documents_[path] = {uri, document.at("version").number<int64_t>().value_or(0)};
        ++revision_;
        if (workspace_root_.empty()) workspace_root_ = fs::path(path).parent_path().generic_string();
        diagnose_documents(path);
    }

    void change_document(const Json& document, const Json& params) {
        const auto uri = document.at("uri").text();
        const auto path = path_for(uri);
        const auto found = documents_.find(path);
        if (found == documents_.end()) return;
        const auto version = document.at("version").number<int64_t>();
        if (version && *version <= found->second.version) return;
        for (const auto& change : params.at("contentChanges").items()) {
            if (!change.at("range").source.empty()) continue;
            if (const auto* text = std::get_if<std::string>(&change.at("text").value); text) overlay_[path] = *text;
        }
        found->second.version = version.value_or(found->second.version + 1);
        ++revision_;
        diagnose_documents(path);
    }

    void close_document(const Json& document) {
        const auto path = path_for(document.at("uri").text());
        const auto found = documents_.find(path);
        if (found == documents_.end()) return;
        publish(found->second, "");
        documents_.erase(found);
        overlay_.erase(path);
        ++revision_;
        diagnose_documents();
    }

    void save_document(const Json& document, const Json& params) {
        const auto path = path_for(document.at("uri").text());
        if (path.empty()) return;
        if (const auto* text = std::get_if<std::string>(&params.at("text").value)) overlay_[path] = *text;
        ++revision_;
        if (documents_.contains(path)) diagnose_documents(path);
    }

    void diagnose_documents([[maybe_unused]] const std::string& path = {}) {
#if KEEL_HOST_ONLY
        diagnose_stage1();
#else
        if (path.empty() ? stage1_ : probe_stage1(path)) diagnose_stage1();
        else fallback_diagnose();
#endif
    }

    static std::string capabilities_json() {
        return R"({"capabilities":{"positionEncoding":"utf-16","textDocumentSync":)"
               R"({"openClose":true,"change":1,"save":{"includeText":false}},)"
               R"("hoverProvider":true,"definitionProvider":true,"referencesProvider":true,)"
               R"("completionProvider":{"triggerCharacters":[".",":"],"resolveProvider":false},)"
               R"("signatureHelpProvider":{"triggerCharacters":["(",","]},)"
               R"("documentSymbolProvider":true,"workspaceSymbolProvider":true,)"
               R"("renameProvider":{"prepareProvider":true},)"
               R"("codeActionProvider":{"codeActionKinds":["quickfix"]},)"
               R"("semanticTokensProvider":{"legend":{"tokenTypes":["namespace","type","struct","enum",)"
               R"("interface","function","method","parameter","variable","property","keyword","string",)"
               R"("number","comment","operator","decorator"],"tokenModifiers":["declaration","readonly",)"
               R"("defaultLibrary","deprecated"]},"full":true},)"
               R"("inlayHintProvider":true,"documentFormattingProvider":true},)"
               R"("serverInfo":{"name":"keelc","version":"0.2.0"}})";
    }

    void handle_stage1_request(std::string_view method, const Json& params, std::string_view id) {
        if (method == "workspace/symbol") {
            reply(id, workspace_symbols(params));
            return;
        }
        const auto uri = params.at("textDocument").at("uri").text();
        const auto path = path_for(uri);
        if (path.empty()) {
            if (method == "textDocument/semanticTokens/full") {
                reply(id, "{\"data\":[]}");
            } else if (method == "textDocument/rename" || method == "textDocument/prepareRename" ||
                       method == "textDocument/hover" || method == "textDocument/signatureHelp" ||
                       method == "textDocument/definition") {
                reply(id, "null");
            } else if (method == "textDocument/references" || method == "textDocument/completion" ||
                       method == "textDocument/documentSymbol" || method == "textDocument/codeAction" ||
                       method == "textDocument/inlayHint" || method == "textDocument/formatting") {
                reply(id, "[]");
            } else {
                error(id, -32601, "Method not found");
            }
            return;
        }
        if (method == "textDocument/hover") {
            reply(id, hover(path, params.at("position")));
        } else if (method == "textDocument/definition") {
            reply(id, definition(path, params.at("position")));
        } else if (method == "textDocument/references") {
            reply(id, references(path, params, params.at("context").at("includeDeclaration").flag()));
        } else if (method == "textDocument/completion") {
            reply(id, completion(path, params));
        } else if (method == "textDocument/signatureHelp") {
            reply(id, signature_help(path, params.at("position")));
        } else if (method == "textDocument/documentSymbol") {
            reply(id, document_symbols(path));
        } else if (method == "textDocument/prepareRename") {
            reply(id, prepare_rename(path, params.at("position")));
        } else if (method == "textDocument/rename") {
            rename(path, params, id);
        } else if (method == "textDocument/codeAction") {
            reply(id, code_actions(path, params));
        } else if (method == "textDocument/semanticTokens/full") {
            reply(id, semantic_tokens(path));
        } else if (method == "textDocument/inlayHint") {
            reply(id, inlay_hints(path, params));
        } else if (method == "textDocument/formatting") {
#if KEEL_HOST_ONLY
            if (!has_stage1_formatter()) {
                error(id, -32603, "Stage-1 formatter is not linked");
                return;
            }
#endif
            reply(id, formatting(path));
        } else {
            error(id, -32601, "Method not found");
        }
    }

    void handle_request(std::string_view method, const Json& params, std::string_view id) {
#if KEEL_HOST_ONLY
        handle_stage1_request(method, params, id);
#else
        if (stage1_) {
            if (method != "workspace/symbol") {
                const auto uri = params.at("textDocument").at("uri").text();
                const auto path = path_for(uri);
                if (!path.empty()) probe_stage1(path);
            }
        }
        if (stage1_) {
            handle_stage1_request(method, params, id);
            return;
        }
        const auto uri = params.at("textDocument").at("uri").text();
        const auto path = path_for(uri);
        if (method == "textDocument/hover")
            reply(id, path.empty() ? "null" : fallback_hover(path, params.at("position")));
        else if (method == "textDocument/formatting")
            reply(id, path.empty() ? "[]" : fallback_formatting(path));
        else
            error(id, -32601, "Method not found");
#endif
    }

    bool dispatch(const Json& message) {
        const auto& id = message.at("id");
        const bool request = !id.source.empty();
        const auto method = message.at("method").text();
        if (message.at("jsonrpc").text() != "2.0" || method.empty() ||
            (request && !std::holds_alternative<std::monostate>(id.value) &&
             !std::holds_alternative<Json::Number>(id.value) && !std::holds_alternative<std::string>(id.value))) {
            error("null", -32600, "Invalid Request");
            return false;
        }
        if (method == "exit" && !request) return true;
        if (method == "initialize" && request && !initialized_) {
#if KEEL_HOST_ONLY
            if (!has_stage1_analyzer()) {
                error(id.source, -32603, stage1_analysis_error());
                return false;
            }
#endif
            initialized_ = true;
            const auto& params = message.at("params");
            auto root_uri = params.at("rootUri").text();
            if (root_uri.empty()) {
                for (const auto& folder : params.at("workspaceFolders").items()) {
                    root_uri = folder.at("uri").text();
                    if (!root_uri.empty()) break;
                }
            }
            if (!root_uri.empty()) workspace_root_ = path_for(root_uri);
            reply(id.source, capabilities_json());
        } else if (!initialized_) {
            if (request) error(id.source, -32002, "Server not initialized");
        } else if (shutdown_) {
            if (request) error(id.source, -32600, "Server shut down");
        } else if (method == "shutdown" && request) {
            shutdown_ = true;
            reply(id.source, "null");
        } else if (request) {
            handle_request(method, message.at("params"), id.source);
        } else {
            const auto& params = message.at("params");
            if (method == "textDocument/didOpen") open_document(params.at("textDocument"));
            else if (method == "textDocument/didChange")
                change_document(params.at("textDocument"), params);
            else if (method == "textDocument/didSave")
                save_document(params.at("textDocument"), params);
            else if (method == "textDocument/didClose") close_document(params.at("textDocument"));
        }
        return false;
    }
};

}  // namespace keel::driver
