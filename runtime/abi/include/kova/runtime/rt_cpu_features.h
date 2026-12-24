#ifndef KOVA_RT_CPU_FEATURES_H
#define KOVA_RT_CPU_FEATURES_H

#include <stdint.h>

#define KOVA_CPU_X86_V2        ((uint64_t)1 << 0)
#define KOVA_CPU_X86_V3        ((uint64_t)1 << 1)
#define KOVA_CPU_X86_V4        ((uint64_t)1 << 2)
#define KOVA_CPU_ARM64_NEON    ((uint64_t)1 << 8)
#define KOVA_CPU_ARM64_DOTPROD ((uint64_t)1 << 9)
#define KOVA_CPU_ARM64_CRC32   ((uint64_t)1 << 10)
#define KOVA_CPU_ARM64_SVE     ((uint64_t)1 << 11)

#ifdef __cplusplus
extern "C" {
#endif

uint64_t kova_cpu_features_mask(void);

#ifdef __cplusplus
}
#endif

#endif
