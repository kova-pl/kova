#pragma once

#include "types.hpp"
#include "keel/dev/dev_daemon.hpp"
#include "keel/runtime/rt_types.h"
#include "keel/view_backend/kview_verifier.hpp"

#include <array>
#include <cstring>

namespace keel::ui_tool {

// Web build and local preview render before a live host exists.
class SsrInitialState {
public:
    SsrInitialState(const view_backend::ViewHirUnit& unit, InitialViewValues values)
        : values_(std::move(values)), storage_(values_.fields.size()) {
        using view_backend::CodecId;
        registry_.target_abi_id = unit.target_abi_id;
        registry_.state_layout_fingerprint = unit.state_layout_fingerprint;
        registry_.field_imports = unit.field_imports;
        for (size_t i = 0; i < unit.field_imports.size(); ++i) {
            const auto& field = unit.field_imports[i];
            field_indices_.emplace(std::pair{field.owner_type_id, field.field_id}, i);
            const auto& value = values_.fields.at(i);
            switch (field.codec_id) {
                case CodecId::GermanString24:
                    store(i, keel_str_from_static(value.text.data(), value.text.size()));
                    break;
                case CodecId::SignalHandle8:
                    store(i, static_cast<uint64_t>(i + 1));
                    break;
                default:
                    if (field.width == 1) store(i, static_cast<uint8_t>(value.bits));
                    else if (field.width == 4) store(i, static_cast<uint32_t>(value.bits));
                    else if (field.width == 8) store(i, value.bits);
                    break;
            }
        }
        for (const auto& [index, value] : values_.signals) {
            const auto& field = unit.field_imports.at(index);
            registry_.signal_value_codecs.emplace(std::pair{field.owner_type_id, field.field_id}, value.codec_id);
        }
    }
    SsrInitialState(const SsrInitialState&) = delete;
    SsrInitialState& operator=(const SsrInitialState&) = delete;

    dev::DevSsrContext context() {
        using namespace view_backend;
        dev::DevSsrContext context;
        context.options.host_registry = &registry_;
        context.data.context = this;
        context.data.read_field = [](void* opaque, const FieldImport& field, const SsrRowScope*) noexcept
            -> std::span<const std::byte> {
            const auto& self = *static_cast<const SsrInitialState*>(opaque);
            const auto it = self.field_indices_.find({field.owner_type_id, field.field_id});
            if (it == self.field_indices_.end()) return {};
            return self.storage_[it->second];
        };
        context.data.read_signal = [](void* opaque, uint64_t handle, const SsrRowScope*, SsrValue& out) noexcept {
            const auto& self = *static_cast<const SsrInitialState*>(opaque);
            if (!handle || handle > self.storage_.size()) return false;
            const auto it = self.values_.signals.find(static_cast<uint32_t>(handle - 1));
            if (it == self.values_.signals.end()) return false;
            const auto& value = it->second;
            out = {value.codec_id, value.bits, value.text};
            return true;
        };
        return context;
    }

    std::string digest() const {
        std::string data;
        const auto append = [&](const view_backend::Literal& value) {
            data += ':' + std::to_string(static_cast<unsigned>(value.codec_id)) + ':'
                + std::to_string(value.bits) + ':' + detail::quote(value.text);
        };
        for (const auto& value : values_.fields) append(value);
        for (const auto& [index, value] : values_.signals) {
            data += '/' + std::to_string(index);
            append(value);
        }
        return std::to_string(detail::fingerprint(data));
    }

private:
    template<class T>
    void store(size_t index, const T& value) {
        static_assert(sizeof(T) <= sizeof(keel_str_t));
        std::memcpy(storage_.at(index).data(), &value, sizeof(T));
    }

    InitialViewValues values_;
    std::vector<std::array<std::byte, sizeof(keel_str_t)>> storage_;
    std::map<std::pair<uint64_t, uint32_t>, size_t> field_indices_;
    view_backend::ViewHostRegistry registry_;
};

} // namespace keel::ui_tool
