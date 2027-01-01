#include "kova/runtime/rt_conc.h"
#include <assert.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <time.h>

enum { fanout = 10000, depth = 128 };
typedef struct {
    keel_cancel_state_t token;
    keel_cancel_subscription_t *sub;
    atomic_int hits;
} leaf;

static void notify(void *arg) {
    leaf *item = arg;
    assert(atomic_fetch_add(&item->hits, 1) == 0);
}

static void reenter(void *arg) {
    leaf *item = arg;
    assert(keel_cancel_is_canceled(&item->token)); // outside the registry gate
    notify(item);
}

static void *trigger(void *root) {
    keel_cancel_trigger(root);
    return NULL;
}

static void attach(leaf *item, keel_cancel_state_t *parent) {
    keel_cancel_init(&item->token, parent, 0);
    item->sub = keel_cancel_subscribe(&item->token, notify, item);
    assert(item->sub);
}

int main(void) {
    keel_cancel_state_t chain[depth], other;
    for (int i = 0; i < depth; ++i)
        keel_cancel_init(&chain[i], i ? &chain[i-1] : NULL, 0);
    keel_cancel_init(&other, NULL, 0);
    leaf *items = calloc(2 * fanout, sizeof(*items));
    assert(items);
    for (int i = 0; i < fanout; ++i) {
        attach(&items[i], &chain[depth-1]);
        attach(&items[i+fanout], &other);
        if (i % 5 == 0) {
            keel_cancel_unsubscribe(items[i].sub);
            items[i].sub = NULL;
        }
    }
    leaf shield = {0};
    keel_cancel_init_shielded(&shield.token, 0);
    shield.token.parent = chain;
    shield.sub = keel_cancel_subscribe(&shield.token, reenter, &shield);
    assert(shield.sub);
    keel_cancel_trigger(&items[1].token);
    assert(!keel_cancel_is_canceled(&chain[depth-1]));
    clock_t start = clock();
    keel_cancel_trigger(&chain[0]);
    printf("%d leaves, depth %d, %d unrelated: %.3f ms CPU\n", fanout, depth,
           fanout, (clock() - start) * 1000.0 / CLOCKS_PER_SEC);
    keel_cancel_trigger(&chain[0]);
    keel_cancel_trigger(&chain[depth/2]);
    for (int i = 0; i < fanout; ++i) {
        assert(items[i].hits == (i % 5 != 0));
        assert(items[i+fanout].hits == 0);
        keel_cancel_unsubscribe(items[i].sub);
    }
    assert(!shield.hits && !keel_cancel_is_canceled(&shield.token));
    keel_cancel_trigger(&shield.token);
    assert(shield.hits == 1);
    keel_cancel_unsubscribe(shield.sub);
    leaf late = {0};
    keel_cancel_init(&late.token, &chain[depth-1], 0);
    assert(!keel_cancel_subscribe(&late.token, notify, &late) && late.hits == 1);

    // Concurrent cancellation and removal must leave no callback in flight.
    pthread_t thread;
    assert(!pthread_create(&thread, NULL, trigger, &other));
    for (int i = fanout; i < fanout * 2; ++i) {
        keel_cancel_unsubscribe(items[i].sub);
        atomic_store(&items[i].hits, -1);
    }
    assert(!pthread_join(thread, NULL));
    free(items);
    return 0;
}
