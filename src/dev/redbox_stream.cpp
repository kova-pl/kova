#include "keel/dev/redbox_stream.hpp"

#include <algorithm>
#include <cerrno>
#include <mutex>
#include <stdexcept>

#if defined(_WIN32)
#include <io.h>
#else
#include <pthread.h>
#include <signal.h>
#include <unistd.h>
#endif

namespace keel::dev {
namespace {

bool is_continuation(unsigned char byte) noexcept {
    return (byte & 0xc0) == 0x80;
}

size_t utf8_sequence_length(std::string_view text, size_t offset) noexcept {
    const auto first = static_cast<unsigned char>(text[offset]);
    if (first < 0x80) return 1;

    size_t length = 0;
    if (first >= 0xc2 && first <= 0xdf) {
        length = 2;
    } else if (first >= 0xe0 && first <= 0xef) {
        length = 3;
    } else if (first >= 0xf0 && first <= 0xf4) {
        length = 4;
    } else {
        return 0;
    }
    if (length > text.size() - offset) return 0;

    const auto second = static_cast<unsigned char>(text[offset + 1]);
    if (!is_continuation(second)) return 0;
    if ((first == 0xe0 && second < 0xa0) || (first == 0xed && second >= 0xa0) ||
        (first == 0xf0 && second < 0x90) || (first == 0xf4 && second >= 0x90))
        return 0;
    for (size_t i = 2; i < length; ++i) {
        if (!is_continuation(static_cast<unsigned char>(text[offset + i]))) return 0;
    }
    return length;
}

void append_escaped_utf8(std::string& out, std::string_view text) {
    constexpr std::string_view replacement = "\xef\xbf\xbd";
    for (size_t i = 0; i < text.size();) {
        const auto byte = static_cast<unsigned char>(text[i]);
        if (byte < 0x80) {
            switch (byte) {
                case '"': out += "\\\""; break;
                case '\\': out += "\\\\"; break;
                case '\b': out += "\\b"; break;
                case '\f': out += "\\f"; break;
                case '\n': out += "\\n"; break;
                case '\r': out += "\\r"; break;
                case '\t': out += "\\t"; break;
                default:
                    if (byte < 0x20) {
                        constexpr char hex[] = "0123456789abcdef";
                        out += "\\u00";
                        out += hex[byte >> 4];
                        out += hex[byte & 0x0f];
                    } else {
                        out += static_cast<char>(byte);
                    }
            }
            ++i;
            continue;
        }

        const auto length = utf8_sequence_length(text, i);
        if (length == 0) {
            out += replacement;
            ++i;
            continue;
        }
        out.append(text.substr(i, length));
        i += length;
    }
}

bool write_all(int fd, std::string_view bytes) noexcept {
#if !defined(_WIN32)
    sigset_t sigpipe;
    sigemptyset(&sigpipe);
    sigaddset(&sigpipe, SIGPIPE);
    struct RestoreSignalMask {
        sigset_t previous;

        ~RestoreSignalMask() {
            const int saved_errno = errno;
            pthread_sigmask(SIG_SETMASK, &previous, nullptr);
            errno = saved_errno;
        }
    };
    sigset_t previous;
    if (const int error = pthread_sigmask(SIG_BLOCK, &sigpipe, &previous)) {
        errno = error;
        return false;
    }
    const RestoreSignalMask restore{previous};
    sigset_t pending;
    if (sigpending(&pending) != 0) return false;
    const bool sigpipe_was_pending = sigismember(&pending, SIGPIPE) == 1;
#endif

    size_t offset = 0;
    while (offset < bytes.size()) {
#if defined(_WIN32)
        const auto remaining = std::min<size_t>(bytes.size() - offset, 0x7fffffff);
        const int written = ::_write(fd, bytes.data() + offset, static_cast<unsigned>(remaining));
#else
        ssize_t written = 0;
        do {
            written = ::write(fd, bytes.data() + offset, bytes.size() - offset);
        } while (written < 0 && errno == EINTR);
        if (written < 0 && errno == EPIPE && !sigpipe_was_pending) {
#if defined(__APPLE__)
            // Darwin only provides sigwait. Check first in case SIGPIPE is ignored.
            if (sigpending(&pending) == 0 && sigismember(&pending, SIGPIPE) == 1) {
                int signal = 0;
                (void)sigwait(&sigpipe, &signal);
            }
#else
            const timespec timeout{};
            while (sigtimedwait(&sigpipe, nullptr, &timeout) < 0 && errno == EINTR) {}
#endif
            errno = EPIPE;
        }
#endif
        if (written <= 0) return false;
        offset += static_cast<size_t>(written);
    }
    return true;
}

} // namespace

std::string_view to_string(TrapKind kind) noexcept {
    switch (kind) {
        case TrapKind::BoundsCheck: return "BoundsCheck";
        case TrapKind::DivZero: return "DivZero";
        case TrapKind::IntOverflow: return "IntOverflow";
        case TrapKind::Panic: return "Panic";
        case TrapKind::ViewBudget: return "ViewBudget";
        case TrapKind::Runtime: return "Runtime";
    }
    return "Runtime";
}

std::string_view to_string(SourceOrigin origin) noexcept {
    switch (origin) {
        case SourceOrigin::KviewSmap: return "kview_smap";
        case SourceOrigin::NativeDwarf: return "native_dwarf";
        case SourceOrigin::Unresolved: return "unresolved";
    }
    return "unresolved";
}

std::string_view trap_code(TrapKind kind) noexcept {
    switch (kind) {
        case TrapKind::BoundsCheck: return "keel.trap.bounds_check";
        case TrapKind::DivZero: return "keel.trap.div_zero";
        case TrapKind::IntOverflow: return "keel.trap.int_overflow";
        case TrapKind::Panic: return "keel.trap.panic";
        case TrapKind::ViewBudget: return "keel.trap.view_budget";
        case TrapKind::Runtime: return "keel.trap.runtime";
    }
    return "keel.trap.runtime";
}

std::string_view to_string(FastRefreshPath path) noexcept {
    switch (path) {
        case FastRefreshPath::Path0: return "path0";
        case FastRefreshPath::PathA: return "path_a";
        case FastRefreshPath::PathB: return "path_b";
    }
    return "path0";
}

const KviewSourceMapEntry* KviewSourceMap::find(uint32_t pc) const noexcept {
    const auto it = std::lower_bound(entries_.begin(), entries_.end(), pc,
        [](const KviewSourceMapEntry& entry, uint32_t value) { return entry.pc < value; });
    if (it == entries_.end() || it->pc != pc) return nullptr;
    return &*it;
}

std::optional<KviewSourceMap> decode_kview_source_map(std::span<const uint8_t> kview_bytes) {
    using namespace view_backend;

    const auto module = KviewModuleView::read(kview_bytes);
    const auto smap = module.section(SectionTag::SMAP);
    if (!smap) return std::nullopt;
    if (uint64_t{smap->count} * kKviewSourceMapEntrySize != smap->length)
        throw std::runtime_error("invalid KVW1 source map record count or length");

    const auto strp = module.section(SectionTag::STRP);
    if (!strp) throw std::runtime_error("missing KVW1 string pool");
    if (strp->count > strp->length / sizeof(uint32_t))
        throw std::runtime_error("invalid KVW1 string pool record count");
    KviewCursor string_cursor(strp->bytes);
    std::vector<std::string> strings;
    strings.reserve(strp->count);
    for (uint32_t i = 0; i < strp->count; ++i)
        strings.emplace_back(string_cursor.read_string());
    if (string_cursor.remaining() != 0)
        throw std::runtime_error("trailing bytes in KVW1 string pool");

    KviewSourceMap result;
    result.entries_.reserve(smap->count);
    KviewCursor cursor(smap->bytes);
    for (uint32_t i = 0; i < smap->count; ++i) {
        const auto pc = cursor.read<uint32_t>();
        const auto file_index = cursor.read<uint32_t>();
        const auto line = cursor.read<uint32_t>();
        const auto col = cursor.read<uint32_t>();
        if (file_index >= strings.size())
            throw std::runtime_error("KVW1 source map file index out of bounds");
        if (!result.entries_.empty() && pc <= result.entries_.back().pc)
            throw std::runtime_error("unordered KVW1 source map");
        result.entries_.push_back({pc, {strings[file_index], line, col}});
    }
    return result;
}

ResolvedTrapSource resolve_view_trap(const TrapRecord& trap, const KviewSourceMap* source_map) {
    if (trap.kview_pc && source_map) {
        if (const auto* entry = source_map->find(*trap.kview_pc))
            return {entry->location, SourceOrigin::KviewSmap, trap.kview_pc};
    }
    if (!trap.native_location.file.empty())
        return {trap.native_location, SourceOrigin::NativeDwarf, trap.kview_pc};
    return {{}, SourceOrigin::Unresolved, trap.kview_pc};
}

std::string json_escape(std::string_view text) {
    std::string result;
    result.reserve(text.size() + 8);
    append_escaped_utf8(result, text);
    return result;
}

std::string json_quote(std::string_view text) {
    std::string result;
    result.reserve(text.size() + 2);
    result.push_back('"');
    append_escaped_utf8(result, text);
    result.push_back('"');
    return result;
}

JsonValue JsonValue::null() {
    return {};
}

JsonValue JsonValue::boolean(bool value) {
    JsonValue result;
    result.kind_ = Kind::Boolean;
    result.boolean_ = value;
    return result;
}

JsonValue JsonValue::integer(uint64_t value) {
    JsonValue result;
    result.kind_ = Kind::Integer;
    result.integer_ = value;
    return result;
}

JsonValue JsonValue::string(std::string value) {
    JsonValue result;
    result.kind_ = Kind::String;
    result.string_ = std::move(value);
    return result;
}

JsonValue JsonValue::array(Array values) {
    JsonValue result;
    result.kind_ = Kind::Array;
    result.array_ = std::move(values);
    return result;
}

JsonValue JsonValue::object(Object members) {
    JsonValue result;
    result.kind_ = Kind::Object;
    result.object_ = std::move(members);
    return result;
}

const JsonValue::Object& JsonValue::members() const {
    if (kind_ != Kind::Object) throw std::logic_error("JSON value is not an object");
    return object_;
}

const JsonValue::Array& JsonValue::elements() const {
    if (kind_ != Kind::Array) throw std::logic_error("JSON value is not an array");
    return array_;
}

std::string JsonValue::serialize() const {
    switch (kind_) {
        case Kind::Null: return "null";
        case Kind::Boolean: return boolean_ ? "true" : "false";
        case Kind::Integer: return std::to_string(integer_);
        case Kind::String: return json_quote(string_);
        case Kind::Array: {
            std::string result = "[";
            for (size_t i = 0; i < array_.size(); ++i) {
                if (i != 0) result.push_back(',');
                result += array_[i].serialize();
            }
            result.push_back(']');
            return result;
        }
        case Kind::Object: {
            std::string result = "{";
            for (size_t i = 0; i < object_.size(); ++i) {
                if (i != 0) result.push_back(',');
                result += json_quote(object_[i].first);
                result.push_back(':');
                result += object_[i].second.serialize();
            }
            result.push_back('}');
            return result;
        }
    }
    return "null";
}

struct AgentStreamSink::Impl {
    explicit Impl(int descriptor) : fd(descriptor) {}
    explicit Impl(Callback line_callback) : callback(std::move(line_callback)) {}

