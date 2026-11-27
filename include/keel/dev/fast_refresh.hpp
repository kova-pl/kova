#pragma once

#include "keel/dev/redbox_stream.hpp"

#include <map>
#include <mutex>

namespace keel::dev {

struct ArtifactContract {
    uint64_t view_hir_digest = 0;
    uint64_t code_cgu_digest = 0;
    uint64_t state_layout_fingerprint = 0;
    uint64_t callback_sig_digest = 0;
    uint64_t capture_contract_digest = 0;
};

[[nodiscard]] FastRefreshPath classify_refresh_path(const ArtifactContract& old_contract,
                                                    const ArtifactContract& new_contract) noexcept;

class GenerationLibraryPool {
    struct Image;

public:
    using Symbol = void (*)();

    // Keep one lease through each native call, suspended coroutine (including
    // its cleanup), or transfer that reads generation-owned static data.
    // Releasing the last lease closes the native image, even if the pool is gone.
    class Lease {
    public:
        Lease() = default;

        [[nodiscard]] explicit operator bool() const noexcept { return bool(image_); }
        [[nodiscard]] Symbol symbol(const std::string& name) const;
        [[nodiscard]] std::string evacuate_static_string(std::string_view text) const;

    private:
        friend class GenerationLibraryPool;
        explicit Lease(std::shared_ptr<const Image> image) : image_(std::move(image)) {}
        std::shared_ptr<const Image> image_;
    };

    // Load a uniquely named generation artifact. The pool indexes the live
    // images without retaining them. Load and symbol errors throw runtime_error.
    [[nodiscard]] Lease load(uint64_t generation, const std::string& path);
    [[nodiscard]] bool is_leased(uint64_t generation) const;

private:
    mutable std::mutex mutex_;
    std::map<uint64_t, std::weak_ptr<const Image>> images_;
};

} // namespace keel::dev
