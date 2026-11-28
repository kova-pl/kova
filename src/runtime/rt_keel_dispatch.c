#include "keel/runtime/rt_keel_abi.h"
#include "keel/runtime/rt_internal.h"

#include <stdlib.h>

typedef struct {
    int64_t entry;
    int64_t arg;
    keel_vthread_dispatch_fn dispatch;
} dispatch_call_t;

static void run_keel_entry(void* context) {
    dispatch_call_t call = *(dispatch_call_t*)context;
    free(context);
    call.dispatch(call.entry, call.arg);
}

int64_t keel_vthread_spawn_dispatch(int64_t manager, int64_t entry, int64_t arg) {
    return keel_vthread_spawn_dispatch_with(manager, entry, arg, keel_vthread_default_dispatch());
}

int64_t keel_vthread_spawn_dispatch_with(int64_t manager, int64_t entry, int64_t arg,
                                        keel_vthread_dispatch_fn dispatch) {
    if (!manager) return KEEL_SPAWN_SHUTTING_DOWN;
    dispatch_call_t* call = malloc(sizeof(*call));
    if (!call) return KEEL_SPAWN_OVERLOADED;
    *call = (dispatch_call_t){.entry = entry, .arg = arg, .dispatch = dispatch};
    int64_t status = keel_vthread_spawn_native(manager, run_keel_entry, call);
    if (status != KEEL_SPAWN_OK) free(call);
    return status;
}
