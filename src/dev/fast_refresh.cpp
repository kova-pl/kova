#include "keel/dev/fast_refresh.hpp"

#include <stdexcept>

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

} // namespace keel::dev
