#pragma once

typedef struct keel_task_local keel_task_local_t;

#if !defined(__wasm__)
keel_task_local_t** keel_task_local_current(void);
#endif
keel_task_local_t* keel_task_local_retain(keel_task_local_t* local);
void keel_task_local_release(keel_task_local_t* local);
