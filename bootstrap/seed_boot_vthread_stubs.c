#include "kova/runtime/rt_keel_abi.h"
#include <stdlib.h>

/* kova-seed gets these functions from seed_rt_core_compat.c. */
int64_t keel_vthread_local_create(int64_t max_tasks) { (void)max_tasks; abort(); }
void keel_vthread_scope_cancel(int64_t scope) { (void)scope; abort(); }
bool keel_vthread_scope_poll(int64_t scope) { (void)scope; abort(); }
