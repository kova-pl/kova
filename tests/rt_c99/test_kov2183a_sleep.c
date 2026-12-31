#include "kova/runtime/rt_conc.h"
#include "kova/runtime/rt_coro.h"
#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_io.h"
#include "kova/runtime/rt_stackless.h"
#include "rt_stackless_internal.h"

#include <assert.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>

#define NS_PER_MS INT64_C(1000000)

typedef struct {
    keel_cancel_state_t* cs;
    uint64_t delay_ns;
} cancel_arg_t;

static void* cancel_thread(void* raw) {
    cancel_arg_t* a = (cancel_arg_t*)raw;
    (void)keel_task_sleep_ns((int64_t)a->delay_ns);
    keel_cancel_trigger(a->cs);
    return NULL;
}

typedef struct {
    keel_coro_frame_hdr_t hdr;
    int64_t ns;
    bool forever;
    int32_t out;
    int32_t* out_copy;
} root_t;

static int32_t root_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    root_t* f = (root_t*)h;
    if (h->state == 0) {
        h->state = 1;
        keel_coro_frame_hdr_t* child = f->forever
            ? keel_sl_sleep_forever_init(ctx, &f->out)
            : keel_sl_sleep_init(ctx, f->ns, &f->out);
        if (child) return KEEL_POLL_TAILCALL;
    }
    if (f->out_copy) *f->out_copy = f->out;
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t root_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    root_t* f = (root_t*)h;
    if (f->out_copy && (h->flags & KEEL_CORO_HDR_COMPLETED) == 0) *f->out_copy = f->out;
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static int32_t run_direct(int64_t ns, bool forever, uint64_t cancel_after_ns,
                          uint64_t shield_ns, uint64_t* elapsed_out) {
    keel_task_ctx_t* ctx = keel_task_ctx_create(KEEL_ASYNC_FRAME_LIMIT);
    keel_cancel_state_t cs;
    keel_cancel_init(&cs, NULL, 0);
    ctx->ctx_frame.cancel_state = &cs;
    keel_task_ctx_t* prev = keel_sl_swap_ctx(ctx);
    uint64_t prev_dl = 0;
    if (shield_ns) prev_dl = keel_cancel_shield_enter(shield_ns);

    int32_t res = -99;
    uint32_t fl = 0;
    root_t* r = (root_t*)keel_task_frame_alloc(ctx, sizeof(*r), &fl);
    r->ns = ns;
    r->forever = forever;
    r->out = -99;
    r->out_copy = &res;
    keel_coro_frame_link(ctx, &r->hdr, root_resume, root_destroy, "kov2183a.root", sizeof(*r), fl);

    pthread_t th;
    cancel_arg_t ca = {.cs = &cs, .delay_ns = cancel_after_ns};
    if (cancel_after_ns) assert(pthread_create(&th, NULL, cancel_thread, &ca) == 0);
    uint64_t t0 = keel_monotonic_now_ns();
    keel_sl_block_on_frame(ctx, &r->hdr);
    uint64_t t1 = keel_monotonic_now_ns();
    if (cancel_after_ns) (void)pthread_join(th, NULL);

    if (shield_ns) keel_cancel_shield_leave(prev_dl);
    keel_sl_swap_ctx(prev);
    if (elapsed_out) *elapsed_out = t1 - t0;
    keel_task_ctx_free(ctx);
    return res;
}

static int32_t run_sync(int64_t ns, bool forever, uint64_t cancel_after_ns,
                        uint64_t shield_ns, uint64_t* elapsed_out) {
    keel_task_ctx_t* ctx = keel_task_ctx_create(KEEL_ASYNC_FRAME_LIMIT);
    keel_cancel_state_t cs;
    keel_cancel_init(&cs, NULL, 0);
    ctx->ctx_frame.cancel_state = &cs;
    keel_task_ctx_t* prev = keel_sl_swap_ctx(ctx);
    uint64_t prev_dl = 0;
    if (shield_ns) prev_dl = keel_cancel_shield_enter(shield_ns);

    pthread_t th;
    cancel_arg_t ca = {.cs = &cs, .delay_ns = cancel_after_ns};
    if (cancel_after_ns) assert(pthread_create(&th, NULL, cancel_thread, &ca) == 0);
    uint64_t t0 = keel_monotonic_now_ns();
    int32_t st = forever ? keel_task_sleep_forever() : keel_task_sleep_ns(ns);
    uint64_t t1 = keel_monotonic_now_ns();
    if (cancel_after_ns) (void)pthread_join(th, NULL);

    if (shield_ns) keel_cancel_shield_leave(prev_dl);
    keel_sl_swap_ctx(prev);
    if (elapsed_out) *elapsed_out = t1 - t0;
    keel_task_ctx_free(ctx);
    return st;
}

