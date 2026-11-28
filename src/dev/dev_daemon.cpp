#ifdef _WIN32
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <winsock2.h>
#ifdef _MSC_VER
#pragma comment(lib, "Ws2_32.lib")
#endif
#else
#include <fcntl.h>
#include <netinet/in.h>
#include <poll.h>
#include <sys/socket.h>
#include <unistd.h>
#endif

#include "keel/dev/dev_daemon.hpp"
#include "keel/common/sha256.hpp"
#include "keel/sema/json.hpp"

#include <algorithm>
#include <atomic>
#include <cerrno>
#include <cctype>
#include <charconv>
#include <chrono>
#include <condition_variable>
#include <fstream>
#include <limits>
#include <map>
#include <mutex>
#include <set>
#include <stdexcept>
#include <string_view>
#include <thread>
#include <utility>

namespace keel::dev {
namespace {

namespace fs = std::filesystem;

using Tokens = std::vector<std::string_view>;

bool word_byte(char c) {
    const auto byte = static_cast<unsigned char>(c);
    return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
           (c >= '0' && c <= '9') || byte >= 0x80 || c == '_';
}

bool skip_comment(std::string_view source, size_t& i) {
    if (source.substr(i, 2) == "//") {
        const auto end = source.find('\n', i + 2);
        i = std::min(end, source.size());
        return true;
    }
    if (source.substr(i, 2) != "/*") return false;
    size_t depth = 1;
    i += 2;
    while (i < source.size() && depth) {
        if (source.substr(i, 2) == "/*") {
            ++depth;
            i += 2;
        } else if (source.substr(i, 2) == "*/") {
            --depth;
            i += 2;
        } else {
            ++i;
        }
    }
    if (depth) throw std::runtime_error("unterminated comment");
    return true;
}

bool template_tag(std::string_view tag) {
    return tag == "f" || tag == "sql" || tag == "cmd" || tag == "log";
}

size_t quoted_end(std::string_view source, size_t start, bool interpolated, unsigned depth = 0) {
    if (depth == 128) throw std::runtime_error("template nesting limit exceeded");
    const char quote = source[start];
    for (size_t i = start + 1; i < source.size();) {
        const char c = source[i++];
        if (c == quote) return i;
        if (c == '\n' || c == '\r') break;
        if (c == '\\' && i < source.size()) {
            ++i;
        } else if (interpolated && (c == '{' || c == '}') && i < source.size() && source[i] == c) {
            ++i;
        } else if (interpolated && c == '{') {
            size_t braces = 1;
            while (braces && i < source.size()) {
                if (skip_comment(source, i)) continue;
                const char next = source[i];
                if (next == '"' || next == '\'') {
                    i = quoted_end(source, i, false, depth + 1);
                } else if (word_byte(next)) {
                    const auto first = i++;
                    while (i < source.size() && word_byte(source[i])) ++i;
                    if (i < source.size() && source[i] == '"' &&
                        template_tag(source.substr(first, i - first)))
                        i = quoted_end(source, i, true, depth + 1);
                } else {
                    ++i;
                    if (next == '{') ++braces;
                    if (next == '}') --braces;
                }
            }
        }
    }
    throw std::runtime_error("unterminated literal");
}

Tokens tokenize(std::string_view source) {
    Tokens tokens;
    bool newline = false;
    for (size_t i = 0; i < source.size();) {
        const char c = source[i];
        if (std::isspace(static_cast<unsigned char>(c))) {
            newline |= c == '\n';
            ++i;
            continue;
        }
        if (skip_comment(source, i)) continue;
        const auto start = i++;
        if (c == '"' || c == '\'') {
            i = quoted_end(source, start, false);
        } else if (word_byte(c)) {
            while (i < source.size() && word_byte(source[i])) ++i;
            if (i < source.size() && source[i] == '"' && template_tag(source.substr(start, i - start)))
                i = quoted_end(source, i, true);
        } else {
            constexpr std::string_view pairs[] = {
                "::", "..", "++", "+=", "->", "-=", "*=", "/=", "%=", "!=", "&&", "&=",
                "||", "|=", "^=", "==", "=>", "<<", "<=", ">>", ">=",
            };
            const auto pair = source.substr(start, 2);
            if (std::ranges::find(pairs, pair) != std::end(pairs)) {
                ++i;
                if ((pair == "<<" || pair == ">>" || pair == "..") && i < source.size() && source[i] == '=')
                    ++i;
            }
        }
        const auto token = source.substr(start, i - start);
        if (newline && !tokens.empty()) {
            const auto prev = tokens.back();
            // Keep automatic statement boundaries for bodies and struct fields.
            constexpr std::string_view no_end[] = {
                "fn", "struct", "pub", "comptime", "package", "import", "lazy",
                "let", "const", "mut", "move", "own", "ref", "dyn", "if", "else",
                "match", "while", "for", "in", "as", "catch", "orelse", "impl", "type",
            };
            constexpr std::string_view no_start[] = {".", "catch", "orelse", "else", ";", "}", ")", "]", ","};
            const char last = prev.back();
            if ((word_byte(last) || last == '"' || last == '\'' || last == ')' || last == ']' || last == '}') &&
                std::ranges::find(no_end, prev) == std::end(no_end) &&
                std::ranges::find(no_start, token) == std::end(no_start))
                tokens.emplace_back(";");
        }
        newline = false;
        tokens.push_back(token);
    }
    while (!tokens.empty() && tokens.back() == ";") tokens.pop_back();
    return tokens;
}

// This pass identifies declaration boundaries and layout tokens. Typed lowering
// and import contracts are checked by the caller and the patch engine.
struct SourceShape {
    Tokens logic;
    std::map<std::string_view, Tokens> views;
    std::map<std::string_view, Tokens> layouts;
};

char closing_delimiter(std::string_view token) {
    if (token == "(") return ')';
    if (token == "[") return ']';
    if (token == "{") return '}';
    return 0;
}

using ViewNames = WorkspaceWatcher::ResolvedViews::mapped_type;

SourceShape source_shape(std::string_view source, const ViewNames& resolved_views) {
    const auto tokens = tokenize(source);
    const auto count = tokens.size();
    std::vector<size_t> ends(count, count);
    std::vector<size_t> open;
    for (size_t i = 0; i < count; ++i) {
        const auto token = tokens[i];
        if (closing_delimiter(token)) {
            open.push_back(i);
        } else if (token == ")" || token == "]" || token == "}") {
            if (open.empty() || closing_delimiter(tokens[open.back()]) != token.front())
                throw std::runtime_error("unbalanced delimiters");
            ends[open.back()] = i + 1;
            open.pop_back();
        }
    }
    if (!open.empty()) throw std::runtime_error("unbalanced delimiters");
    const auto next = [&](size_t i) { return closing_delimiter(tokens[i]) ? ends[i] : i + 1; };
    const auto at = [&](size_t i) { return i < count ? tokens[i] : std::string_view{}; };

    SourceShape shape;
    size_t i = 0;
    while (i < count) {
        if (tokens[i] == ";") {
            ++i;
            continue;
        }
        const auto start = i;
        bool view = false;
        bool bare_view = false;
        bool pure = false;
        bool ordinary = true;
        while (at(i) == "@" || at(i) == "pub" || at(i) == "comptime") {
            if (at(i++) != "@") continue;
            const auto first = i;
            if (at(i).empty() || !word_byte(at(i).front())) break;
            ++i;
            while (at(i) == "." && !at(i + 1).empty() && word_byte(at(i + 1).front())) i += 2;
            const bool ui_view = i == first + 5 && at(first) == "x" &&
                at(first + 2) == "ui" && at(first + 4) == "view";
            view |= ui_view;
            const auto annotation = i == first + 1 ? at(first) : std::string_view{};
            bare_view |= annotation == "view";
            pure |= annotation == "pure";
            ordinary &= ui_view || annotation == "view" || annotation == "pure" ||
                annotation == "no_alloc" || annotation == "no_suspend";
            if (at(i) == "(") i = next(i);
            while (at(i) == ";") ++i;
        }
        const auto keyword = at(i);
        const auto name = at(i + 1);
        const bool is_view = view || (bare_view && resolved_views.contains(name));
        size_t body = i;
        while (body < count && at(body) != "{" && at(body) != ";") body = next(body);
        const bool has_body = at(body) == "{";
        size_t end = has_body ? next(body) : body;
        // Declarations whose expression contains a block still belong to logic.
        if (keyword != "fn" && keyword != "struct" && keyword != "impl" &&
            keyword != "trait" && keyword != "enum" && end < count)
            while (end < count && at(end) != ";") end = next(end);

        bool style = false;
        if (has_body && keyword == "fn") {
            for (size_t part = i + 2; part < body; part = next(part)) {
                if (at(part) != "->") continue;
                size_t type = part + 1;
                while (type + 2 < body && (at(type + 1) == "." || at(type + 1) == "::")) type += 2;
                style = at(type) == "Style" &&
                    (type + 1 == body || (at(type + 1) == "[" && next(type + 1) == body));
                break;
            }
        }

        if (has_body && keyword == "struct") {
            Tokens layout;
            for (size_t part = start; part <= body; ++part)
                if (at(part) != ";" && at(part) != "pub") layout.push_back(at(part));
            size_t field = body + 1;
            while (field < end - 1) {
                if (at(field) == ";" || at(field) == ",") {
                    ++field;
                    continue;
                }
                size_t after = field;
                while (after < end - 1 && at(after) != ";" && at(after) != "," && at(after) != "=")
                    after = next(after);
                for (size_t part = field; part < after; ++part)
                    if (at(part) != "pub") layout.push_back(at(part));
                layout.emplace_back(",");
                while (after < end - 1 && at(after) != ";" && at(after) != ",") after = next(after);
                field = after;
            }
            if (!shape.layouts.emplace(name, std::move(layout)).second)
                throw std::runtime_error("duplicate struct");
        }

        if (has_body && keyword == "fn" && ordinary && (is_view || (!bare_view && pure && style))) {
            if (!shape.views.emplace(name, Tokens(tokens.begin() + body + 1, tokens.begin() + end - 1)).second)
                throw std::runtime_error("duplicate view or style function");
            shape.logic.insert(shape.logic.end(), tokens.begin() + start, tokens.begin() + body + 1);
            shape.logic.emplace_back("}");
        } else {
            shape.logic.insert(shape.logic.end(), tokens.begin() + start, tokens.begin() + end);
        }
        i = std::max(end, start + 1);
    }
    return shape;
}

void classify_source(WorkspaceEdit& edit, std::string_view previous,
                     const WorkspaceWatcher::ResolvedViews& resolved) {
    edit.kind = WorkspaceEditKind::Logic;
    try {
        static const ViewNames none;
        const auto found = resolved.find(edit.path);
        const auto& views = found == resolved.end() ? none : found->second;
        const auto before = source_shape(previous, views);
        const auto after = source_shape(edit.contents ? std::string_view(*edit.contents) : std::string_view{}, views);
        if (before.layouts != after.layouts) {
            edit.kind = WorkspaceEditKind::StateLayout;
        } else if (before.logic == after.logic) {
            for (const auto& [name, body] : after.views) {
                const auto old = before.views.find(name);
                if (old == before.views.end() || old->second != body) edit.dirty_functions.emplace_back(name);
            }
            edit.kind = edit.dirty_functions.empty() ? WorkspaceEditKind::Unchanged : WorkspaceEditKind::View;
        }
    } catch (const std::runtime_error&) {
        // Let the downstream compiler diagnose an incomplete or ambiguous edit.
    }
}

bool is_hir(const fs::path& file) {
    return file.filename().native().ends_with(fs::path(".view_hir.json").native());
}

std::string read_file(const fs::path& file, uintmax_t size) {
    std::ifstream in(file, std::ios::binary);
    if (size > std::string{}.max_size() ||
        size > static_cast<uintmax_t>(std::numeric_limits<std::streamsize>::max()))
        throw std::runtime_error("workspace file too large: " + file.string());
    std::string bytes(static_cast<size_t>(size), '\0');
    if (!in || !in.read(bytes.data(), static_cast<std::streamsize>(size)) ||
        in.peek() != std::char_traits<char>::eof() || in.bad())
        throw std::runtime_error("cannot read workspace file: " + file.string());
    return bytes;
}

} // namespace

struct WorkspaceWatcher::Impl {
    struct File {
        fs::file_time_type mtime;
        uintmax_t size;
        std::array<uint8_t, 32> digest;
        std::shared_ptr<const std::string> contents;
        const DevCompileTarget* target;
    };

