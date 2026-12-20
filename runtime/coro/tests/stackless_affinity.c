// Native scheduler exercise. Use a bounded external test runner.
#include "keel/runtime/rt_keel_abi.h"
#include <assert.h>
#include <pthread.h>
#include <sched.h>
#include <stdatomic.h>

enum { TASKS = 32 };
typedef struct {
    void (*resume)(void *);
    void (*destroy)(void *);
    pthread_t owner;
    int polls;
    int drops;
    int abandon;
} frame;

static atomic_int started;

static void resume(void *p) {
    frame *f = p;
    if (!f->polls) {
        f->owner = pthread_self();
        keel_sl_pin_current();
        atomic_fetch_add(&started, 1);
    }
    assert(pthread_equal(f->owner, pthread_self()));
    if (++f->polls == 9) {
        f->resume = NULL;
    } else if (f->abandon) {
        assert(keel_sl_sleep_arm(60000000000LL) == 0);
    } else if (f->polls % 2) {
        assert(keel_sl_yield_arm() == 1);
    } else {
        assert(keel_sl_sleep_arm(1000000) == 0);
    }
}

static void dispose(void *p) {
    frame *f = p;
    assert(pthread_equal(f->owner, pthread_self()));
    assert(++f->drops == 1);
}

static void *entry(void *p) { return p; }

static void run(int abandon) {
    frame frames[TASKS] = {0};
    atomic_store(&started, 0);
    keel_sl_sched_t *s = keel_sl_sched_create(4, TASKS);
    assert(s);
    for (int i = 0; i < TASKS; ++i) {
        frames[i].resume = resume;
        frames[i].destroy = dispose;
        frames[i].abandon = abandon;
        assert(keel_sl_sched_spawn(s, entry, &frames[i]) == 0);
    }
    if (abandon) {
        while (atomic_load(&started) != TASKS) sched_yield();
    } else {
        assert(keel_sl_sched_wait_idle(s, 0));
    }
    keel_sl_sched_destroy(s);
    for (int i = 0; i < TASKS; ++i) {
        assert(frames[i].polls == (abandon ? 1 : 9));
        assert(frames[i].drops == 1);
    }
}

int main(void) {
    for (int i = 0; i < 12; ++i) {
        run(0);
        run(1);
    }
}
