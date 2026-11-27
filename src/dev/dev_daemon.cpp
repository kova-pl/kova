#include "keel/dev/dev_daemon.hpp"
#include "keel/common/sha256.hpp"

#include <algorithm>
#include <cctype>
#include <charconv>
#include <chrono>
#include <fstream>
#include <limits>
#include <map>
#include <mutex>
#include <set>
#include <stdexcept>
#include <string_view>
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

SourceShape source_shape(std::string_view source) {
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
        bool pure = false;
        bool ordinary = true;
        while (at(i) == "@" || at(i) == "pub" || at(i) == "comptime") {
            if (at(i++) != "@") continue;
            const auto annotation = at(i);
            if (annotation.empty() || !word_byte(annotation.front())) break;
            ++i;
            view |= annotation == "view";
            pure |= annotation == "pure";
            ordinary &= annotation == "view" || annotation == "pure" || annotation == "no_alloc";
            if (at(i) == "(") i = next(i);
            while (at(i) == ";") ++i;
        }
        const auto keyword = at(i);
        const auto name = at(i + 1);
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

        if (has_body && keyword == "fn" && ordinary && (view || (pure && style))) {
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

void classify_source(WorkspaceEdit& edit, std::string_view previous) {
    edit.kind = WorkspaceEditKind::Logic;
    try {
        const auto before = source_shape(previous);
        const auto after = source_shape(edit.contents ? std::string_view(*edit.contents) : std::string_view{});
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
                                      std::string_view(*previous->second.contents) : std::string_view{});
        }
        state.edits.push_back(std::move(edit));
    }
    for (const auto& [path, file] : state.accepted) {
        if (state.observed.contains(path)) continue;
        WorkspaceEdit edit{path, *file.target, WorkspaceEditKind::ViewHir, std::nullopt, {}};
        if (!is_hir(path)) classify_source(edit, *file.contents);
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
using ArtifactIds = std::map<fs::path, uint64_t>;

constexpr std::string_view child_marker = "<!--keel-dev-child:";

SsrRenderResult mark_child(void*, const ChildViewImport& child, const SsrRowScope*,
                           SsrBuffer& out) noexcept {
    char digits[20];
    const auto end = std::to_chars(std::begin(digits), std::end(digits), child.child_view_id).ptr;
    return out.write(child_marker) && out.write({digits, static_cast<size_t>(end - digits)}) &&
           out.write("-->") ? SsrRenderResult::Ok : SsrRenderResult::OutputRejected;
}

std::shared_ptr<const DevCachedView> compile_view(const ViewHirUnit& unit, std::string digest,
                                                  const DevPatchOptions& options) {
    auto context = options.ssr_context ? options.ssr_context(unit) : DevSsrContext{};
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
        if (!edit.contents) {
            artifacts.erase(edit.path);
            return;
        }
        auto unit = parse_view_hir_json(*edit.contents);
        artifacts.insert_or_assign(edit.path, unit.view_id);
        add_candidate(candidates, {std::move(unit), edit.target}, edit.path.string());
    } catch (const std::runtime_error& e) {
        throw std::runtime_error(edit.path.string() + ": " + e.what());
    }
}

void validate_artifacts(const ArtifactIds& artifacts) {
    std::map<uint64_t, fs::path> paths;
    for (const auto& [path, id] : artifacts) {
        auto [previous, inserted] = paths.try_emplace(id, path);
        if (!inserted)
            throw std::runtime_error("duplicate ViewHIR unit " + std::to_string(id) + " in " +
                                     previous->second.string() + " and " + path.string());
    }
}

ViewCache build_views(Candidates& candidates, const ViewCache& existing, const DevPatchOptions& options) {
    ViewCache built;
    for (auto& [id, candidate] : candidates) {
        const auto cached = existing.find(id);
        const bool hit = cached != existing.end() && cached->second.output->unit_digest == candidate.digest;
        if (hit) continue;
        try {
            auto output = compile_view(candidate.input.unit, std::move(candidate.digest), options);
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
                const auto observed = artifacts->find(edit.path);
                if (old != state.artifacts.end() &&
                    (observed == artifacts->end() || observed->second != old->second))
                    route(DevRefreshPath::PathA_LogicHotSwap, edit.target);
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
    patch->dirty_views.reserve(changed.size());
    for (const auto& [id, entry] : changed) patch->dirty_views.push_back({id, entry.output});
    {
        const std::lock_guard lock(state.publication);
        for (auto& [id, entry] : changed) state.views.find(id)->second = std::move(entry);
        if (artifacts) state.artifacts.swap(*artifacts);
        state.watcher.accept();
        patch->generation = ++state.generation;
        patch->elapsed_ms = std::chrono::duration<double, std::milli>(Clock::now() - start).count();
        state.latest_patch = patch;
    }

    if (state.options.isolation)
        state.options.isolation->on_generation_published(patch->generation, FastRefreshPath::Path0,
                                                         telemetry_ms(patch->elapsed_ms));
    result.path = DevRefreshPath::Path0;
    result.patch = std::move(patch);
    return result;
}

void DevPatchEngine::complete_compiled_refresh(std::span<const DevViewInput> host_views) {
    auto& state = *impl_;
    if (!state.compiled_path) throw std::logic_error("no pending compiled refresh");
    const auto path = *state.compiled_path;
    Candidates candidates;
    for (const auto& input : host_views) add_candidate(candidates, input, input.unit.module);
    auto views = build_views(candidates, {}, state.options);
    uint64_t generation;
    {
        const std::lock_guard lock(state.publication);
        state.views.swap(views);
        if (state.planned_artifacts) state.artifacts.swap(*state.planned_artifacts);
        state.watcher.accept();
        state.latest_patch.reset();
        generation = ++state.generation;
        state.compiled_path.reset();
        state.planned_artifacts.reset();
    }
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

} // namespace keel::dev
