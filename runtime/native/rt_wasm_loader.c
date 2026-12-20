#include "rt_wasm_internal.h"
#include "keel/runtime/rt_stackless.h"

#define WASM_HOST(name) __attribute__((import_module("keel:host"), import_name(#name)))

WASM_HOST(chunk_ready) int32_t host_chunk_ready(const char* id);
WASM_HOST(chunk_wait) void host_chunk_wait(const char* id, uint32_t waker, void* slot);
WASM_HOST(call_done) void host_call_done(void* slot);

typedef uint32_t (*wasm_poll_fn)(void* slab, void* context, void* slot);

typedef struct wasm_call {
    wasm_poll_fn poll;
    void* slot;
    const char* waiting;
    struct wasm_call* prev;
    keel_async_frame_hdr_t* host_frame;
    keel_cleanup_node_t cleanup;
} wasm_call_t;

static KEEL_WASM_TLS wasm_call_t* active_call;
static KEEL_WASM_TLS void* trap_slot;

static void destroy_call_coro(void* slot) {
    void* coro = *(void**)slot;
    *(void**)slot = NULL;
    keel_sl_coro_destroy(coro);
}

KEEL_WASM_ABI void* keel_wasm_take_trap_slot(void) {
    const bool recovered_step = keel_wasm_recover_step();
    if (trap_slot) {
        void* slot = trap_slot;
        trap_slot = NULL;
        return slot;
    }
    if (!active_call) return NULL;
    wasm_call_t* call = active_call;
    active_call = call->prev;
    if (!recovered_step) {
        keel_wasm_swap_frame_head(call->host_frame);
        keel_wasm_cleanup_chain = call->cleanup.prev;
    }
    void* slot = call->slot;
    free(call);
    destroy_call_coro(slot);
    return slot;
}

KEEL_WASM_ABI int32_t keel_wasm_request_chunk(const char* id) {
    if (host_chunk_ready(id)) return 0;
    if (!active_call) keel_trap(KEEL_RT_TRAP_TEXT("lazy Wasm call requires a host poll"));
    active_call->waiting = id;
    return 1;
}

static void destroy_call(void* raw, keel_cleanup_reason_t reason) {
    wasm_call_t* call = raw;
    if (active_call == call) active_call = call->prev;
    if (reason == KEEL_CLEANUP_TRAP) trap_slot = call->slot;
    void* slot = call->slot;
    free(call);
    if (reason != KEEL_CLEANUP_NORMAL) destroy_call_coro(slot);
}

static void resume_call(void* raw) {
    wasm_call_t* call = raw;
    void* slot = call->slot;
    call->waiting = NULL;
    call->prev = active_call;
    active_call = call;
    const uint32_t status = call->poll(NULL, NULL, slot);
    active_call = call->prev;
    call->prev = NULL;
    if (status == 0) {
        keel_cleanup_pop(&call->cleanup);
        destroy_call(call, KEEL_CLEANUP_NORMAL);
        host_call_done(slot);
        return;
    }
    if (!call->waiting) keel_trap(KEEL_RT_TRAP_TEXT("Wasm coroutine suspended without a host event"));
    const uint32_t waker = keel_wasm_register_waker(call, resume_call);
    if (!waker) keel_trap(KEEL_RT_TRAP_TEXT("Wasm waker table exhausted"));
    host_chunk_wait(call->waiting, waker, slot);
}

KEEL_WASM_ABI void keel_wasm_run(wasm_poll_fn poll, void* slot) {
    wasm_call_t* call = malloc(sizeof(*call));
    if (!call) keel_trap(KEEL_RT_TRAP_TEXT("Wasm call allocation failed"));
    keel_async_frame_hdr_t* host_frame = keel_wasm_swap_frame_head(NULL);
    keel_wasm_swap_frame_head(host_frame);
    *call = (wasm_call_t){.poll = poll, .slot = slot, .host_frame = host_frame};
    keel_cleanup_push(&call->cleanup, KEEL_CLEANUP_KIND_DEFER, destroy_call, call);
    resume_call(call);
}

KEEL_WASM_ABI void keel_wasm_cancel(uint32_t waker) {
    keel_wasm_cancel_waker(waker, resume_call);
}
