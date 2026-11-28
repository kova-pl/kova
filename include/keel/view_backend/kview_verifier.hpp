#pragma once

#include "keel/view_backend/kview_wire.hpp"

#include <map>
#include <utility>

namespace keel::view_backend {

struct CallbackContract {
    CallbackImport import;
    // Arguments in call order. nullopt denotes a void result.
    std::vector<CodecId> parameters;
    std::optional<CodecId> result;
};

struct ViewHostRegistry {
    uint32_t target_abi_id = 0;
    uint64_t state_layout_fingerprint = 0;
    std::vector<FieldImport> field_imports;
    std::vector<CallbackContract> callback_imports;
    std::vector<ChildViewImport> child_imports;
    // ReadSignal uses this native type information for a SignalHandle8 field.
    std::map<std::pair<uint64_t, uint32_t>, CodecId> signal_value_codecs;
};

struct KviewVerificationResult {
    std::optional<KviewModuleView> module;
    std::string diagnostic;

    [[nodiscard]] explicit operator bool() const noexcept { return module.has_value(); }
};

// Success returns a view borrowing bytes. A mixed-module host must also apply
// its runtime depth budget when linking and invoking imported child views.
// AGNT is verified whenever present, including at native loads. Action
// signatures come from the host registry, alongside the other CIMP contracts.
[[nodiscard]] KviewVerificationResult verify_kview_module(
    std::span<const uint8_t> bytes, const ViewHostRegistry& registry, bool sandbox_mode);

} // namespace keel::view_backend