    fs::path workspace;
    std::map<fs::path, DevCompileTarget> packages;
    ResolvedViews resolved_views;
    std::map<fs::path, File> accepted;
    std::map<fs::path, File> observed;
    std::vector<WorkspaceEdit> edits;
    bool pending = false;

    const DevCompileTarget& owner(const fs::path& file) const {
        auto dir = file.parent_path();
        for (;;) {
            if (const auto match = packages.find(dir); match != packages.end()) return match->second;
            if (dir.empty()) throw std::runtime_error("no package or CGU owns: " + file.string());
            dir = dir.parent_path();
        }
    }
};

WorkspaceWatcher::WorkspaceWatcher(fs::path workspace, std::vector<DevPackageRoot> packages)
    : impl_(std::make_unique<Impl>()) {
    impl_->workspace = fs::absolute(workspace).lexically_normal();
    for (auto& package : packages) {
        auto root = package.root.lexically_normal();
        if (root.is_absolute() || root.has_root_path() || (!root.empty() && *root.begin() == "..") ||
            package.target.package.empty() || package.target.cgu.empty())
            throw std::invalid_argument("invalid workspace package root: " + root.string());
        if (root == ".") root.clear();
        if (root.filename().empty()) root = root.parent_path();
        if (!impl_->packages.emplace(std::move(root), std::move(package.target)).second)
            throw std::invalid_argument("duplicate workspace package root");
    }
}

WorkspaceWatcher::~WorkspaceWatcher() = default;
WorkspaceWatcher::WorkspaceWatcher(WorkspaceWatcher&&) noexcept = default;
WorkspaceWatcher& WorkspaceWatcher::operator=(WorkspaceWatcher&&) noexcept = default;

void WorkspaceWatcher::set_resolved_views(ResolvedViews views) {
    impl_->resolved_views = std::move(views);
}

const std::vector<WorkspaceEdit>& WorkspaceWatcher::scan() {
    auto& state = *impl_;
    state.pending = false;
    state.observed.clear();
    state.edits.clear();
    for (auto it = fs::recursive_directory_iterator(state.workspace); it != fs::recursive_directory_iterator(); ++it) {
        const auto& entry = *it;
        if (entry.path().filename() == ".git") {
            it.disable_recursion_pending();
            continue;
        }
        const bool hir = is_hir(entry.path());
        if (!hir && entry.path().extension() != ".keel") continue;
        if (!fs::is_regular_file(entry.symlink_status())) continue;
        const auto relative = entry.path().lexically_relative(state.workspace);
        const auto previous = state.accepted.find(relative);
        const auto mtime = entry.last_write_time();
        const auto size = entry.file_size();
        if (previous != state.accepted.end() && previous->second.mtime == mtime && previous->second.size == size) {
            state.observed.emplace(relative, previous->second);
            continue;
        }

        const auto& target = state.owner(relative);
        auto contents = std::make_shared<const std::string>(read_file(entry.path(), size));
        if (fs::last_write_time(entry.path()) != mtime || fs::file_size(entry.path()) != size)
            throw std::runtime_error("workspace file changed while being read: " + relative.string());
        const auto digest = common::sha256_bytes(*contents);
        state.observed.emplace(relative, Impl::File{mtime, size, digest, contents, &target});
        if (previous != state.accepted.end() && previous->second.digest == digest) continue;

        WorkspaceEdit edit{relative, target, WorkspaceEditKind::ViewHir, *contents, {}};
        if (!hir) {
            classify_source(edit, previous != state.accepted.end() ?
                std::string_view(*previous->second.contents) : std::string_view{}, state.resolved_views);
        }
        state.edits.push_back(std::move(edit));
    }
    for (const auto& [path, file] : state.accepted) {
        if (state.observed.contains(path)) continue;
        WorkspaceEdit edit{path, *file.target, WorkspaceEditKind::ViewHir, std::nullopt, {}};
        if (!is_hir(path)) classify_source(edit, *file.contents, state.resolved_views);
        state.edits.push_back(std::move(edit));
    }
    std::ranges::sort(state.edits, {}, &WorkspaceEdit::path);
    state.pending = true;
    return state.edits;
}

void WorkspaceWatcher::accept() noexcept {
    auto& state = *impl_;
    if (state.pending) {
        state.accepted.swap(state.observed);
        state.observed.clear();
        state.pending = false;
    }
}

namespace {

using namespace view_backend;
using Clock = std::chrono::steady_clock;
using ArtifactIds = std::map<fs::path, std::set<uint64_t>>;

constexpr std::string_view child_marker = "<!--keel-dev-child:";

SsrRenderResult mark_child(void*, const ChildViewImport& child, const SsrRowScope*,
                           SsrBuffer& out) noexcept {
    char digits[20];
    const auto end = std::to_chars(std::begin(digits), std::end(digits), child.child_view_id).ptr;
    return out.write(child_marker) && out.write({digits, static_cast<size_t>(end - digits)}) &&
           out.write("-->") ? SsrRenderResult::Ok : SsrRenderResult::OutputRejected;
}

std::shared_ptr<const DevCachedView> compile_view(const DevViewInput& input, std::string digest,
                                                  const DevPatchOptions& options) {
    const auto& unit = input.unit;
    auto context = input.ssr_context ? input.ssr_context()
        : options.ssr_context ? options.ssr_context(unit) : DevSsrContext{};
    context.options.inline_critical_css = false;
    context.data.render_child = mark_child;
    const auto ssr = compile_view_hir_to_ssr(unit, context.options);
    auto view = std::make_shared<DevCachedView>();
    view->unit_digest = std::move(digest);
    view->atomic_css = ssr.css();
    SsrBuffer out([](void* target, std::string_view chunk) noexcept {
        try {
            *static_cast<std::string*>(target) += chunk;
            return true;
        } catch (...) {
            return false;
        }
    }, &view->ssr_html);

    std::vector<char> scratch;
    for (;;) {
        const auto rendered = render_ssr_stream(ssr, context.data, out);
        if (rendered == SsrRenderResult::Ok) break;
        if (rendered != SsrRenderResult::ScratchExhausted || context.data.scratch.size() > scratch.max_size() / 2)
            throw std::runtime_error("cannot render SSR for ViewHIR unit " + std::to_string(unit.view_id));
        scratch.resize(std::max<size_t>(8192, context.data.scratch.size() * 2));
        context.data.scratch = scratch;
        view->ssr_html.clear();
        out.reset();
    }

    KviewEncodeOptions wire_options;
    wire_options.include_source_map = true;
    wire_options.html = KviewHtml{{view->ssr_html}, {view->atomic_css}};
    view->kview_bytes = encode_kview_module(unit, wire_options);
    return view;
}

struct ViewEntry {
    DevViewInput input;
    std::shared_ptr<const DevCachedView> output;
};

using ViewCache = std::map<uint64_t, ViewEntry>;

struct Candidate {
    DevViewInput input;
    std::string digest;
    std::string origin;
};

using Candidates = std::map<uint64_t, Candidate>;

void add_candidate(Candidates& candidates, DevViewInput input, std::string origin) {
    const auto id = input.unit.view_id;
    if (input.target.package.empty() || input.target.cgu.empty())
        throw std::runtime_error("missing package or CGU for ViewHIR unit " + std::to_string(id) + ": " + origin);
    auto digest = compute_view_hir_digest(input.unit);
    if (!input.ssr_data_digest.empty()) digest += ':' + input.ssr_data_digest;
    if (const auto old = candidates.find(id); old != candidates.end()) {
        if (old->second.digest != digest || old->second.input.target != input.target)
            throw std::runtime_error("conflicting ViewHIR unit " + std::to_string(id) + " from " +
                                     old->second.origin + " and " + origin);
        return;
    }
    candidates.emplace(id, Candidate{std::move(input), std::move(digest), std::move(origin)});
}

void read_artifact(Candidates& candidates, ArtifactIds& artifacts, const WorkspaceEdit& edit) {
    try {
        std::set<uint64_t> ids;
        if (edit.contents) {
            const auto add_record = [&](std::string_view record, const sema::Json& document) {
                if (document.at("schema").text() == "keel.ui_state_schemas.v1") return;
                auto unit = parse_view_hir_json(record);
                if (!ids.insert(unit.view_id).second)
                    throw std::runtime_error("duplicate ViewHIR unit " + std::to_string(unit.view_id));
                add_candidate(candidates, {std::move(unit), edit.target}, edit.path.string());
            };
            std::string_view remaining = *edit.contents;
            bool first_record = true;
            while (!remaining.empty()) {
                const auto newline = remaining.find('\n');
                const auto record = remaining.substr(0, newline);
                remaining.remove_prefix(newline == remaining.npos ? remaining.size() : newline + 1);
                if (record.find_first_not_of(" \t\r") == record.npos) continue;
                sema::Json document;
                try {
                    document = sema::JsonReader(record).read();
                } catch (const std::runtime_error&) {
                    if (!first_record || remaining.empty()) throw;
                    // A standalone ViewHIR artifact may be formatted across multiple lines.
                    add_record(*edit.contents, sema::JsonReader(*edit.contents).read());
                    break;
                }
                add_record(record, document);
                first_record = false;
            }
        }
        if (ids.empty()) artifacts.erase(edit.path);
        else artifacts.insert_or_assign(edit.path, std::move(ids));
    } catch (const std::runtime_error& e) {
        throw std::runtime_error(edit.path.string() + ": " + e.what());
    }
}

void validate_artifacts(const ArtifactIds& artifacts) {
    std::map<uint64_t, fs::path> paths;
    for (const auto& [path, ids] : artifacts) {
        for (const auto id : ids) {
            auto [previous, inserted] = paths.try_emplace(id, path);
            if (!inserted)
                throw std::runtime_error("duplicate ViewHIR unit " + std::to_string(id) + " in " +
                                         previous->second.string() + " and " + path.string());
        }
    }
}

ViewCache build_views(Candidates& candidates, const ViewCache& existing, const DevPatchOptions& options) {
    ViewCache built;
    for (auto& [id, candidate] : candidates) {
        const auto cached = existing.find(id);
        const bool hit = cached != existing.end() && cached->second.output->unit_digest == candidate.digest;
        if (hit) continue;
        try {
            auto output = compile_view(candidate.input, std::move(candidate.digest), options);
            built.emplace(id, ViewEntry{std::move(candidate.input), std::move(output)});
        } catch (const std::runtime_error& e) {
            throw std::runtime_error(candidate.origin + ": " + e.what());
        }
    }
    return built;
}

bool compiled_imports_match(const ViewHirUnit& before, const ViewHirUnit& after) {
    return before.callback_imports == after.callback_imports &&
           before.field_imports == after.field_imports &&
           before.child_imports == after.child_imports;
}

bool layout_matches(const ViewHirUnit& before, const ViewHirUnit& after) {
    return before.target_abi_id == after.target_abi_id &&
           before.state_layout_fingerprint == after.state_layout_fingerprint;
}

constexpr size_t preview_event_history = 32;

std::shared_ptr<const std::string> preview_event(uint64_t generation, const DevHotPatch* patch) {
    auto fields = JsonValue::Object{{"generation", JsonValue::integer(generation)}};
    std::string_view name = "preview_reset";
    if (patch) {
        name = "fast_refresh_path0";
        JsonValue::Array ids;
        for (const auto& view : patch->dirty_views)
            ids.push_back(JsonValue::string(std::to_string(view.view_id)));
        fields.emplace_back("dirty_views", JsonValue::array(std::move(ids)));
        fields.emplace_back("kview_url", JsonValue::string("/patch.kview"));
    }
    std::string message = "id: " + std::to_string(generation) + "\nevent: ";
    message += name;
    message += "\ndata: " + JsonValue::object(std::move(fields)).serialize() + "\n\n";
    return std::make_shared<const std::string>(std::move(message));
}

uint32_t telemetry_ms(double elapsed) {
    return static_cast<uint32_t>(std::min(elapsed, double{std::numeric_limits<uint32_t>::max()}));
}

} // namespace

struct DevPatchEngine::Impl {
    Impl(WorkspaceWatcher watcher, DevPatchOptions options)
        : watcher(std::move(watcher)), options(std::move(options)) {
        if (this->options.isolation) generation = this->options.isolation->active_generation();
    }

