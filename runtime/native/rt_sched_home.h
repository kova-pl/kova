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

#endif
