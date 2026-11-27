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

inline constexpr std::string_view wasm32_target_triple = "wasm32-unknown-unknown";
inline constexpr std::string_view wasm64_target_triple = "wasm64-unknown-unknown";
inline constexpr std::string_view wasip2_target_triple = "wasm32-wasip2";

inline constexpr uint32_t native_pointer_width = sizeof(void*) * 8;

}  // namespace keel