    WorkspaceWatcher watcher;
    DevPatchOptions options;
    bool initialized = false;
    ArtifactIds artifacts;
    std::optional<ArtifactIds> planned_artifacts;
    std::optional<DevRefreshPath> compiled_path;
    Clock::time_point compiled_start;

    // One writer runs poll/compile and readers borrow published outputs.
    mutable std::mutex publication;
    std::condition_variable publication_changed;
    std::array<std::shared_ptr<const std::string>, preview_event_history> events;
    ViewCache views;
    uint64_t generation = 0;
    std::shared_ptr<const DevHotPatch> latest_patch;
};

DevPatchEngine::DevPatchEngine(WorkspaceWatcher watcher, DevPatchOptions options)
    : impl_(std::make_shared<Impl>(std::move(watcher), std::move(options))) {}

DevPatchEngine::~DevPatchEngine() = default;

void DevPatchEngine::initialize(std::span<const DevViewInput> initial_views) {
    auto& state = *impl_;
    if (state.initialized) throw std::logic_error("dev patch engine already initialized");
    ArtifactIds artifacts;
    Candidates candidates;
    for (const auto& edit : state.watcher.scan()) {
        if (edit.kind == WorkspaceEditKind::ViewHir) read_artifact(candidates, artifacts, edit);
    }
    validate_artifacts(artifacts);
    for (const auto& input : initial_views) add_candidate(candidates, input, input.unit.module);
    auto views = build_views(candidates, {}, state.options);
    const std::lock_guard lock(state.publication);
    state.views.swap(views);
    state.artifacts.swap(artifacts);
    state.watcher.accept();
    state.initialized = true;
}

DevRefreshResult DevPatchEngine::refresh() {
    const auto start = Clock::now();
    auto& state = *impl_;
    if (!state.initialized) throw std::logic_error("dev patch engine needs an initial generation");
    state.compiled_path.reset();

    DevRefreshResult result;
    Candidates candidates;
    std::set<DevCompileTarget> affected;
    const auto route = [&](DevRefreshPath path, const DevCompileTarget& target) {
        if (!result.path || path == DevRefreshPath::PathB_StateMigration) result.path = path;
        affected.insert(target);
    };

    std::optional<ArtifactIds> artifacts;
    for (const auto& edit : state.watcher.scan()) {
        switch (edit.kind) {
            case WorkspaceEditKind::Unchanged: break;
            case WorkspaceEditKind::Logic:
                route(DevRefreshPath::PathA_LogicHotSwap, edit.target);
                break;
            case WorkspaceEditKind::StateLayout:
                route(DevRefreshPath::PathB_StateMigration, edit.target);
                break;
            case WorkspaceEditKind::ViewHir: {
                if (!artifacts) artifacts = state.artifacts;
                read_artifact(candidates, *artifacts, edit);
                const auto old = state.artifacts.find(edit.path);
                if (old != state.artifacts.end()) {
                    const auto next = artifacts->find(edit.path);
                    if (next == artifacts->end() || next->second != old->second)
                        route(DevRefreshPath::PathA_LogicHotSwap, edit.target);
                }
                break;
            }
            case WorkspaceEditKind::View:
                if (!state.options.lower_views)
                    throw std::runtime_error("no ViewHIR lowerer configured for " + edit.path.string());
                try {
                    for (auto& input : state.options.lower_views(edit))
                        add_candidate(candidates, std::move(input), edit.path.string());
                } catch (const std::runtime_error& e) {
                    throw std::runtime_error(edit.path.string() + ": " + e.what());
                }
                break;
        }
    }
    if (artifacts) validate_artifacts(*artifacts);
    for (const auto& [id, candidate] : candidates) {
        const auto old = state.views.find(id);
        if (old == state.views.end()) {
            route(DevRefreshPath::PathA_LogicHotSwap, candidate.input.target);
            continue;
        }
        const auto& previous = old->second.input;
        if (!layout_matches(previous.unit, candidate.input.unit)) {
            route(DevRefreshPath::PathB_StateMigration, previous.target);
            route(DevRefreshPath::PathB_StateMigration, candidate.input.target);
        } else if (previous.target != candidate.input.target ||
                   !compiled_imports_match(previous.unit, candidate.input.unit)) {
            route(DevRefreshPath::PathA_LogicHotSwap, previous.target);
            route(DevRefreshPath::PathA_LogicHotSwap, candidate.input.target);
        }
    }
    result.affected_targets.assign(affected.begin(), affected.end());
    if (result.path) {
        state.compiled_path = result.path;
        state.planned_artifacts = std::move(artifacts);
        state.compiled_start = start;
        return result;
    }

    auto changed = build_views(candidates, state.views, state.options);
    result.stats.views_rebuilt = changed.size();
    result.stats.view_cache_hits = state.views.size() - changed.size();
    if (changed.empty()) {
        if (artifacts) state.artifacts.swap(*artifacts);
        state.watcher.accept();
        return result;
    }

    auto patch = std::make_shared<DevHotPatch>();
    patch->generation = state.generation + 1;
    patch->dirty_views.reserve(changed.size());
    for (const auto& [id, entry] : changed) patch->dirty_views.push_back({id, entry.output});
    auto event = preview_event(patch->generation, patch.get());
    {
        const std::lock_guard lock(state.publication);
        for (auto& [id, entry] : changed) state.views.find(id)->second = std::move(entry);
        if (artifacts) state.artifacts.swap(*artifacts);
        state.watcher.accept();
        state.generation = patch->generation;
        state.events[state.generation % preview_event_history] = std::move(event);
        patch->elapsed_ms = std::chrono::duration<double, std::milli>(Clock::now() - start).count();
        state.latest_patch = patch;
    }
    state.publication_changed.notify_all();

    if (state.options.isolation)
        state.options.isolation->on_generation_published(patch->generation, FastRefreshPath::Path0,
                                                         telemetry_ms(patch->elapsed_ms));
    result.path = DevRefreshPath::Path0;
    result.patch = std::move(patch);
    return result;
}

void DevPatchEngine::watch(std::stop_token stop, const DevWatchOptions& options) {
    if (!impl_->initialized) throw std::logic_error("dev patch engine needs an initial generation");
    if (options.poll_interval.count() <= 0) throw std::invalid_argument("poll interval must be positive");

    std::mutex wait_mutex;
    std::condition_variable_any wait;
    while (!stop.stop_requested()) {
        const auto next = Clock::now() + options.poll_interval;
        std::optional<DevRefreshResult> result;
        try {
            result = refresh();
        } catch (const std::runtime_error& error) {
            if (!options.on_error) throw;
            options.on_error(error.what());
        }
        if (result && result->path && options.on_refresh) options.on_refresh(*result);

        std::unique_lock lock(wait_mutex);
        wait.wait_until(lock, stop, next, [] { return false; });
    }
}

void DevPatchEngine::complete_compiled_refresh(std::span<const DevViewInput> host_views) {
    auto& state = *impl_;
    if (!state.compiled_path) throw std::logic_error("no pending compiled refresh");
    const auto path = *state.compiled_path;
    Candidates candidates;
    for (const auto& input : host_views) add_candidate(candidates, input, input.unit.module);
    auto views = build_views(candidates, {}, state.options);
    const auto generation = state.generation + 1;
    auto event = preview_event(generation, nullptr);
    {
        const std::lock_guard lock(state.publication);
        state.views.swap(views);
        if (state.planned_artifacts) state.artifacts.swap(*state.planned_artifacts);
        state.watcher.accept();
        state.latest_patch.reset();
        state.generation = generation;
        state.events[generation % preview_event_history] = std::move(event);
        state.compiled_path.reset();
        state.planned_artifacts.reset();
    }
    state.publication_changed.notify_all();
    if (state.options.isolation) {
        const auto elapsed = std::chrono::duration<double, std::milli>(Clock::now() - state.compiled_start).count();
        state.options.isolation->on_generation_published(generation,
            path == DevRefreshPath::PathA_LogicHotSwap ? FastRefreshPath::PathA : FastRefreshPath::PathB,
            telemetry_ms(elapsed));
    }
}

std::shared_ptr<const DevCachedView> DevPatchEngine::cached_view(uint64_t view_id) const {
    const auto& state = *impl_;
    const std::lock_guard lock(state.publication);
    const auto view = state.views.find(view_id);
    return view == state.views.end() ? nullptr : view->second.output;
}

uint64_t DevPatchEngine::generation() const {
    const auto& state = *impl_;
    const std::lock_guard lock(state.publication);
    return state.generation;
}

namespace {

#ifdef _WIN32
using SocketHandle = SOCKET;
using SocketLength = int;
constexpr SocketHandle invalid_socket = INVALID_SOCKET;

class SocketRuntime {
public:
    SocketRuntime() {
        WSADATA data{};
        const int error = WSAStartup(MAKEWORD(2, 2), &data);
        if (error) throw std::system_error(error, std::system_category(), "WSAStartup");
    }
    ~SocketRuntime() { WSACleanup(); }
};

int socket_error() { return WSAGetLastError(); }
bool retryable_socket_error(int error) { return error == WSAEWOULDBLOCK || error == WSAEINTR; }
void close_socket(SocketHandle handle) { closesocket(handle); }
bool set_nonblocking(SocketHandle handle) {
    unsigned long enabled = 1;
    return ioctlsocket(handle, FIONBIO, &enabled) == 0;
}
#else
using SocketHandle = int;
using SocketLength = socklen_t;
constexpr SocketHandle invalid_socket = -1;

int socket_error() { return errno; }
bool retryable_socket_error(int error) {
    return error == EAGAIN || error == EWOULDBLOCK || error == EINTR;
}
void close_socket(SocketHandle handle) { close(handle); }
bool set_nonblocking(SocketHandle handle) {
    const int flags = fcntl(handle, F_GETFL);
    if (flags == -1 || fcntl(handle, F_SETFL, flags | O_NONBLOCK) == -1) return false;
#ifdef SO_NOSIGPIPE
    const int enabled = 1;
    if (setsockopt(handle, SOL_SOCKET, SO_NOSIGPIPE, &enabled, sizeof(enabled)) == -1) return false;
#endif
    return fcntl(handle, F_SETFD, FD_CLOEXEC) != -1;
}
#endif

[[noreturn]] void throw_socket_error(const char* operation) {
    throw std::system_error(socket_error(), std::system_category(), operation);
}

class Socket {
public:
    explicit Socket(SocketHandle handle = invalid_socket) : handle_(handle) {}
    Socket(Socket&& other) noexcept : handle_(std::exchange(other.handle_, invalid_socket)) {}
    Socket& operator=(Socket&& other) noexcept {
        reset();
        handle_ = std::exchange(other.handle_, invalid_socket);
        return *this;
    }
    ~Socket() { reset(); }

