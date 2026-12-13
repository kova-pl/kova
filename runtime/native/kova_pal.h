#ifndef KOVA_PAL_H
#define KOVA_PAL_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/*
 * Proposed thin OS boundary. All calls are @no_suspend: they never suspend a
 * Kova task, although an OS call may block its calling native thread. This is
 * a declaration-only contract, not a claim that implementations exist yet.
 * Handles are opaque OS resources; no runtime object layout crosses this ABI.
 * Flags, ownership, error codes and platform support must be specified before
 * implementing or calling each operation.
 */
void *kova_pal_mmap(void *address, size_t length, int32_t protection,
                    int32_t flags, intptr_t file, uint64_t offset);
int32_t kova_pal_munmap(void *address, size_t length);
int32_t kova_pal_madvise(void *address, size_t length, int32_t advice);
int32_t kova_pal_clock_mono_ns(uint64_t *out_ns);
int32_t kova_pal_futex_wait(uint32_t *address, uint32_t expected,
                            uint64_t timeout_ns);
int32_t kova_pal_futex_wake(uint32_t *address, uint32_t count);
int32_t kova_pal_thread_create(uintptr_t *out_handle,
                               void *(*entry)(void *), void *arg);
int32_t kova_pal_thread_join(uintptr_t handle, void **out_result);
void kova_pal_thread_yield(void);
int32_t kova_pal_poll_create(uintptr_t *out_handle);
int32_t kova_pal_poll_ctl(uintptr_t handle, int32_t operation,
                          intptr_t file, uint32_t events, uintptr_t token);
int32_t kova_pal_poll_wait(uintptr_t handle, uintptr_t *out_tokens,
                           uint32_t *out_events, size_t capacity,
                           int64_t timeout_ns);
int32_t kova_pal_poll_close(uintptr_t handle);
int32_t kova_pal_open_beneath(intptr_t directory, const char *path,
                               uint32_t flags, uint32_t mode,
                               intptr_t *out_file);
int32_t kova_pal_close(intptr_t file);

#ifdef __cplusplus
}
#endif
#endif
