#include "rt_stackless_internal.h"
#include "rt_sched_mail.h"
#include <assert.h>

_Static_assert(offsetof(keel_sl_task_layout_t, bytes) == 256, "StacklessTask ABI");
extern int32_t kova_sl_local_step(keel_sl_sched_t*);
extern void kova_sl_pressure_snapshot(void*, int64_t*);
extern void kova_sl_wait_wake(void*, int32_t);
extern int32_t kova_sl_wait_wake_gen(void*, int32_t, uint32_t);
extern void kova_sl_park_link_task(void*);
extern void kova_sl_park_unlink_task(void*);
extern void* kova_sl_sched_raw_ptr(uintptr_t handle);

// Local schedulers have no background worker. Inspect only between steps.
static void check(void* scheduler, int64_t expected) {
    keel_sl_sched_layout_t* s = kova_sl_sched_raw_ptr((uintptr_t)scheduler);
    assert(s != NULL);
    int64_t snapshot[7];
    kova_sl_pressure_snapshot(scheduler, snapshot);
    assert(snapshot[3] == expected);
    uintptr_t prev = 0;
    for (uintptr_t p = s->wait_head; p; ) {
        keel_sl_task_layout_t* t = (void*)p;
        assert(expected-- > 0 && t->run.wait_linked && t->run.prev_wait == prev);
        assert(t->sched == (uintptr_t)s);
        prev = p;
        p = t->run.next_wait;
    }
    assert(!expected && prev == s->wait_tail);
}

typedef struct {
    keel_sl_resume_fn_t resume;
    keel_sl_destroy_fn_t destroy;
    keel_sl_sched_t* handle;
    keel_sl_task_layout_t* task;
    uint32_t gen;
    int mode;
    bool destroyed;
} Probe;

static void resume(void* arg) {
    Probe* p = arg;
    if (p->task) { p->resume = NULL; return; }
    keel_task_ctx_t* ctx = keel_sl_current_ctx();
    p->task = ctx->sched_task_view;
    p->gen = kova_sl_task_begin_wait_gen(ctx);
    if (p->mode == 0) kova_sl_wait_wake_gen(p->task, 0, p->gen); // abort before link
    keel_sl_park_commit(ctx, KEEL_SL_PARK_WAIT_OP, p->mode == 3 ? 1 : 0, NULL, NULL);
}
static void destroy(void* arg) {
    Probe* p = arg;
    assert(!p->destroyed && !p->task->run.wait_linked);
    /* Pass the ORIGINAL external handle after registry closure. */
    check(p->handle, 0);
    if (p->mode == 5) {
        kova_sl_park_link_task(p->task);
        check(p->handle, 1);
    }
    p->destroyed = true;
}
static void* entry(void* arg) { return arg; }

int main(void) {
    for (int mode = 0; mode <= 5; ++mode) {
        keel_sl_sched_t* s = keel_sl_sched_create_local(2);
        Probe p = {resume, destroy, s, NULL, 0, mode, false};
        assert(s && !keel_sl_sched_spawn(s, entry, &p));
        assert(kova_sl_local_step(s) == 1);
        check(s, mode != 0);
        if (mode == 1 || mode == 2) {
            kova_sl_park_link_task(p.task);
            check(s, 1);
            // Queue linkage has no authority over parked membership.
            kova_mail_queue_t mailbox;
            kova_mail_queue_init(&mailbox);
            kova_mail_enqueue(&mailbox, p.task);
            check(s, 1);
            assert(kova_mail_task(kova_mail_poll(&mailbox)) == p.task);
            check(s, 1);
            int32_t status = mode == 1 ? 0 : -1073741824;
            kova_sl_wait_wake_gen(p.task, status, p.gen);
            kova_sl_wait_wake_gen(p.task, status, p.gen);
        } else if (mode == 3) {
            assert(kova_sl_local_step(s) == 1); // timer promotion
            check(s, 0);
            kova_sl_wait_wake_gen(p.task, 1, p.gen);
        } else if (mode == 4) {
            // Exclusive fixture ownership simulates a handoff. Production
            // worker steals stay on the same scheduler.
            keel_sl_sched_t* dst = keel_sl_sched_create_local(1);
            kova_sl_park_unlink_task(p.task);
            check(s, 0);
            uintptr_t src_raw = p.task->sched;
            uintptr_t dst_raw = (uintptr_t)kova_sl_sched_raw_ptr((uintptr_t)dst);
            p.task->sched = dst_raw;
            kova_sl_park_link_task(p.task);
            check(dst, 1);
            kova_sl_park_unlink_task(p.task);
            check(dst, 0);
            p.task->sched = src_raw;
            keel_sl_sched_destroy(dst);
            kova_sl_wait_wake_gen(p.task, 0, p.gen);
        }
        if (mode != 5) {
            check(s, 0);
            assert(kova_sl_local_step(s) == 1 && p.destroyed);
        }
        keel_sl_sched_destroy(s); // mode 5 destroys while linked
        assert(p.destroyed);
    }
}