    void reset() noexcept {
        if (handle_ != invalid_socket) close_socket(std::exchange(handle_, invalid_socket));
    }

    [[nodiscard]] SocketHandle get() const noexcept { return handle_; }
    [[nodiscard]] explicit operator bool() const noexcept { return handle_ != invalid_socket; }

private:
    SocketHandle handle_;
};

bool wait_socket(SocketHandle handle, short event) {
#ifdef _WIN32
    WSAPOLLFD descriptor{handle, event, 0};
    const int ready = WSAPoll(&descriptor, 1, 50);
#else
    pollfd descriptor{handle, event, 0};
    const int ready = poll(&descriptor, 1, 50);
#endif
    if (ready < 0 && !retryable_socket_error(socket_error())) throw_socket_error("poll preview socket");
    return ready > 0;
}

bool send_all(SocketHandle client, std::string_view bytes, const std::atomic<bool>& stopping) {
    const auto deadline = Clock::now() + std::chrono::seconds(5);
#ifdef MSG_NOSIGNAL
    constexpr int flags = MSG_NOSIGNAL;
#else
    constexpr int flags = 0;
#endif
    while (!bytes.empty() && !stopping && Clock::now() < deadline) {
        const int size = static_cast<int>(std::min<size_t>(bytes.size(), 64 * 1024));
        const auto sent = send(client, bytes.data(), size, flags);
        if (sent > 0) {
            bytes.remove_prefix(static_cast<size_t>(sent));
            continue;
        }
        if (sent == 0 || !retryable_socket_error(socket_error())) return false;
        (void)wait_socket(client, POLLOUT);
    }
    return bytes.empty();
}

std::string read_request(SocketHandle client, const std::atomic<bool>& stopping) {
    const auto deadline = Clock::now() + std::chrono::seconds(5);
    constexpr size_t header_limit = 8192;
    std::string request;
    char buffer[1024];
    while (!stopping && Clock::now() < deadline && request.size() < header_limit) {
        if (!wait_socket(client, POLLIN)) continue;
        const auto received = recv(client, buffer, sizeof(buffer), 0);
        if (received < 0 && retryable_socket_error(socket_error())) continue;
        if (received <= 0) break;
        request.append(buffer, static_cast<size_t>(received));
        const auto end = request.find("\r\n\r\n");
        if (end != std::string::npos && end + 4 <= header_limit) {
            request.resize(end + 4);
            return request;
        }
    }
    return {};
}

std::string_view take_line(std::string_view& text) {
    const auto end = text.find("\r\n");
    const auto line = text.substr(0, end);
    text.remove_prefix(end == text.npos ? text.size() : end + 2);
    return line;
}

bool header_is(std::string_view header, std::string_view lowercase) {
    return std::ranges::equal(header, lowercase, [](char c, char expected) {
        return (c >= 'A' && c <= 'Z' ? c + ('a' - 'A') : c) == expected;
    });
}

std::optional<uint64_t> parse_decimal(std::string_view text) {
    if (text.empty()) return std::nullopt;
    uint64_t value = 0;
    const auto* end = text.data() + text.size();
    const auto parsed = std::from_chars(text.data(), end, value);
    if (parsed.ec != std::errc{} || parsed.ptr != end) return std::nullopt;
    return value;
}

struct Request {
    std::string_view path;
    std::string_view query;
    std::optional<uint64_t> last_event;
};

std::optional<Request> parse_request(std::string_view text, uint16_t port) {
    auto line = take_line(text);
    if (!line.starts_with("GET ")) return std::nullopt;
    line.remove_prefix(4);
    const auto space = line.find(' ');
    if (space == line.npos) return std::nullopt;
    const auto version = line.substr(space + 1);
    if (version != "HTTP/1.1" && version != "HTTP/1.0") return std::nullopt;
    const auto target = line.substr(0, space);
    if (!target.starts_with('/')) return std::nullopt;
    const auto query = target.find('?');
    Request request{target.substr(0, query), query == target.npos ? std::string_view{} : target.substr(query + 1),
                    std::nullopt};
    bool has_host = false;
    while (!(line = take_line(text)).empty()) {
        const auto colon = line.find(':');
        if (colon == line.npos) return std::nullopt;
        const auto name = line.substr(0, colon);
        auto value = line.substr(colon + 1);
        const auto start = value.find_first_not_of(" \t");
        if (start != value.npos) value = value.substr(start, value.find_last_not_of(" \t") - start + 1);
        if (header_is(name, "host")) {
            if (has_host || (value != "127.0.0.1" && value != "localhost" &&
                value != "127.0.0.1:" + std::to_string(port) &&
                value != "localhost:" + std::to_string(port))) return std::nullopt;
            has_host = true;
        } else if (header_is(name, "last-event-id")) {
            if (request.last_event) return std::nullopt;
            request.last_event = parse_decimal(value);
            if (!request.last_event) return std::nullopt;
        }
    }
    if (version == "HTTP/1.1" && !has_host) return std::nullopt;
    return request;
}

void respond(SocketHandle client, std::string_view status, std::string_view type, std::string_view body,
             const std::atomic<bool>& stopping, std::optional<uint64_t> generation = std::nullopt) {
    std::string header = "HTTP/1.1 ";
    header += status;
    header += "\r\nConnection: close\r\nCache-Control: no-store\r\nX-Content-Type-Options: nosniff\r\nContent-Type: ";
    header += type;
    header += "\r\nContent-Length: " + std::to_string(body.size()) + "\r\n";
    if (generation) header += "X-Keel-Generation: " + std::to_string(*generation) + "\r\n";
    header += "\r\n";
    if (send_all(client, header, stopping)) (void)send_all(client, body, stopping);
}

using PreviewViews = std::map<uint64_t, std::shared_ptr<const DevCachedView>>;

void append_preview_html(std::string& page, const PreviewViews& views, uint64_t id,
                         std::set<uint64_t>& ancestors) {
    const auto view = views.find(id);
    if (view == views.end() || ancestors.size() >= kMaxViewDepth || !ancestors.insert(id).second) return;
    std::string_view html = view->second->ssr_html;
    for (auto marker = html.find(child_marker); marker != html.npos; marker = html.find(child_marker)) {
        const auto end = html.find("-->", marker + child_marker.size());
        if (end == html.npos) break;
        const auto start = marker + child_marker.size();
        const auto child_id = parse_decimal(html.substr(start, end - start));
        if (!child_id) break;
        page += html.substr(0, marker);
        append_preview_html(page, views, *child_id, ancestors);
        html.remove_prefix(end + 3);
    }
    page += html;
    ancestors.erase(id);
}

constexpr std::string_view browser_hook = R"JS(
<script type="module">
import { dispose, resumeKeelRoot } from '/keel-ui-resume.mjs';
const root = document.getElementById('keel-dev-root');
const css = document.getElementById('keel-dev-css');
let resumed = resumeKeelRoot(root);
const events = new EventSource('/events?generation=' + root.dataset.generation);
let pending;
let refreshing = false;

function sameKind(a, b) {
    return a.nodeType === b.nodeType && a.localName === b.localName &&
        a.getAttribute?.('data-keel-node') === b.getAttribute?.('data-keel-node');
}

function sync(current, incoming) {
    if (current.isEqualNode(incoming)) return;
    if (current.nodeType !== Node.ELEMENT_NODE) {
        current.nodeValue = incoming.nodeValue;
        return;
    }
    for (const {name} of Array.from(current.attributes)) {
        if (!incoming.hasAttribute(name)) current.removeAttribute(name);
    }
    for (const {name, value} of incoming.attributes) {
        if (current.getAttribute(name) !== value) current.setAttribute(name, value);
    }

    let child = current.firstChild;
    for (const next of incoming.childNodes) {
        if (child && sameKind(child, next)) {
            sync(child, next);
            child = child.nextSibling;
        } else {
            let match = child?.nextSibling;
            while (match && !match.isEqualNode(next) &&
                !(next.hasAttribute?.('data-keel-node') && sameKind(match, next))) match = match.nextSibling;
            current.insertBefore(match ?? next.cloneNode(true), child);
            if (match) sync(match, next);
        }
    }
    while (child) {
        const after = child.nextSibling;
        child.remove();
        child = after;
    }
}

async function refresh(event) {
    pending = JSON.parse(event.data);
    if (refreshing) return;
    refreshing = true;
    try {
        while (pending) {
            const detail = pending;
            pending = undefined;
            const response = await fetch('/');
            if (!response.ok) throw new Error('preview HTTP ' + response.status);
            const page = new DOMParser().parseFromString(await response.text(), 'text/html');
            const updated = page.getElementById(root.id);
            if (updated.dataset.generation !== root.dataset.generation) {
                const focused = document.activeElement;
                const selection = focused?.selectionStart != null
                    ? [focused.selectionStart, focused.selectionEnd, focused.selectionDirection] : null;
                css.textContent = page.getElementById(css.id).textContent;
                sync(root, updated);
                if (root.contains(focused)) {
                    if (document.activeElement !== focused) focused.focus({preventScroll: true});
                    if (selection && focused.selectionStart != null) focused.setSelectionRange(...selection);
                }
                dispose(resumed);
                resumed = resumeKeelRoot(root);
            }
            root.dispatchEvent(new CustomEvent('keel:hot-patch', {detail}));
        }
    } catch (error) {
        console.error(error);
    } finally {
        refreshing = false;
    }
}
events.addEventListener('fast_refresh_path0', refresh);
events.addEventListener('preview_reset', refresh);
</script>
)JS";

} // namespace

