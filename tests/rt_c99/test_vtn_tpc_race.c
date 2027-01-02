#include "rt_sched_tpc.h"
#include <stdlib.h>

enum { WRITERS = 8, PER_WRITER = 4096 };

typedef struct {
    uint32_t shard, index;
    unsigned consumed;
    bool accepted;
} item_t;

typedef struct {
    kova_tpc_group_t* group;
    atomic_uint ready, published;
    atomic_bool start;
} race_t;

typedef struct {
    race_t* race;
    item_t items[PER_WRITER];
} writer_t;

static void consume(void* arg) {
    item_t* item = arg;
    if (kova_tpc_current_id() != item->shard || item->index >= PER_WRITER ||
        item->consumed++) abort();
}

static void produce(void* arg) {
    writer_t* writer = arg;
    race_t* r = writer->race;
    atomic_fetch_add(&r->ready, 1);
    while (!atomic_load(&r->start)) keel_wait_spin_yield();
    for (unsigned i = 0; i < PER_WRITER; ++i) {
        item_t* item = &writer->items[i];
        item->index = i;
        item->shard = i % 2;
        int status;
        do {
            status = kova_tpc_send(r->group, item->shard, consume, consume, item);
            if (status == KOVA_TPC_FULL) keel_wait_spin_yield();
        } while (status == KOVA_TPC_FULL);
        if (status == KOVA_TPC_CLOSED) break;
        if (status != KOVA_TPC_ACCEPTED) abort();
        item->accepted = true;
        atomic_fetch_add(&r->published, 1);
    }
}

static void race(bool close_early) {
    writer_t* writers = calloc(WRITERS, sizeof(*writers));
    race_t r = {.group = kova_tpc_start(2, 17, false)};
    keel_os_thread_t threads[WRITERS];
    if (!writers || !r.group) abort();
    for (unsigned i = 0; i < WRITERS; ++i) {
        writers[i].race = &r;
        if (!keel_os_thread_start(&threads[i], produce, &writers[i])) abort();
    }
    while (atomic_load(&r.ready) != WRITERS) keel_wait_spin_yield();
    atomic_store(&r.start, true);
    if (close_early) {
        while (atomic_load(&r.published) < 1024) keel_wait_spin_yield();
        kova_tpc_cancel_pending(r.group);
        // Closed endpoints must outlive carriers while senders still borrow them.
        if (!kova_tpc_join(r.group)) abort();
    }
    for (unsigned i = 0; i < WRITERS; ++i) keel_os_thread_join(threads[i]);
    if (!kova_tpc_join(r.group)) abort();
    if (!close_early && atomic_load(&r.published) != WRITERS * PER_WRITER) abort();
    for (unsigned i = 0; i < WRITERS; ++i) {
        for (unsigned j = 0; j < PER_WRITER; ++j) {
            item_t* item = &writers[i].items[j];
            if (item->consumed != (unsigned)item->accepted) abort();
        }
    }
    kova_tpc_destroy(r.group);
    free(writers);
}

int main(void) {
    race(false);
    for (int i = 0; i < 10; ++i) race(true);
    return 0;
}