extern void keel_trap(const char* message);

typedef struct {
    keel_coro_frame_hdr_t hdr;
    int64_t sleep_before_trap_ns;
    int32_t sleep_out;
    _Atomic int64_t* destroy_count;
} trap_root_t;

static int32_t trap_root_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    trap_root_t* f = (trap_root_t*)h;
    if (h->state == 0 && f->sleep_before_trap_ns > 0) {
        h->state = 1;
        if (keel_sl_sleep_init(ctx, f->sleep_before_trap_ns, &f->sleep_out)) {
            return KEEL_POLL_TAILCALL;
        }
    }
    keel_trap("kov2183a intentional timeout child trap");
    return KEEL_POLL_READY;
}

static int32_t trap_root_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    trap_root_t* f = (trap_root_t*)h;
    if (f->destroy_count) {
        atomic_fetch_add_explicit(f->destroy_count, 1, memory_order_release);
    }
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

typedef struct {
    _Atomic int64_t trapped;
    uintptr_t scope_handle;
    void* next;
} test_trap_node_t;

static int32_t run_trap_case_mode(int64_t sleep_before_trap_ns, bool same_ctx,
                                  int64_t* trapped_out, int64_t* destroys_out) {
    keel_task_ctx_t* tctx = keel_task_ctx_create(KEEL_ASYNC_FRAME_LIMIT);
    test_trap_node_t node = {0};
    _Atomic int64_t destroys = 0;
    int64_t fake_scope = (int64_t)(uintptr_t)&node;
    tctx->vthread_scope = (struct keel_vscope*)(uintptr_t)fake_scope;
    assert(keel_task_timeout_trap_register(fake_scope, (int64_t)(uintptr_t)&node));

    uint32_t fl = 0;
    trap_root_t* r = (trap_root_t*)keel_task_frame_alloc(tctx, sizeof(*r), &fl);
    r->sleep_before_trap_ns = sleep_before_trap_ns;
    r->sleep_out = 0;
    r->destroy_count = &destroys;
    keel_coro_frame_link(tctx, &r->hdr, trap_root_resume, trap_root_destroy,
                         "kov2183a.trap_root", sizeof(*r), fl);
    keel_task_ctx_t* prev = NULL;
    if (same_ctx) prev = keel_sl_swap_ctx(tctx);
    keel_sl_block_on_frame(tctx, &r->hdr);
    if (same_ctx) (void)keel_sl_swap_ctx(prev);
    keel_task_timeout_trap_unregister(fake_scope);
    tctx->vthread_scope = NULL;
    keel_task_ctx_free(tctx);
    if (trapped_out) *trapped_out = atomic_load(&node.trapped);
    if (destroys_out) *destroys_out = atomic_load(&destroys);
    return 0;
}

static int32_t run_trap_case(int64_t sleep_before_trap_ns, int64_t* trapped_out, int64_t* destroys_out) {
    return run_trap_case_mode(sleep_before_trap_ns, false, trapped_out, destroys_out);
}