struct DevPreviewServer::Impl {
    Impl(std::shared_ptr<DevPatchEngine::Impl> engine, DevPreviewOptions options)
        : engine(std::move(engine)), options(std::move(options)) {}

    struct Client {
        std::atomic<bool> done = false;
        std::jthread thread;
    };

#ifdef _WIN32
    SocketRuntime socket_runtime;
#endif
    std::shared_ptr<DevPatchEngine::Impl> engine;
    DevPreviewOptions options;
    std::string resume_module;
    Socket listener;
    std::atomic<bool> stopping = false;
    std::jthread acceptor;
    std::vector<std::unique_ptr<Client>> clients;
    uint16_t port = 0;

    void serve_events(SocketHandle socket, std::optional<uint64_t> since) {
        auto& state = *engine;
        std::unique_lock lock(state.publication);
        auto seen = since.value_or(state.generation);
        lock.unlock();
        if (!send_all(socket, "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                              "Cache-Control: no-store\r\nConnection: close\r\n\r\n: connected\n\n",
                      stopping)) return;
        lock.lock();

        while (!stopping) {
            const auto updated = state.publication_changed.wait_for(lock, std::chrono::seconds(15), [&] {
                return stopping || seen != state.generation;
            });
            if (stopping) return;
            std::shared_ptr<const std::string> event;
            if (updated) {
                if (seen > state.generation || state.generation - seen > preview_event_history) {
                    seen = state.generation;
                    event = preview_event(seen, nullptr);
                } else {
                    event = state.events[++seen % preview_event_history];
                    if (!event) {
                        seen = state.generation;
                        event = preview_event(seen, nullptr);
                    }
                }
            }
            lock.unlock();
            if (!send_all(socket, event ? std::string_view(*event) : ": heartbeat\n\n", stopping)) return;
            lock.lock();
        }
    }

