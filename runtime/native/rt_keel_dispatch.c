#include "keel/runtime/rt_keel_abi.h"

#include <stdlib.h>

/* Only users of spawn_dispatch pull this archive member in. */
extern void keel_fn_keel_vthread_entry(int64_t entry, int64_t arg);

typedef struct {
    int64_t entry;
    int64_t arg;
} dispatch_call_t;

static void run_keel_entry(void* context) {
    dispatch_call_t call = *(dispatch_call_t*)context;
    free(context);
    keel_fn_keel_vthread_entry(call.entry, call.arg);
}

int64_t keel_vthread_spawn_dispatch(int64_t manager, int64_t entry, int64_t arg) {
    if (!manager) return KEEL_SPAWN_SHUTTING_DOWN;
    dispatch_call_t* call = malloc(sizeof(*call));
    if (!call) return KEEL_SPAWN_OVERLOADED;
    *call = (dispatch_call_t){.entry = entry, .arg = arg};
    int64_t status = keel_vthread_spawn_native(manager, run_keel_entry, call);
    if (status != KEEL_SPAWN_OK) free(call);
    return status;
}
