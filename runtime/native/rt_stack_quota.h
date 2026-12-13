#ifndef KEEL_RT_STACK_QUOTA_H
#define KEEL_RT_STACK_QUOTA_H

#include "keel/runtime/rt_internal.h"

keel_stack_t* kova_stack_os_create(size_t count);
void kova_stack_os_destroy(keel_stack_t* stack);
void kova_stack_os_reclaim(keel_stack_t* stack);
void kova_stack_note_freeze(keel_stack_pool_t*, size_t bytes, bool private_stack);
void kova_stack_note_thaw(keel_stack_pool_t*, size_t bytes, bool private_stack);
keel_stack_t* kova_stack_quota_acquire(keel_stack_quota_t*, keel_os_mutex_t*, size_t capacity);
void kova_stack_quota_release(keel_stack_quota_t*, keel_os_mutex_t*, keel_stack_t*,
                             bool cache, size_t capacity, size_t reclaim_watermark);

#endif