    void serve(SocketHandle socket) {
        const auto bytes = read_request(socket, stopping);
        if (bytes.empty()) return;
        const auto request = parse_request(bytes, port);
        constexpr auto plain = "text/plain; charset=utf-8";
        if (!request) {
            respond(socket, "400 Bad Request", plain, "Invalid preview request\n", stopping);
            return;
        }
        const auto& [path, query, last_event] = *request;
        if (path == "/events") {
            auto since = last_event;
            if (!query.empty()) {
                const auto generation = query.starts_with("generation=") ? parse_decimal(query.substr(11)) : std::nullopt;
                if (!generation) {
                    respond(socket, "400 Bad Request", plain, "Invalid preview generation\n", stopping);
                    return;
                }
                if (!since) since = generation;
            }
            serve_events(socket, since);
            return;
        }
        if (path == "/keel-ui-resume.mjs" && query.empty()) {
            respond(socket, "200 OK", "text/javascript; charset=utf-8", resume_module, stopping);
            return;
        }
        if (path == "/patch.kview") {
            std::optional<uint64_t> id;
            if (!query.empty()) {
                if (query.starts_with("view_id=")) id = parse_decimal(query.substr(8));
                if (!id) {
                    respond(socket, "400 Bad Request", plain, "Invalid view ID\n", stopping);
                    return;
                }
            }
            uint64_t generation;
            std::shared_ptr<const DevCachedView> output;
            {
                const std::lock_guard lock(engine->publication);
                generation = engine->generation;
                if (!id && engine->latest_patch) id = engine->latest_patch->dirty_views.front().view_id;
                if (!id) id = options.root_view_id;
                if (!id && !engine->views.empty()) id = engine->views.begin()->first;
                if (id) {
                    const auto view = engine->views.find(*id);
                    if (view != engine->views.end()) output = view->second.output;
                }
            }
            if (!output) {
                respond(socket, "404 Not Found", plain, "View unavailable\n", stopping);
                return;
            }
            const auto& wire = output->kview_bytes;
            respond(socket, "200 OK", "application/octet-stream",
                    {reinterpret_cast<const char*>(wire.data()), wire.size()}, stopping, generation);
            return;
        }
        if ((path == "/" || path == "/app.css") && query.empty()) {
            PreviewViews views;
            uint64_t generation;
            {
                const std::lock_guard lock(engine->publication);
                generation = engine->generation;
                for (const auto& [id, entry] : engine->views) views.emplace(id, entry.output);
            }
            std::string css;
            for (const auto& [id, output] : views) css += output->atomic_css;
            if (path == "/app.css") {
                respond(socket, "200 OK", "text/css; charset=utf-8", css, stopping, generation);
                return;
            }

            std::string page = "<!doctype html><html><head><meta charset=\"utf-8\">"
                               "<title>Keel Preview</title><style id=\"keel-dev-css\">";
            page += css;
            page += "</style></head><body><div id=\"keel-dev-root\" data-generation=\"";
            page += std::to_string(generation) + "\">";
            std::set<uint64_t> ancestors;
            if (!views.empty())
                append_preview_html(page, views, options.root_view_id.value_or(views.begin()->first), ancestors);
            page += "</div>";
            page += browser_hook;
            page += "</body></html>";
            respond(socket, "200 OK", "text/html; charset=utf-8", page, stopping, generation);
            return;
        }
        respond(socket, "404 Not Found", plain, "Preview route not found\n", stopping);
    }

