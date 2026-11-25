#pragma once

#include <cstdint>
#include <string_view>

namespace keel {

#if defined(__APPLE__)
inline constexpr std::string_view native_target_os = "macos";
#elif defined(_WIN32)
inline constexpr std::string_view native_target_os = "windows";
#else
inline constexpr std::string_view native_target_os = "linux";
#endif

#if defined(__aarch64__) || defined(_M_ARM64)
inline constexpr std::string_view native_target_arch = "aarch64";
#elif defined(__x86_64__) || defined(_M_X64)
inline constexpr std::string_view native_target_arch = "x86_64";
#else
inline constexpr std::string_view native_target_arch = "unknown";
#endif

inline constexpr uint32_t native_pointer_width = sizeof(void*) * 8;

}  // namespace keel
