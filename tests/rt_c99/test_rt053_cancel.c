#include "rt053_fixture.h"
#include "kova/runtime/rt_conc.h"
#include "kova/runtime/rt_internal.h"
#include <stdio.h>
#include <stdlib.h>
#ifndef _WIN32
#include <pthread.h>
#endif
#define CHECK(e) do { if (!(e)) { fprintf(stderr, "%d: %s\n", __LINE__, #e); abort(); } } while (0)

static atomic_int count, entered, resume, retired;
static void notify(void *arg) {
    if (arg) {
        atomic_store(&entered, 1);
        while (!atomic_load(&resume)) {}
    }
    atomic_fetch_add(&count, 1);
}

extern int32_t kova_cancel_detach_owned(void *, void (*)(void *), void *);

// Mirror rt.sync.cancel_owner's private prefix so the fixture can create
// owned descendants without spawning a scheduler or thousands of tasks.
struct keel_cancel_owner {
    keel_cancel_state_t state;
    struct keel_cancel_owner *parent;
    _Atomic size_t refs;
};

static void deep_detach(bool owned) {
    enum { DEPTH = 4096 };
    keel_cancel_state_t borrowed;
    keel_cancel_init(&borrowed, NULL, 0);
    keel_cancel_state_t *leaf = owned ? NULL : &borrowed;
    struct keel_cancel_owner *root = NULL;
    for (int i = 0; i < DEPTH; ++i) {
        struct keel_cancel_owner *node = calloc(1, sizeof(*node));
        CHECK(node);
        keel_cancel_init(&node->state, leaf, 0);
        node->state.owner = node;
        // Transfer the previous reference to the new child.
        node->parent = leaf ? leaf->owner : NULL;
        atomic_init(&node->refs, 1);
        if (!root) root = node;
        leaf = &node->state;
    }
    CHECK(keel_cancel_owner_retain(&root->state) == root);
    void *sub = keel_cancel_subscribe(leaf, notify, NULL);
    CHECK(sub && kova_cancel_detach_owned(sub, NULL, NULL) == KOVA_SUB_REMOVED);
    if (!owned) {
        // Even a heap leaf cannot defer access to a borrowed ancestor.
        CHECK(!borrowed.children[3]);
        keel_cancel_init(&borrowed, NULL, 0);
    }
    keel_cancel_owner_release(leaf->owner);
    keel_cancel_trigger(&root->state);
    while (atomic_load(&root->refs) != 1) {}
    CHECK(!root->state.children[3] && !atomic_load(&count));
    keel_cancel_owner_release(root);
}

#ifndef _WIN32
static void retire(void *arg) {
    CHECK(arg == &retired && atomic_load(&resume));
    CHECK(atomic_fetch_add(&retired, 1) == 0);
}
static void *trigger(void *root) {
    keel_cancel_trigger(root);
    return NULL;
}
#endif

int main(void) {
    deep_detach(false);
    deep_detach(true);
    keel_cancel_state_t chain[145];
    keel_cancel_subscription_t *subs[97];
    for (int i = 0; i < 145; i++)
        keel_cancel_init(&chain[i], i ? &chain[i - 1] : NULL, 0);
    for (int i = 0; i < 97; i++) {
        subs[i] = keel_cancel_subscribe(&chain[144], notify, NULL);
        CHECK(subs[i]);
    }
    CHECK(kova_cancel_detach_async(NULL) == KOVA_SUB_ALREADY_REMOVED);
    CHECK(kova_cancel_detach_async(subs[0]) == KOVA_SUB_REMOVED);
    keel_cancel_trigger(chain);
    CHECK(atomic_load(&count) == 96);
    for (int i = 1; i < 97; i++) keel_cancel_unsubscribe(subs[i]);
#ifndef _WIN32
    keel_cancel_init(chain, NULL, 0);
    void *sub = keel_cancel_subscribe(chain, notify, &entered);
    pthread_t thread;
    CHECK(sub && !pthread_create(&thread, NULL, trigger, chain));
    while (!atomic_load(&entered)) {}
    CHECK(kova_cancel_detach_owned(sub, retire, &retired) == KOVA_SUB_FIRING);
    CHECK(!atomic_load(&retired));
    atomic_store(&resume, 1);
    CHECK(!pthread_join(thread, NULL));
    CHECK(atomic_load(&retired) && atomic_load(&count) == 97);
#endif
    return 0;
}
