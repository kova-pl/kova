#include "kova/runtime/rt_cpu_features.h"

#if !defined(__wasm__)
#include <stdlib.h>
#include <string.h>

#ifdef _MSC_VER
#include <intrin.h>
#endif

#if defined(__x86_64__) || defined(_M_X64)
#ifndef _MSC_VER
#include <cpuid.h>
#endif

static void cpuid_leaf(uint32_t leaf, uint32_t regs[4]) {
#ifdef _MSC_VER
    int values[4];
    __cpuidex(values, (int)leaf, 0);
    memcpy(regs, values, sizeof(values));
#else
    __cpuid_count(leaf, 0, regs[0], regs[1], regs[2], regs[3]);
#endif
}

static uint32_t xcr0_low(void) {
#ifdef _MSC_VER
    return (uint32_t)_xgetbv(0);
#else
    uint32_t low, high;
    __asm__ volatile("xgetbv" : "=a"(low), "=d"(high) : "c"(0));
    return low;
#endif
}

static uint64_t detect_features(void) {
    // Leaf 1 ECX: SSE3, SSSE3, CX16, SSE4.1, SSE4.2, POPCNT.
    const uint32_t v2 = (1u << 0) | (1u << 9) | (1u << 13) |
                        (1u << 19) | (1u << 20) | (1u << 23);
    // Leaf 1 ECX: FMA, MOVBE, OSXSAVE, AVX, F16C.
    const uint32_t avx = (1u << 12) | (1u << 22) | (1u << 27) |
                         (1u << 28) | (1u << 29);
    // Leaf 7 EBX: BMI1, AVX2, BMI2 and AVX512F/DQ/CD/BW/VL.
    const uint32_t v3 = (1u << 3) | (1u << 5) | (1u << 8);
    const uint32_t v4 = (1u << 16) | (1u << 17) | (1u << 28) |
                        (1u << 30) | (1u << 31);
    uint32_t regs[4];
    cpuid_leaf(0, regs);
    const uint32_t max_leaf = regs[0];
    if (max_leaf < 1) return 0;
    cpuid_leaf(1, regs);
    if ((regs[2] & v2) != v2) return 0;

    uint64_t mask = KOVA_CPU_X86_V2;
    // OSXSAVE must be set before XGETBV is safe to execute.
    if (max_leaf < 7 || (regs[2] & avx) != avx) return mask;
    const uint32_t xcr0 = xcr0_low();
    if ((xcr0 & 0x6) != 0x6) return mask;

    cpuid_leaf(0x80000000u, regs);
    if (regs[0] < 0x80000001u) return mask;
    cpuid_leaf(0x80000001u, regs);
    if (!(regs[2] & (1u << 5))) return mask; // LZCNT
    cpuid_leaf(7, regs);
    if ((regs[1] & v3) != v3) return mask;
    mask |= KOVA_CPU_X86_V3;
    if ((xcr0 & 0xe6) == 0xe6 && (regs[1] & v4) == v4)
        mask |= KOVA_CPU_X86_V4;
    return mask;
}

#elif defined(__aarch64__) || defined(_M_ARM64)
#if defined(__linux__)
#include <sys/auxv.h>
#include <asm/hwcap.h>
#ifndef HWCAP_ASIMDDP
#define HWCAP_ASIMDDP (1UL << 20)
#endif
#ifndef HWCAP_CRC32
#define HWCAP_CRC32 (1UL << 7)
#endif
#ifndef HWCAP_SVE
#define HWCAP_SVE (1UL << 22)
#endif
#elif defined(__APPLE__)
#include <sys/sysctl.h>

static int sysctl_feature(const char *name) {
    int enabled = 0;
    size_t size = sizeof(enabled);
    return sysctlbyname(name, &enabled, &size, NULL, 0) == 0 && enabled;
}
#elif defined(_WIN32)
#include <windows.h>
#endif

