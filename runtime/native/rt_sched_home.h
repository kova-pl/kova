#ifndef KEEL_RT_SCHED_HOME_H
#define KEEL_RT_SCHED_HOME_H

#include "keel/runtime/rt_internal.h"

/* The home worker owns this state, including while dispatch is suspended. */
typedef struct {
    keel_stack_t* stack;
    keel_exec_rec_t* busy;
    size_t frozen_count;
} kova_home_stack_t;

enum { KOVA_HOME_RUN, KOVA_HOME_WAIT, KOVA_HOME_RETRY };

bool kova_home_stack_enabled(void);
int32_t kova_home_stack_prepare(kova_home_stack_t*, keel_exec_rec_t*,
                               keel_stack_pool_t*, void* home, bool worker_home);
bool kova_home_stack_return(kova_home_stack_t*, keel_exec_rec_t*,
                           keel_stack_pool_t*, bool was_shared);

typedef struct {
    keel_stack_t* stack;
    void* base;
    void* buffer;
    size_t bytes;
} kova_frozen_stack_t;

_Static_assert(sizeof(kova_frozen_stack_t) == 4 * sizeof(void*), "Kova frozen stack image");

size_t kova_freeze_stack(kova_frozen_stack_t*, keel_stack_t*, keel_machine_ctx_t*, size_t redzone);
size_t kova_thaw_stack(kova_frozen_stack_t*, keel_stack_t*);

#endif
