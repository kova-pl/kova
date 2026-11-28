#include "keel/dev/redbox_stream.hpp"

#include "keel/obs/agent_stream.hpp"

#include <algorithm>
#include <stdexcept>
#include <utility>

namespace keel::dev {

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
