#include "keel/dev/fast_refresh.hpp"

#include <chrono>
#include <stdexcept>
#include <tuple>
#include <utility>

#ifdef _WIN32
#include <windows.h>
#else
#include <dlfcn.h>
#endif

namespace keel::dev {

FastRefreshPath classify_refresh_path(const ArtifactContract& old_contract,
                                      const ArtifactContract& new_contract) noexcept {
    if (old_contract.state_layout_fingerprint != new_contract.state_layout_fingerprint ||
        old_contract.callback_sig_digest != new_contract.callback_sig_digest ||
        old_contract.capture_contract_digest != new_contract.capture_contract_digest) {
        return FastRefreshPath::PathB;
    }
    return old_contract.code_cgu_digest == new_contract.code_cgu_digest
               ? FastRefreshPath::Path0 : FastRefreshPath::PathA;
}

struct GenerationLibraryPool::Image {
#ifdef _WIN32
    HMODULE handle = nullptr;
#else
    void* handle = nullptr;
#endif

    ~Image() {
        if (!handle) return;
#ifdef _WIN32
        FreeLibrary(handle);
#else
        dlclose(handle);
#endif
    }
};

GenerationLibraryPool::Lease GenerationLibraryPool::load(uint64_t generation,
                                                          const std::string& path) {
    if (path.empty() || path.find('\0') != std::string::npos)
        throw std::runtime_error("invalid generation library path");

    auto image = std::make_shared<Image>();
#ifdef _WIN32
    image->handle = LoadLibraryA(path.c_str());
    if (!image->handle) {
        const auto error = GetLastError();
        throw std::runtime_error("LoadLibraryA " + path + ": " + std::to_string(error));
    }
#else
    image->handle = dlopen(path.c_str(), RTLD_NOW | RTLD_LOCAL);
    if (!image->handle) throw std::runtime_error("dlopen " + path + ": " + dlerror());
#endif

    const std::lock_guard lock(mutex_);
    std::erase_if(images_, [](const auto& entry) { return entry.second.expired(); });
    if (!images_.emplace(generation, image).second)
        throw std::runtime_error("generation library already leased: " + std::to_string(generation));
    return Lease(std::move(image));
}

bool GenerationLibraryPool::is_leased(uint64_t generation) const {
    const std::lock_guard lock(mutex_);
    const auto entry = images_.find(generation);
    return entry != images_.end() && !entry->second.expired();
}

GenerationLibraryPool::Symbol GenerationLibraryPool::Lease::symbol(const std::string& name) const {
    if (!image_ || name.empty() || name.find('\0') != std::string::npos)
        throw std::runtime_error("invalid generation symbol lookup");
#ifdef _WIN32
    const auto address = GetProcAddress(image_->handle, name.c_str());
    if (!address) {
        const auto error = GetLastError();
        throw std::runtime_error("GetProcAddress " + name + ": " + std::to_string(error));
    }
#else
    dlerror();
    const auto address = dlsym(image_->handle, name.c_str());
    if (const char* error = dlerror())
        throw std::runtime_error("dlsym " + name + ": " + error);
    if (!address) throw std::runtime_error("null generation symbol: " + name);
#endif
    return reinterpret_cast<Symbol>(address);
}

std::string GenerationLibraryPool::Lease::evacuate_static_string(std::string_view text) const {
    if (!image_) throw std::runtime_error("static string evacuation requires a library lease");
    return std::string(text);
}

namespace {

using FieldKey = std::tuple<const InstanceKey&, std::string_view, std::string_view, uint32_t>;

FieldKey field_key(const auto& field) {
    return {field.instance_key, field.declaring_type, field.field_name, field.codec_id};
}

} // namespace

StateMigrationResult migrate_state_snapshot(const StateSnapshot& source, const StateSchema& target) {
    std::map<FieldKey, const SnapshotField*> exported;
    std::map<uint64_t, const SnapshotField*> shared_signals;
    for (const auto& field : source.fields) {
        if (!exported.emplace(field_key(field), &field).second) {
            return {{}, MigrationError::InvalidSnapshot, "duplicate snapshot field: " + field.field_name};
        }
        if (!field.shared_signal_id) continue;
        if (!field.is_signal) {
            return {{}, MigrationError::InvalidSnapshot, "shared signal ID on a non-signal field"};
        }
        const auto [entry, inserted] = shared_signals.emplace(*field.shared_signal_id, &field);
        if (!inserted && (entry->second->codec_id != field.codec_id ||
                          entry->second->value_bytes != field.value_bytes)) {
            return {{}, MigrationError::InvalidSnapshot, "inconsistent values for a shared signal ID"};
        }
    }

    std::map<FieldKey, const StateSchemaField*> fields;
    for (const auto& field : target.fields) {
        if (!fields.emplace(field_key(field), &field).second) {
            return {{}, MigrationError::InvalidSchema, "duplicate schema field: " + field.field_name};
        }
    }

    StateMigrationResult result;
    result.snapshot.fields.reserve(fields.size());
    for (const auto& [key, field] : fields) {
        const auto match = exported.find(key);
        const auto* old = match == exported.end() ? nullptr : match->second;
        if (!old && !field->default_value) {
            if (!field->required) continue;
            return {{}, MigrationError::MissingRequiredDefault,
                    "missing required default for " + field->declaring_type + '.' + field->field_name};
        }
        result.snapshot.fields.push_back({
            .instance_key = field->instance_key,
            .declaring_type = field->declaring_type,
            .field_name = field->field_name,
            .codec_id = field->codec_id,
            .is_signal = field->is_signal,
            .shared_signal_id = field->is_signal && old ? old->shared_signal_id : std::nullopt,
            .value_bytes = old ? old->value_bytes : *field->default_value,
        });
    }
    return result;
}

std::shared_ptr<const DispatchTable> DispatchTable::load(
    GenerationLibraryPool& pool, uint64_t generation, const std::string& path,
    const std::map<uint64_t, std::string>& symbols) {
    auto table = std::make_shared<DispatchTable>();
    table->library = pool.load(generation, path);
    for (const auto& [id, name] : symbols) {
        table->entries.emplace(id, table->library.symbol(name));
    }
    return table;
}

namespace {

void verify_view(const RefreshGeneration& generation, bool sandbox_mode) {
    switch (generation.view.format) {
        case RefreshViewFormat::HtmlCss:
            return;
        case RefreshViewFormat::Kview:
            break;
        default:
            throw std::runtime_error("unknown refresh view format");
    }
    if (!generation.view_registry || generation.view_registry->state_layout_fingerprint !=
                                         generation.contract.state_layout_fingerprint) {
        throw std::runtime_error("view registry does not match the generation state layout");
    }
    auto verified = view_backend::verify_kview_module(generation.view.bytes,
                                                     *generation.view_registry, sandbox_mode);
    if (!verified) throw std::runtime_error(std::move(verified.diagnostic));
}

void verify_dispatch(const RefreshGeneration& generation) {
    if (!generation.dispatch) throw std::runtime_error("missing generation dispatch table");
    if (!generation.view_registry) return;
    for (const auto& contract : generation.view_registry->callback_imports) {
        const auto id = contract.import.callback_id;
        const auto entry = generation.dispatch->entries.find(id);
        if (entry == generation.dispatch->entries.end() || !entry->second) {
            throw std::runtime_error("missing generation callback: " + std::to_string(id));
        }
    }
}

} // namespace

struct FastRefreshCoordinator::PublishedGeneration {
    RefreshGeneration state;
    std::stop_source island_lifetime;
};

struct FastRefreshCoordinator::Core {
    struct Reservation {
        Core& core;