int main(void) {
    assert(keel_task_sleep_supported());
    assert(keel_task_sleep_ns(-1) == (int32_t)KEEL_IO_OTHER);
    assert(keel_task_sleep_ns(INT64_MIN) == (int32_t)KEEL_IO_OTHER);
    assert(keel_task_sleep_ns(0) == 0);

    uint64_t t0 = keel_monotonic_now_ns();
    assert(keel_task_sleep_ns(15 * NS_PER_MS) == 0);
    assert((keel_monotonic_now_ns() - t0) >= (uint64_t)(14 * NS_PER_MS));

    uint64_t el = 0;
    assert(run_direct(15 * NS_PER_MS, false, 0, 0, &el) == 0 && el >= (uint64_t)(14 * NS_PER_MS));

    /* P0 regression: bounded cancellation shield must wake unbounded & long sleeps. */
    assert(run_sync(0, true, 0, (uint64_t)(15 * NS_PER_MS), &el) == (int32_t)KEEL_IO_CANCELED);
    assert(el >= (uint64_t)(14 * NS_PER_MS) && el < (uint64_t)(500 * NS_PER_MS));
    assert(run_sync(60000 * NS_PER_MS, false, 0, (uint64_t)(15 * NS_PER_MS), &el) == (int32_t)KEEL_IO_CANCELED);
    assert(el >= (uint64_t)(14 * NS_PER_MS) && el < (uint64_t)(500 * NS_PER_MS));
    assert(run_direct(0, true, 0, (uint64_t)(15 * NS_PER_MS), &el) == (int32_t)KEEL_IO_CANCELED);
    assert(el >= (uint64_t)(14 * NS_PER_MS) && el < (uint64_t)(500 * NS_PER_MS));
    assert(run_direct(60000 * NS_PER_MS, false, 0, (uint64_t)(15 * NS_PER_MS), &el) == (int32_t)KEEL_IO_CANCELED);
    assert(el >= (uint64_t)(14 * NS_PER_MS) && el < (uint64_t)(500 * NS_PER_MS));

    /* Repeated cross-thread cancel stress under ASan+UBSan and TSan. */
    for (int i = 0; i < 8; ++i) {
        assert(run_sync(0, true, (uint64_t)(5 * NS_PER_MS), 0, &el) == (int32_t)KEEL_IO_CANCELED);
        assert(run_sync(INT64_MAX, false, (uint64_t)(5 * NS_PER_MS), 0, &el) == (int32_t)KEEL_IO_CANCELED);
        assert(run_direct(0, true, (uint64_t)(5 * NS_PER_MS), 0, &el) == (int32_t)KEEL_IO_CANCELED);
        assert(run_direct(500 * NS_PER_MS, false, (uint64_t)(5 * NS_PER_MS), 0, &el) == (int32_t)KEEL_IO_CANCELED);
    }

    /* Pre-canceled precedence over ns == 0 and active-shield visibility. */
    keel_task_ctx_t* ctx = keel_task_ctx_create(KEEL_ASYNC_FRAME_LIMIT);
    keel_task_ctx_t* prev = keel_sl_swap_ctx(ctx);
    keel_task_cancel_current();
    int32_t out = -1;
    assert(keel_sl_sleep_init(ctx, 0, &out) == NULL && out == (int32_t)KEEL_IO_CANCELED);
    assert(keel_sl_sleep_forever_init(ctx, &out) == NULL && out == (int32_t)KEEL_IO_CANCELED);
    assert(keel_task_sleep_ns(0) == (int32_t)KEEL_IO_CANCELED);
    assert(keel_task_sleep_forever() == (int32_t)KEEL_IO_CANCELED);
    uint64_t pdl = keel_cancel_shield_enter((uint64_t)(500 * NS_PER_MS));
    assert(keel_sl_sleep_init(ctx, 0, &out) == NULL && out == 0);
    assert(keel_task_sleep_ns(0) == 0);
    keel_cancel_shield_leave(pdl);
    assert(keel_sl_sleep_init(ctx, 0, &out) == NULL && out == (int32_t)KEEL_IO_CANCELED);
    assert(keel_task_sleep_ns(0) == (int32_t)KEEL_IO_CANCELED);
    keel_sl_swap_ctx(prev);
    keel_task_ctx_free(ctx);

    /* P1 regression: step-level cooperative trap isolation sets trap flag on
     * both immediate step-0 trap and post-suspend trap, and runs destroy_fn. */
    int64_t trapped = 0, destroys = 0;
    (void)run_trap_case(0, &trapped, &destroys);
    assert(trapped == 1 && destroys == 1);
    trapped = 0; destroys = 0;
    (void)run_trap_case(5 * NS_PER_MS, &trapped, &destroys);
    assert(trapped == 1 && destroys == 1);

    /* R3 P0 #2 regression: same-context keel_sl_block_on_frame inside a
     * registered timeout scope must not unwind through guard_node. */
    trapped = 0; destroys = 0;
    (void)run_trap_case_mode(0, true, &trapped, &destroys);
    assert(trapped == 1 && destroys == 1);
    trapped = 0; destroys = 0;
    (void)run_trap_case_mode(5 * NS_PER_MS, true, &trapped, &destroys);
    assert(trapped == 1 && destroys == 1);

    printf("PASS: test_kov2183a_sleep\n");
    return 0;
}