static uint64_t detect_features(void) {
    uint64_t mask = KOVA_CPU_ARM64_NEON;
#if defined(__linux__)
    const unsigned long caps = getauxval(AT_HWCAP);
    if (caps & HWCAP_ASIMDDP) mask |= KOVA_CPU_ARM64_DOTPROD;
    if (caps & HWCAP_CRC32) mask |= KOVA_CPU_ARM64_CRC32;
    if (caps & HWCAP_SVE) mask |= KOVA_CPU_ARM64_SVE;
#elif defined(__APPLE__)
    if (sysctl_feature("hw.optional.arm.FEAT_DotProd")) mask |= KOVA_CPU_ARM64_DOTPROD;
    if (sysctl_feature("hw.optional.armv8_crc32")) mask |= KOVA_CPU_ARM64_CRC32;
    if (sysctl_feature("hw.optional.arm.FEAT_SVE")) mask |= KOVA_CPU_ARM64_SVE;
#elif defined(_WIN32)
#ifdef PF_ARM_V82_DP_INSTRUCTIONS_AVAILABLE
    if (IsProcessorFeaturePresent(PF_ARM_V82_DP_INSTRUCTIONS_AVAILABLE))
        mask |= KOVA_CPU_ARM64_DOTPROD;
#endif
#ifdef PF_ARM_V8_CRC32_INSTRUCTIONS_AVAILABLE
    if (IsProcessorFeaturePresent(PF_ARM_V8_CRC32_INSTRUCTIONS_AVAILABLE))
        mask |= KOVA_CPU_ARM64_CRC32;
#endif
#ifdef PF_ARM_SVE_INSTRUCTIONS_AVAILABLE
    if (IsProcessorFeaturePresent(PF_ARM_SVE_INSTRUCTIONS_AVAILABLE))
        mask |= KOVA_CPU_ARM64_SVE;
#endif
#endif
    return mask;
}

#else
static uint64_t detect_features(void) {
    return 0;
}
#endif

#define KOVA_CPU_INIT_DONE ((uint64_t)1 << 63)

static uint64_t configured_features(void) {
    const char *override = getenv("KOVA_CPU_FEATURE_MASK");
    if (override && *override)
        return strtoull(override, NULL, 0);

    const uint64_t mask = detect_features();
    const char *level = getenv("KOVA_CPU_MAX_LEVEL");
    if (!level || !*level) return mask;
    if (!strcmp(level, "generic") || !strcmp(level, "none") || !strcmp(level, "0"))
        return 0;
    const uint64_t baseline = KOVA_CPU_X86_V2 | KOVA_CPU_ARM64_NEON;
    if (!strcmp(level, "v2") || !strcmp(level, "x86-64-v2") || !strcmp(level, "neon"))
        return mask & baseline;
    if (!strcmp(level, "v3") || !strcmp(level, "x86-64-v3") || !strcmp(level, "dotprod"))
        return mask & (baseline | KOVA_CPU_X86_V3 | KOVA_CPU_ARM64_DOTPROD |
                       KOVA_CPU_ARM64_CRC32);
    return mask; // v4, x86-64-v4, sve or an unknown level
}
#endif

uint64_t kova_cpu_features_mask(void) {
#if defined(__wasm__)
    return 0;
#else
    // Preserve bit 63 of raw overrides separately from the cache sentinel.
#ifdef _MSC_VER
    static volatile long override_high;
    static __declspec(align(8)) volatile __int64 cache;
    const uint64_t cached = (uint64_t)_InterlockedCompareExchange64(&cache, 0, 0);
#else
    static unsigned char override_high;
    static uint64_t cache;
    const uint64_t cached = __atomic_load_n(&cache, __ATOMIC_ACQUIRE);
#endif
    if (cached & KOVA_CPU_INIT_DONE) {
#ifdef _MSC_VER
        if (_InterlockedCompareExchange(&override_high, 0, 0)) return cached;
#else
        if (__atomic_load_n(&override_high, __ATOMIC_RELAXED)) return cached;
#endif
        return cached & ~KOVA_CPU_INIT_DONE;
    }

    const uint64_t mask = configured_features();
#ifdef _MSC_VER
    if (mask & KOVA_CPU_INIT_DONE) _InterlockedExchange(&override_high, 1);
    _InterlockedExchange64(&cache, (__int64)(mask | KOVA_CPU_INIT_DONE));
#else
    if (mask & KOVA_CPU_INIT_DONE) __atomic_store_n(&override_high, 1, __ATOMIC_RELAXED);
    __atomic_store_n(&cache, mask | KOVA_CPU_INIT_DONE, __ATOMIC_RELEASE);
#endif
    return mask;
#endif
}