    void accept_connections() {
        constexpr size_t client_limit = 32;
        while (!stopping) {
            std::erase_if(clients, [](const auto& client) { return client->done.load(); });
            if (!wait_socket(listener.get(), POLLIN) || stopping) continue;
            Socket socket(accept(listener.get(), nullptr, nullptr));
            if (!socket || clients.size() == client_limit || !set_nonblocking(socket.get())) continue;
            auto client = std::make_unique<Client>();
            auto* status = client.get();
            clients.push_back(std::move(client));
            try {
                status->thread = std::jthread([this, status, socket = std::move(socket)] {
                    try {
                        serve(socket.get());
                    } catch (const std::exception&) {
                        // A failed client request ends only its connection.
                    }
                    status->done = true;
                });
            } catch (const std::system_error&) {
                clients.pop_back();
            }
        }
    }
};

DevPreviewServer::DevPreviewServer(DevPatchEngine& engine, DevPreviewOptions options)
    : impl_(std::make_unique<Impl>(engine.impl_, std::move(options))) {}

DevPreviewServer::~DevPreviewServer() { stop(); }

uint16_t DevPreviewServer::start(uint16_t port) {
    auto& server = *impl_;
    if (server.listener) throw std::logic_error("dev preview is already running");
    server.resume_module = read_file(server.options.resume_module, fs::file_size(server.options.resume_module));
    Socket listener(socket(AF_INET, SOCK_STREAM, IPPROTO_TCP));
    if (!listener || !set_nonblocking(listener.get())) throw_socket_error("open preview socket");
    sockaddr_in addr{};
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    addr.sin_port = htons(port);
    if (bind(listener.get(), reinterpret_cast<const sockaddr*>(&addr), sizeof(addr)) != 0 ||
        listen(listener.get(), SOMAXCONN) != 0) throw_socket_error("listen on 127.0.0.1");
    SocketLength length = sizeof(addr);
    if (getsockname(listener.get(), reinterpret_cast<sockaddr*>(&addr), &length) != 0)
        throw_socket_error("query preview listen port");

    server.port = ntohs(addr.sin_port);
    server.stopping = false;
    server.listener = std::move(listener);
    try {
        server.acceptor = std::jthread([&server] {
            try {
                server.accept_connections();
            } catch (const std::exception&) {
                const std::lock_guard lock(server.engine->publication);
                server.stopping = true;
                server.engine->publication_changed.notify_all();
            }
        });
    } catch (...) {
        stop();
        throw;
    }
    return server.port;
}

void DevPreviewServer::stop() noexcept {
    auto& server = *impl_;
    {
        const std::lock_guard lock(server.engine->publication);
        server.stopping = true;
    }
    server.engine->publication_changed.notify_all();
    if (server.acceptor.joinable()) server.acceptor.join();
    server.clients.clear();
    server.listener.reset();
    server.port = 0;
}

uint16_t DevPreviewServer::port() const noexcept { return impl_->port; }

} // namespace keel::dev