    [[nodiscard]] bool enabled() const noexcept {
        return fd >= 0 || static_cast<bool>(callback);
    }

    std::mutex mutex;
    int fd = -1;
    Callback callback;
};

AgentStreamSink::AgentStreamSink(int fd) : impl_(std::make_shared<Impl>(fd)) {}

AgentStreamSink::AgentStreamSink(Callback callback)
    : impl_(std::make_shared<Impl>(std::move(callback))) {}

bool AgentStreamSink::enabled() const noexcept {
    return impl_ && impl_->enabled();
}

bool AgentStreamSink::emit(std::string_view event, const JsonValue& fields) {
    if (!enabled()) return false;
    if (fields.kind() != JsonValue::Kind::Object)
        throw std::invalid_argument("agent stream event fields must be a JSON object");

    std::string line;
    line.reserve(64 + event.size());
    line += "{\"event\":";
    line += json_quote(event);
    for (const auto& [name, value] : fields.members()) {
        line.push_back(',');
        line += json_quote(name);
        line.push_back(':');
        line += value.serialize();
    }
    line += "}\n";

    const std::lock_guard lock(impl_->mutex);
    if (impl_->callback) {
        impl_->callback(line);
        return true;
    }
    return write_all(impl_->fd, line);
}

bool AgentStreamSink::emit(std::string_view event) {
    return emit(event, JsonValue::object());
}

namespace {

JsonValue trigger_events_json(const std::vector<TriggerEvent>& events) {
    JsonValue::Array result;
    result.reserve(events.size());
    for (const auto& event : events) {
        result.push_back(JsonValue::object({
            {"name", JsonValue::string(event.name)},
            {"event_id", JsonValue::integer(event.event_id)},
            {"sequence", JsonValue::integer(event.sequence)},
        }));
    }
    return JsonValue::array(std::move(result));
}

JsonValue component_stack_json(const std::vector<std::string>& stack) {
    JsonValue::Array result;
    result.reserve(stack.size());
    for (const auto& component : stack) result.push_back(JsonValue::string(component));
    return JsonValue::array(std::move(result));
}

std::string redbox_title(TrapKind kind) {
    return "Keel Redbox: " + std::string(to_string(kind));
}

JsonValue trap_event_json(const RedboxDiagnostic& diagnostic, uint64_t failing_generation,
                          uint64_t last_good_generation) {
    return JsonValue::object({
        {"title", JsonValue::string(diagnostic.title)},
        {"trap_kind", JsonValue::string(std::string(to_string(diagnostic.trap_kind)))},
        {"code", JsonValue::string(diagnostic.code)},
        {"message", JsonValue::string(diagnostic.message)},
        {"file", JsonValue::string(diagnostic.source.file)},
        {"line", JsonValue::integer(diagnostic.source.line)},
        {"col", JsonValue::integer(diagnostic.source.col)},
        {"source", JsonValue::string(std::string(to_string(diagnostic.source_origin)))},
        {"kview_pc", diagnostic.kview_pc
             ? JsonValue::integer(*diagnostic.kview_pc)
             : JsonValue::null()},
        {"generation", JsonValue::integer(failing_generation)},
        {"last_good_generation", JsonValue::integer(last_good_generation)},
        {"rollback_generation", JsonValue::integer(diagnostic.rollback_generation)},
        {"component_stack", component_stack_json(diagnostic.component_stack)},
        {"trigger_events", trigger_events_json(diagnostic.trigger_events)},
    });
}

std::string_view fast_refresh_event_name(FastRefreshPath path) noexcept {
    switch (path) {
        case FastRefreshPath::Path0: return "fast_refresh_path0";
        case FastRefreshPath::PathA: return "fast_refresh_path_a";
        case FastRefreshPath::PathB: return "fast_refresh_path_b";
    }
    return "fast_refresh_path0";
}

} // namespace

DevIsolationController::DevIsolationController(uint64_t generation, AgentStreamSink& sink)
    : DevIsolationController(generation, generation, sink) {}

DevIsolationController::DevIsolationController(uint64_t active_generation,
                                               uint64_t last_good_generation,
                                               AgentStreamSink& sink)
    : sink_(&sink),
      active_generation_(active_generation),
      last_good_generation_(last_good_generation) {}

void DevIsolationController::on_isolated_trap(const TrapRecord& trap,
                                              const KviewSourceMap* source_map) {
    const auto failing_generation = active_generation_;
    on_isolated_trap(failing_generation, last_good_generation_, trap, source_map);
}

void DevIsolationController::on_isolated_trap(uint64_t failing_generation,
                                              uint64_t rollback_generation,
                                              const TrapRecord& trap,
                                              const KviewSourceMap* source_map) {
    active_generation_ = rollback_generation;
    last_good_generation_ = rollback_generation;
    state_ = DevHostState::RedboxIsolated;
    redbox_warning_.reset();
    active_redbox_.reset();

    const auto resolved = resolve_view_trap(trap, source_map);
    active_redbox_ = RedboxDiagnostic{
        .title = redbox_title(trap.trap_kind),
        .trap_kind = trap.trap_kind,
        .code = std::string(trap_code(trap.trap_kind)),
        .message = trap.message,
        .source = resolved.location,
        .source_origin = resolved.origin,
        .kview_pc = resolved.kview_pc,
        .component_stack = trap.component_stack,
        .trigger_events = trap.trigger_events,
        .rollback_generation = rollback_generation,
    };
    if (sink_)
        (void)sink_->emit("trap", trap_event_json(*active_redbox_, failing_generation,
                                                  rollback_generation));
}

void DevIsolationController::on_generation_published(uint64_t generation,
                                                     FastRefreshPath path,
                                                     uint32_t latency_ms) {
    const bool recovered_from_redbox = state_ == DevHostState::RedboxIsolated;
    const auto previous_good_generation = last_good_generation_;

    active_generation_ = generation;
    last_good_generation_ = generation;
    state_ = DevHostState::Active;
    active_redbox_.reset();
    redbox_warning_.reset();

    if (sink_) {
        (void)sink_->emit(fast_refresh_event_name(path), JsonValue::object({
            {"generation", JsonValue::integer(generation)},
            {"last_good_generation", JsonValue::integer(last_good_generation_)},
            {"path", JsonValue::string(std::string(to_string(path)))},
            {"latency_ms", JsonValue::integer(latency_ms)},
        }));
        if (recovered_from_redbox) {
            (void)sink_->emit("recovered", JsonValue::object({
                {"generation", JsonValue::integer(generation)},
                {"last_good_generation", JsonValue::integer(last_good_generation_)},
                {"previous_good_generation", JsonValue::integer(previous_good_generation)},
                {"path", JsonValue::string(std::string(to_string(path)))},
                {"latency_ms", JsonValue::integer(latency_ms)},
                {"recovered_from_redbox", JsonValue::boolean(true)},
            }));
        }
    }
}

void DevIsolationController::on_refresh_rejected(uint64_t attempted_generation,
                                                  FastRefreshPath path, std::string_view reason) {
    active_generation_ = last_good_generation_;
    std::string_view warning = "Path 0 refresh rejected";
    switch (path) {
        case FastRefreshPath::Path0: break;
        case FastRefreshPath::PathA: warning = "Path A refresh rejected"; break;
        case FastRefreshPath::PathB: warning = "Path B migration failed"; break;
    }
    redbox_warning_ = std::string(warning) + " for generation " +
                      std::to_string(attempted_generation) + ": " + std::string(reason);

    if (sink_) {
        const auto path_name = path == FastRefreshPath::Path0 ? "path_0" : to_string(path);
        (void)sink_->emit("rollback", JsonValue::object({
            {"attempted_generation", JsonValue::integer(attempted_generation)},
            {"generation", JsonValue::integer(active_generation_)},
            {"last_good_generation", JsonValue::integer(last_good_generation_)},
            {"rollback_generation", JsonValue::integer(last_good_generation_)},
            {"path", JsonValue::string(std::string(path_name))},
            {"reason", JsonValue::string(std::string(reason))},
            {"warning", JsonValue::string(*redbox_warning_)},
            {"severity", JsonValue::string("warning")},
        }));
    }
}

void DevIsolationController::on_migration_failed(uint64_t attempted_generation,
                                                 std::string_view reason) {
    on_refresh_rejected(attempted_generation, FastRefreshPath::PathB, reason);
}

} // namespace keel::dev
