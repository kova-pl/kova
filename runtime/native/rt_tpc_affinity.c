#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include "rt_tpc_affinity.h"

#if defined(__linux__)
#include <sched.h>
#elif defined(_WIN32)
#include <windows.h>
#elif defined(__APPLE__)
#include <mach/mach.h>
#include <mach/thread_policy.h>
#include <pthread.h>
#endif

kova_tpc_affinity_t kova_tpc_bind(uint32_t ordinal, int32_t* cpu) {
    *cpu = -1;
#if defined(__linux__)
    cpu_set_t allowed;
    if (sched_getaffinity(0, sizeof allowed, &allowed) == 0) {
        for (int i = 0; i < CPU_SETSIZE; ++i) {
            if (!CPU_ISSET(i, &allowed) || ordinal-- != 0) continue;
            CPU_ZERO(&allowed);
            CPU_SET(i, &allowed);
            if (sched_setaffinity(0, sizeof allowed, &allowed) == 0) {
                *cpu = i;
                return KOVA_TPC_PINNED;
            }
            break;
        }
    }
#elif defined(_WIN32)
    DWORD_PTR allowed, system;
    if (GetProcessAffinityMask(GetCurrentProcess(), &allowed, &system)) {
        for (unsigned i = 0; i < sizeof allowed * 8; ++i) {
            DWORD_PTR mask = (DWORD_PTR)1 << i;
            if (!(mask & allowed) || ordinal-- != 0) continue;
            if (SetThreadAffinityMask(GetCurrentThread(), mask)) {
                *cpu = (int32_t)i;
                return KOVA_TPC_PINNED;
            }
            break;
        }
    }
#elif defined(__APPLE__)
    thread_affinity_policy_data_t policy = { (integer_t)(ordinal + 1) };
    if (thread_policy_set(pthread_mach_thread_np(pthread_self()), THREAD_AFFINITY_POLICY,
                          (thread_policy_t)&policy, THREAD_AFFINITY_POLICY_COUNT) == KERN_SUCCESS)
        return KOVA_TPC_ADVISORY;
#else
    (void)ordinal;
#endif
    return KOVA_TPC_UNAVAILABLE;
}
