#include "keel/dev/fast_refresh.hpp"

#include <stdexcept>
#include <tuple>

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

} // namespace keel::dev
