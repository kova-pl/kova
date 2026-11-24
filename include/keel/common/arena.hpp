#pragma once

#include <cstdint>
#include <span>
#include <utility>
#include <vector>

namespace keel {

template <typename Tag>
struct Handle {
    uint32_t index = kInvalid;
    static constexpr uint32_t kInvalid = 0xFFFF'FFFFu;

    [[nodiscard]] constexpr bool valid() const noexcept { return index != kInvalid; }
    [[nodiscard]] constexpr explicit operator bool() const noexcept { return valid(); }
    constexpr bool operator==(const Handle&) const noexcept = default;
};

template <typename T>
class Pool {
public:
    template <typename... Args>
    uint32_t emplace(Args&&... args) {
        const auto id = static_cast<uint32_t>(items_.size());
        items_.emplace_back(std::forward<Args>(args)...);
        return id;
    }

    [[nodiscard]] T& get(uint32_t idx) noexcept { return items_[idx]; }
    [[nodiscard]] const T& get(uint32_t idx) const noexcept { return items_[idx]; }
    [[nodiscard]] size_t size() const noexcept { return items_.size(); }
    [[nodiscard]] std::span<const T> all() const noexcept { return items_; }

private:
    std::vector<T> items_;
};

}  // namespace keel