        ~Reservation() {
            const std::lock_guard lock(core.mutex);
            core.transition_in_progress = false;
        }
    };

    std::mutex mutex;
    std::shared_ptr<const PublishedGeneration> active;
    std::shared_ptr<const PublishedGeneration> rollback;
    uint64_t last_published_generation = 0;
    size_t in_flight_frames = 0;
    bool transition_in_progress = false;
};

FastRefreshCoordinator::Frame::Frame(std::shared_ptr<Core> core) : core_(std::move(core)) {}

FastRefreshCoordinator::Frame::~Frame() {
    if (!core_) return;
    const std::lock_guard lock(core_->mutex);
    --core_->in_flight_frames;
}

const RefreshGeneration& FastRefreshCoordinator::Frame::state() const noexcept {
    // Active cannot change until all admitted frames have left.
    return core_->active->state;
}

std::stop_token FastRefreshCoordinator::Frame::island_stop_token() const noexcept {
    return core_->active->island_lifetime.get_token();
}

FastRefreshCoordinator::FastRefreshCoordinator(DevIsolationController& isolation,
                                               RefreshGeneration initial, bool sandbox_mode)
    : isolation_(isolation), core_(std::make_shared<Core>()), sandbox_mode_(sandbox_mode) {
    if (initial.generation != isolation.active_generation() ||
        initial.generation != isolation.last_good_generation() || !initial.island) {
        throw std::invalid_argument("initial refresh generation must be the live last-good island");
    }
    verify_view(initial, sandbox_mode_);
    verify_dispatch(initial);
    core_->last_published_generation = initial.generation;
    core_->active = std::make_shared<PublishedGeneration>(
        PublishedGeneration{std::move(initial), std::stop_source{}});
}

std::optional<FastRefreshCoordinator::Frame> FastRefreshCoordinator::acquire_frame(
    std::optional<uint64_t> generation) const {
    const std::lock_guard lock(core_->mutex);
    if (core_->transition_in_progress ||
        (generation && *generation != core_->active->state.generation)) {
        return std::nullopt;
    }
    ++core_->in_flight_frames;
    return Frame(core_);
}

std::optional<FastRefreshCoordinator::Frame> FastRefreshCoordinator::begin_frame() const {
    return acquire_frame(std::nullopt);
}

uint64_t FastRefreshCoordinator::active_generation() const {
    const std::lock_guard lock(core_->mutex);
    return core_->active->state.generation;
}

bool FastRefreshCoordinator::accept_async_completion(uint64_t generation, uint64_t /*owner_id*/) const {
    return generation == active_generation();
}

std::optional<FastRefreshCoordinator::Frame> FastRefreshCoordinator::begin_async_completion(
    uint64_t generation, uint64_t /*owner_id*/) const {
    return acquire_frame(generation);
}

bool FastRefreshCoordinator::rollback_active_trap(uint64_t failing_generation, const TrapRecord& trap,
                                                   const KviewSourceMap* source_map) {
    std::unique_lock lock(core_->mutex);
    if (core_->in_flight_frames != 0 || core_->transition_in_progress || !core_->rollback ||
        core_->active->state.generation != failing_generation) {
        return false;
    }

    core_->transition_in_progress = true;
    const Core::Reservation reservation{*core_};
    const auto failed = std::exchange(core_->active, std::move(core_->rollback));
    const auto rollback_generation = core_->active->state.generation;
    const bool retire_island = failed->island_lifetime != core_->active->island_lifetime;
    lock.unlock();

    try {
        isolation_.on_isolated_trap(failing_generation, rollback_generation, trap, source_map);
    } catch (...) {
        // Diagnostic failures cannot undo a completed rollback.
    }
    if (retire_island) {
        auto lifetime = failed->island_lifetime;
        lifetime.request_stop();
    }
    return true;
}

RefreshResult FastRefreshCoordinator::refresh(RefreshRequest request) {
    const auto start = std::chrono::steady_clock::now();
    std::shared_ptr<const PublishedGeneration> previous;
    FastRefreshPath path;
    {
        const std::lock_guard lock(core_->mutex);
        previous = core_->active;
        path = classify_refresh_path(previous->state.contract, request.contract);
        if (request.generation <= core_->last_published_generation) {
            return {RefreshStatus::StaleGeneration, path, MigrationError::None,
                    "refresh generation must advance"};
        }
        if (core_->in_flight_frames != 0 || core_->transition_in_progress) {
            return {RefreshStatus::Busy, path, MigrationError::None, "refresh host is not quiescent"};
        }
        core_->transition_in_progress = true;
    }
    const Core::Reservation reservation{*core_};
    const auto reject = [&](std::string diagnostic, MigrationError error = MigrationError::None) {
        try {
            isolation_.on_refresh_rejected(request.generation, path, diagnostic);
        } catch (...) {
            // A diagnostic sink failure cannot change the transaction outcome.
        }
        return RefreshResult{RefreshStatus::Rejected, path, error, std::move(diagnostic)};
    };

    std::shared_ptr<PublishedGeneration> candidate;
    try {
        RefreshGeneration next{
            request.generation, request.contract, std::move(request.view),
            previous->state.view_registry, previous->state.dispatch, previous->state.island,
        };
        auto lifetime = previous->island_lifetime;
        if (path == FastRefreshPath::PathB) {
            if (!request.migration || !request.migration->export_snapshot ||
                !request.migration->describe_schema || !request.migration->import_snapshot ||
                !request.migration->remount) {
                throw std::runtime_error("Path B requires snapshot and remount hooks");
            }
            next.view_registry = request.migration->view_registry;
            next.island.reset();
            lifetime = std::stop_source{};
        }
        verify_view(next, sandbox_mode_);

        if (path != FastRefreshPath::Path0) {
            if (!request.build_dispatch) throw std::runtime_error("missing dispatch builder");
            next.dispatch = request.build_dispatch();
            if (path == FastRefreshPath::PathA && next.dispatch == previous->state.dispatch) {
                throw std::runtime_error("Path A requires a new dispatch table");
            }
            verify_dispatch(next);
        }

        if (path == FastRefreshPath::PathB) {
            const auto& migration = *request.migration;
            const auto snapshot = migration.export_snapshot(previous->state.island.get(),
                                                            *previous->state.dispatch);
            const auto schema = migration.describe_schema(snapshot);
            auto migrated = migrate_state_snapshot(snapshot, schema);
            if (!migrated) return reject(std::move(migrated.diagnostic), migrated.error);

            next.island = migration.import_snapshot(migrated.snapshot, *next.dispatch);
            if (!next.island || next.island.get() == previous->state.island.get()) {
                throw std::runtime_error("Path B must import into a detached island");
            }
            migration.remount(next);
        }
        candidate = std::make_shared<PublishedGeneration>(
            PublishedGeneration{std::move(next), std::move(lifetime)});
    } catch (const std::exception& error) {
        return reject(error.what());
    } catch (...) {
        return reject("unknown refresh preparation failure");
    }

    std::shared_ptr<const PublishedGeneration> retired;
    {
        const std::lock_guard lock(core_->mutex);
        retired = std::exchange(core_->rollback, previous);
        core_->active = std::move(candidate);
        core_->last_published_generation = request.generation;
    }

    const auto latency = std::chrono::duration_cast<std::chrono::milliseconds>(
        std::chrono::steady_clock::now() - start);
    try {
        isolation_.on_generation_published(request.generation, path,
                                           static_cast<uint32_t>(latency.count()));
    } catch (...) {
        // The isolation controller updates its state before emitting telemetry.
    }
    // The checkpoint stays live. Once superseded, cancel it only if neither
    // the active generation nor the new checkpoint shares its island lifetime.
    if (retired && retired->island_lifetime != previous->island_lifetime) {
        auto lifetime = retired->island_lifetime;
        lifetime.request_stop();
    }
    return {RefreshStatus::Published, path, MigrationError::None, {}};
}

} // namespace keel::dev
