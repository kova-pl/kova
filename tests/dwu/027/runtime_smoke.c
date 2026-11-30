#include "keel/runtime/rt_collections.h"

#include <pthread.h>
#include <stdint.h>
#include <stdio.h>

#ifndef __has_feature
#define __has_feature(feature) 0
#endif
#if defined(KEEL_EXPECT_ASAN)
#if !__has_feature(address_sanitizer) && !defined(__SANITIZE_ADDRESS__)
#error "The runtime smoke caller must be compiled with AddressSanitizer"
#endif
#elif defined(KEEL_EXPECT_TSAN)
#if !__has_feature(thread_sanitizer) && !defined(__SANITIZE_THREAD__)
#error "The runtime smoke caller must be compiled with ThreadSanitizer"
#endif
#else
#error "Select an ASan+UBSan or TSan runtime preset"
#endif

static void* exercise_bytes(void* result) {
    int* failed = result;
    int64_t bytes = keel_bytes_create_owned(1);
    if (!bytes) {
        *failed = 1;
        return NULL;
    }
    /* Force allocation, growth, reads and release in instrumented runtime C. */
    for (int64_t i = 0; i < 1024; ++i) {
        if (!keel_bytes_push(bytes, i % 256)) {
            *failed = 1;
            break;
        }
    }
    if (keel_bytes_len(bytes) != 1024) *failed = 1;
    if (!*failed) {
        for (int64_t i = 0; i < 1024; ++i) {
            if (keel_bytes_at(bytes, i) != i % 256) *failed = 1;
        }
    }
    keel_bytes_destroy(bytes);
    return NULL;
}

int main(void) {
    const int64_t live_bytes = keel_rt_audit_live_bytes();
    const int64_t live_handles = keel_rt_audit_live_handles();
    pthread_t workers[2];
    int failed[2] = {0, 0};
    int started = 0;
    for (; started < 2; ++started) {
        if (pthread_create(&workers[started], NULL, exercise_bytes, &failed[started])) break;
    }
    int status = started != 2;
    for (int i = 0; i < started; ++i) {
        if (pthread_join(workers[i], NULL)) return 1;
        status |= failed[i];
    }
    status |= keel_rt_audit_live_bytes() != live_bytes;
    status |= keel_rt_audit_live_handles() != live_handles;
    if (status) fputs("Sanitized C runtime allocation smoke test failed\n", stderr);
    return status;
}
