#include "rt053_fixture.h"
#include "kova/runtime/rt_io.h"
#include <stdlib.h>
#include <stdio.h>
#ifndef _WIN32
#include <pthread.h>
#endif
#define CHECK(e) do { if (!(e)) { fprintf(stderr, "%d: %s\n", __LINE__, #e); abort(); } } while (0)

static _Atomic int pinned, released, dropped;
static bool validate(kova_io_completion_t *c, void *target) {
    CHECK(target == &dropped && c->task_slot == 7);
    atomic_store(&pinned, 1);
    while (!atomic_load(&released)) {}
    return false; /* stale incarnation */
}
static void drop(kova_io_completion_t *c, void *target) {
    CHECK(target == &dropped && !atomic_load(&c->task));
    CHECK(!atomic_exchange(&dropped, 1));
}
static void *produce(void *raw) {
    kova_io_completion_t *c = raw;
    CHECK(publish_completion(c, 3, c->wait_generation, 7, 123, KOVA_COMPLETION_FD)
          == KOVA_PUBLISH_STALE);
    completion_release(c);
    return NULL;
}

int main(void) {
    uint64_t wait = (UINT64_C(1) << 46) + 1;
    kova_completion_pool_t *pool = kova_completion_pool_create(4, 1);
    CHECK(pool && !kova_completion_alloc(pool, 3, 0, false));
    kova_io_completion_t *c = kova_completion_alloc(pool, 3, wait, false);
    CHECK(c && !((uintptr_t)c % 64) && c->pool_generation == 1);
    CHECK(publish_completion(c, 3, 1, 0, 0, KOVA_COMPLETION_CHANNEL) == KOVA_PUBLISH_STALE);
    CHECK(publish_completion(c, 2, wait, 0, 0, KOVA_COMPLETION_CANCEL) == KOVA_PUBLISH_STALE);
    CHECK(!kova_completion_read(c, NULL, NULL));
    static const kova_completion_binding_t ops = {validate, drop, NULL};
    kova_completion_bind(c, &dropped, NULL, 7, &ops);
    completion_retain(c);
#ifndef _WIN32
    pthread_t thread;
    CHECK(!pthread_create(&thread, NULL, produce, c));
    while (!atomic_load(&pinned)) {}
#else
    atomic_store(&released, 1);
    produce(c);
#endif
    CHECK(publish_completion(c, 3, wait, 4, 0, KOVA_COMPLETION_CANCEL) == KOVA_PUBLISH_LOST);
    int32_t st;
    int64_t value;
    CHECK(kova_completion_read(c, &st, &value) && st == 7 && value == 123);
    kova_completion_detach(c);
    CHECK(!kova_completion_pin(c));
#ifndef _WIN32
    CHECK(!atomic_load(&dropped));
    atomic_store(&released, 1);
    CHECK(!pthread_join(thread, NULL));
#endif
    CHECK(atomic_load(&dropped));
    completion_release(c);
    for (unsigned i = 0; i < 256; ++i) {
        kova_io_completion_t *next = kova_completion_alloc(pool, 3, wait, false);
        CHECK(next && next->pool_generation == (i == 255 ? 2 : 1));
        completion_release(next);
    }
    c = kova_completion_alloc(pool, 4, wait, true);
    CHECK(c);
    kova_completion_pool_destroy(pool);
    CHECK(publish_completion(c, 4, wait, 0, 1, KOVA_COMPLETION_OFFLOAD) == KOVA_PUBLISH_DETACHED);
    completion_release(c);
    return 0;
}
